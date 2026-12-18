from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import datetime, time as datetime_time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from rich.console import Console

from .client import TronClassClient, TronClassError
from .config import RadarLocationConfig, SignConfig
from .models import NotificationMessage, Rollcall, RollcallResponse, SignResult
from .notify import Notifier
from .retry_policy import TRANSIENT_HTTP_STATUSES, compute_backoff_delay
from .signer import (
    COMPLETED_STATUSES,
    attempt_sign,
    classify_exception,
    is_rollcall_expired,
    should_skip_rollcall,
)
from .state import StateStore


console = Console()

NOTIFICATION_RETRY_MAX_ATTEMPTS = 5

SIGN_TYPE_LABELS = {
    "qrcode": "二维码签到",
    "radar": "雷达签到",
    "number": "数字签到",
    "unknown": "未知类型",
}

ACTIONABLE_SKIP_REASONS = (
    ("qrcode sign is not supported", "二维码签到需要手动完成"),
    ("radar sign is disabled", "配置未启用雷达签到自动提交"),
    ("radar latitude/longitude are not configured", "未配置雷达签到坐标"),
    ("number sign is disabled", "配置未启用数字签到自动提交"),
    ("number code was not found", "未能从平台获取数字签到码"),
    ("unsupported rollcall type", "暂不支持该签到类型的自动提交"),
)

RADAR_LOCATION_PATTERN = re.compile(r"^radar rollcall signed via (?P<location>.+?); sign status confirmed$")


def parse_clock(value: str) -> datetime_time:
    return datetime.strptime(value, "%H:%M").time()


def is_within_active_window(now: datetime, start: datetime_time, end: datetime_time) -> bool:
    current = now.time()
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end


def now_in_timezone(timezone_name: str) -> datetime:
    try:
        return datetime.now(ZoneInfo(timezone_name))
    except ZoneInfoNotFoundError:
        if timezone_name == "Asia/Shanghai":
            return datetime.now(timezone(timedelta(hours=8), name="Asia/Shanghai"))
        return datetime.now().astimezone()


def build_rollcall_message(account_name: str, rollcall: Rollcall) -> NotificationMessage:
    course = rollcall.display_title
    sign_type = _sign_type_label(rollcall.type_label)
    intro = (
        "检测到二维码签到，请立即用手机扫码或按平台要求完成签到。"
        if rollcall.is_qr
        else "检测到新的签到任务，请及时处理。"
    )
    body = "\n".join(
        [
            intro,
            "",
            f"账号：{account_name}",
            f"课程：{course}",
            f"签到方式：{sign_type}",
        ]
    )
    return NotificationMessage(title=f"发现签到任务｜{course}", body=body)


def build_error_message(account_name: str, error: TronClassError) -> NotificationMessage:
    status = error.status_code
    message = str(error)
    details = message.lower()
    if status == 401:
        title = "登录状态失效"
        what = "平台返回 401，当前登录状态无效或已过期。"
        action = "请运行 usst-rollcall login 重新登录，并检查账号密码或自动登录配置。"
    elif status == 429:
        title = "请求过于频繁"
        what = "平台返回 429，本次请求被限流，签到结果尚未确认。"
        action = "程序会按退避策略稍后重试；请勿手动反复查询或提交。"
    elif status in TRANSIENT_HTTP_STATUSES or (status is not None and 500 <= status < 600):
        title = "平台暂时不可用"
        what = f"平台返回 HTTP {status}，可能是临时故障或维护，本次检查未完成。"
        action = "程序会自动退避重试；持续失败时请稍后再运行 poll-once --dry-run 检查。"
    elif status is not None and 300 <= status < 400:
        title = "登录可能已失效"
        what = f"平台返回重定向 HTTP {status}，会话可能已过期。"
        action = "请运行 usst-rollcall login 重新登录；若仍失败，请检查登录地址或平台变更。"
    elif status is not None and 400 <= status < 500:
        title = "请求被平台拒绝"
        what = f"平台返回 HTTP {status}，本次请求未被接受。"
        action = "请检查账号权限、登录状态和配置；必要时以手动方式完成签到。"
    elif any(token in details for token in ("network", "timeout", "timed out", "connect", "getaddrinfo", "ssl")):
        title = "网络异常"
        what = "本次检查因网络或连接错误未完成，签到结果尚未确认。"
        action = "程序会在下一轮自动重试；请检查网络、代理或稍后查看日志。"
    else:
        title = "监控遇到错误"
        what = "本次检查未能完成，程序仍会继续运行。"
        action = "请查看 watch.log；如需人工排查，可运行 poll-once --dry-run。"
    lines = [
        "本次检查没有完成，但不代表签到失败或成功。",
        "",
        f"账号：{account_name}",
        f"发生了什么：{what}",
        f"下一步：{action}",
    ]
    if status is not None:
        lines.append(f"平台状态：HTTP {status}")
    lines.append(f"技术信息：{message}")
    return NotificationMessage(title=f"{title}｜{account_name}", body="\n".join(lines))


def build_sign_message(account_name: str, rollcall: Rollcall, result: SignResult) -> NotificationMessage:
    course = rollcall.display_title
    method = result.method if result.method in SIGN_TYPE_LABELS else rollcall.type_label
    sign_type = _sign_type_label(method)
    common = [
        f"账号：{account_name}",
        f"课程：{course}",
        f"签到方式：{sign_type}",
    ]
    if result.number_code:
        source = f"（字段：{result.number_code_source}）" if result.number_code_source else ""
        common.append(f"签到码：{result.number_code}{source}")
    if not result.success and not result.attempted and (rollcall.is_qr or method == "qrcode"):
        lines = [
            "检测到二维码签到，本工具不会自动提交，请立即手动完成。",
            "",
            *common,
            "下一步：请使用手机扫码或按平台要求完成签到。",
        ]
        return NotificationMessage(title=f"二维码签到，请手动扫码｜{course}", body="\n".join(lines))
    if result.success:
        lines = ["检测到签到，已自动完成，无需手动操作。", "", *common]
        location = _radar_location(result)
        if location:
            lines.append(f"签到地点：{location}")
        lines.append("结果：已签到（平台已确认）")
        return NotificationMessage(title=f"自动签到成功｜{course}", body="\n".join(lines))
    if result.attempted:
        result_line = (
            "结果：平台拒绝了本次提交，未再重试"
            if result.error_kind == "rejected"
            else "结果：自动重试已停止，仍未成功"
        )
        lines = [
            "自动签到未能确认成功。",
            "",
            *common,
            result_line,
            f"原因：{_failure_reason(result)}",
            "下一步：请立即打开课程手动签到，并在平台核实签到记录。",
        ]
        return NotificationMessage(title=f"自动签到未成功｜{course}", body="\n".join(lines))
    lines = [
        "检测到签到，但本次未自动提交。",
        "",
        *common,
        "结果：未自动提交",
        f"原因：{_skip_reason(result)}",
        "下一步：请立即打开课程手动完成签到。",
    ]
    return NotificationMessage(title=f"未自动签到，请手动处理｜{course}", body="\n".join(lines))


def build_expired_message(account_name: str, rollcall: Rollcall, sign_status: str | None) -> NotificationMessage:
    course = rollcall.display_title
    sign_type = _sign_type_label(rollcall.type_label)
    if sign_status == "failed":
        summary = "自动签到未能成功，这条签到任务已经过期。"
    else:
        summary = "这条签到任务已经过期，平台尚未确认你已签到。"
    body = "\n".join(
        [
            summary,
            "",
            f"账号：{account_name}",
            f"课程：{course}",
            f"签到方式：{sign_type}",
            "状态：已过期",
            "处理建议：请尽快登录平台核实签到记录；如未签到成功，请联系老师处理。",
        ]
    )
    return NotificationMessage(title=f"签到已过期｜{course}", body=body)


def _sign_type_label(type_label: str) -> str:
    return SIGN_TYPE_LABELS.get(type_label, "其他签到")


def _radar_location(result: SignResult) -> str | None:
    if result.method != "radar":
        return None
    match = RADAR_LOCATION_PATTERN.match(result.message.strip())
    return match.group("location") if match else None


def _failure_reason(result: SignResult) -> str:
    message = result.message.lower()
    if "platform rejected submission" in message:
        return "平台拒绝了本次提交"
    if any(token in message for token in ("could not be verified", "not recognized", "did not confirm")):
        return "提交后未能确认签到状态"
    if "network error" in message or "timed out" in message or "timeout" in message:
        return "网络异常，未能确认签到结果"
    return "平台未确认本次签到成功"


def _skip_reason(result: SignResult) -> str:
    message = result.message.lower()
    for prefix, label in ACTIONABLE_SKIP_REASONS:
        if message.startswith(prefix):
            return label
    return "当前签到不满足自动提交条件"


def _result_needs_notification(rollcall: Rollcall, result: SignResult) -> bool:
    if result.success or result.attempted:
        return True
    # 已过期、已签到或平台状态不可签的任务正常跳过，不推送“未自动签到”。
    return should_skip_rollcall(rollcall) is None


def _for_notification(error: Exception) -> TronClassError:
    if isinstance(error, TronClassError):
        return error
    return TronClassError(f"{type(error).__name__}: {error}")


def is_transient_poll_error(error: BaseException) -> bool:
    if isinstance(error, httpx.HTTPError):
        return True
    if isinstance(error, TronClassError):
        status = error.status_code
        return status in TRANSIENT_HTTP_STATUSES or (status is not None and 500 <= status < 600)
    return False


def notify_error_once(
    account_id: str,
    account_name: str,
    state: StateStore,
    notifier: Notifier,
    error: TronClassError,
    cooldown_seconds: float,
) -> bool:
    alert_key = f"poll_error:{error.status_code or 'unknown'}"
    if not state.should_send_alert(account_id, alert_key, cooldown_seconds):
        return False
    sent = notifier.send(build_error_message(account_name, error))
    if notifier.is_delivered(sent):
        state.mark_alert_sent(account_id, alert_key)
        return True
    return False


def apply_cached_radar_location(
    state: StateStore,
    account_id: str,
    rollcall: Rollcall,
    sign_config: SignConfig,
) -> SignConfig:
    """Try a course's last confirmed radar location first, then the configured list."""
    if (
        not sign_config.enabled
        or not sign_config.radar_enabled
        or not rollcall.is_radar
        or rollcall.is_qr
        or rollcall.is_number
    ):
        return sign_config
    course_key = rollcall.course_key
    if not course_key:
        return sign_config
    row = state.get_cached_radar_location(account_id, course_key)
    if row is None:
        return sign_config
    cached = RadarLocationConfig(
        name=row.get("name") or None,
        latitude=float(row["latitude"]),
        longitude=float(row["longitude"]),
        accuracy=float(row["accuracy"]),
        altitude=float(row["altitude"] if row.get("altitude") is not None else 0.0),
        altitude_accuracy=row.get("altitude_accuracy"),
        heading=row.get("heading"),
        speed=row.get("speed"),
    )
    configured = list(sign_config.radar_locations)
    if not configured:
        legacy = sign_config.radar_location
        if legacy.latitude is not None and legacy.longitude is not None:
            configured = [legacy]
    # If the cached coordinates are also in the configured list, keep the
    # latest configured fields (such as a tuned accuracy) and simply move it first.
    for index, location in enumerate(configured):
        if (
            location.latitude is not None
            and location.longitude is not None
            and float(location.latitude) == cached.latitude
            and float(location.longitude) == cached.longitude
        ):
            ordered = [location, *configured[:index], *configured[index + 1 :]]
            return sign_config.model_copy(update={"radar_locations": ordered})
    return sign_config.model_copy(update={"radar_locations": [cached, *configured]})


def record_sign_result(
    account_id: str,
    rollcall: Rollcall,
    result: SignResult,
    state: StateStore,
    *,
    notifier: Notifier | None,
    sign_config: SignConfig,
) -> bool:
    """记录签到结果；最终结果只有在本次允许通知时才留作待投递。"""
    attempt_count = state.mark_sign_result(account_id, rollcall.key, result)
    if result.success and result.method == "radar" and result.submitted_location and rollcall.course_key:
        state.remember_radar_location(
            account_id,
            rollcall.course_key,
            rollcall.display_title,
            result.submitted_location,
        )
    retry_pending = state.is_sign_retry_pending(
        account_id,
        rollcall.key,
        max_attempts=sign_config.retry_max_attempts,
    )
    if retry_pending:
        delay_seconds = compute_backoff_delay(
            attempt_count,
            base_seconds=sign_config.retry_backoff_base_seconds,
            max_seconds=sign_config.retry_backoff_max_seconds,
            jitter_ratio=sign_config.retry_backoff_jitter,
            retry_after_seconds=result.retry_after_seconds,
        )
        next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        state.schedule_sign_retry(account_id, rollcall.key, next_retry_at.isoformat())
    final_result = result.success or not retry_pending
    if final_result:
        should_notify = (
            notifier is not None
            and sign_config.notify_result
            and _result_needs_notification(rollcall, result)
        )
        if not should_notify:
            state.mark_result_notified(account_id, rollcall.key)
    return retry_pending


def _send_tracked(
    state: StateStore,
    notifier: Notifier,
    account_id: str,
    rollcall_key: str,
    message: NotificationMessage,
    *,
    include_detection: bool,
    include_result: bool,
    include_expiry: bool = False,
) -> bool:
    detection_attempts = (
        state.mark_notification_attempt(account_id, rollcall_key) if include_detection else None
    )
    result_attempts = (
        state.mark_result_notification_attempt(account_id, rollcall_key) if include_result else None
    )
    expiry_attempts = (
        state.mark_expiry_notification_attempt(account_id, rollcall_key) if include_expiry else None
    )
    sent = notifier.send(message)
    if notifier.is_delivered(sent):
        if include_detection:
            state.mark_notified(account_id, rollcall_key)
        if include_result:
            state.mark_result_notified(account_id, rollcall_key)
        if include_expiry:
            state.mark_expiry_notified(account_id, rollcall_key)
        return True
    exhausted = (
        detection_attempts is not None and detection_attempts >= NOTIFICATION_RETRY_MAX_ATTEMPTS
    ) or (result_attempts is not None and result_attempts >= NOTIFICATION_RETRY_MAX_ATTEMPTS)
    exhausted = exhausted or (
        expiry_attempts is not None and expiry_attempts >= NOTIFICATION_RETRY_MAX_ATTEMPTS
    )
    if exhausted:
        console.print(f"[{account_id}] 通知发送失败，已重试 {NOTIFICATION_RETRY_MAX_ATTEMPTS} 次，请检查通知配置。")
    return False


def deliver_rollcall_notifications(
    account_id: str,
    account_name: str,
    state: StateStore,
    notifier: Notifier | None,
    rollcall: Rollcall,
    sign_config: SignConfig | None,
) -> bool:
    """投递当前任务的通知：成功时把发现提醒和最终结果合并成一封。"""
    if notifier is None:
        return False
    notify_result = bool(sign_config and sign_config.notify_result)
    max_sign_attempts = sign_config.retry_max_attempts if sign_config else 10
    final_result = state.get_final_sign_result(
        account_id,
        rollcall.key,
        max_attempts=max_sign_attempts,
    )
    if final_result is not None and not notify_result:
        state.mark_result_notified(account_id, rollcall.key)
        final_result = None
    if final_result is not None and state.was_result_notified(account_id, rollcall.key):
        return False
    if final_result is None and should_skip_rollcall(rollcall) is not None:
        return False
    if (
        final_result is None
        and sign_config
        and sign_config.enabled
        and notify_result
        and state.is_sign_retry_pending(
            account_id,
            rollcall.key,
            max_attempts=sign_config.retry_max_attempts,
        )
    ):
        return False
    detection_due = (
        not state.was_notified(account_id, rollcall.key)
        and state.should_attempt_notification(
            account_id,
            rollcall.key,
            max_attempts=NOTIFICATION_RETRY_MAX_ATTEMPTS,
        )
    )
    result_due = (
        final_result is not None
        and notify_result
        and state.should_attempt_result_notification(
            account_id,
            rollcall.key,
            max_attempts=NOTIFICATION_RETRY_MAX_ATTEMPTS,
        )
    )
    if not detection_due and not result_due:
        return False
    if result_due:
        message = build_sign_message(account_name, rollcall, final_result)
        return _send_tracked(
            state,
            notifier,
            account_id,
            rollcall.key,
            message,
            include_detection=detection_due,
            include_result=True,
        )
    message = build_rollcall_message(account_name, rollcall)
    return _send_tracked(
        state,
        notifier,
        account_id,
        rollcall.key,
        message,
        include_detection=True,
        include_result=False,
    )


def flush_pending_result_notifications(
    account_id: str,
    account_name: str,
    state: StateStore,
    notifier: Notifier | None,
    sign_config: SignConfig | None,
    *,
    skip_keys: set[str] | None = None,
) -> int:
    """补发已定案但尚未送达的结果，包括发送失败、进程重启或任务已从列表消失的情况。"""
    if notifier is None or sign_config is None or not sign_config.notify_result:
        return 0
    delivered = 0
    skip = skip_keys or set()
    pending = state.list_pending_final_results(max_attempts=sign_config.retry_max_attempts)
    for row, result in pending:
        rollcall_key = row["rollcall_key"]
        if rollcall_key in skip:
            continue
        if not state.should_attempt_result_notification(
            account_id,
            rollcall_key,
            max_attempts=NOTIFICATION_RETRY_MAX_ATTEMPTS,
        ):
            continue
        rollcall = Rollcall(
            id=rollcall_key,
            course_title=row["course_title"],
            is_radar=row["type_label"] == "radar",
            is_number=row["type_label"] == "number",
        )
        include_detection = (
            not state.was_notified(account_id, rollcall_key)
            and state.should_attempt_notification(
                account_id,
                rollcall_key,
                max_attempts=NOTIFICATION_RETRY_MAX_ATTEMPTS,
            )
        )
        message = build_sign_message(account_name, rollcall, result)
        if _send_tracked(
            state,
            notifier,
            account_id,
            rollcall_key,
            message,
            include_detection=include_detection,
            include_result=True,
        ):
            delivered += 1
    return delivered


def _expiry_alert_needed(
    account_id: str,
    rollcall: Rollcall,
    state: StateStore,
    *,
    max_sign_attempts: int,
) -> bool:
    final_result = state.get_final_sign_result(
        account_id,
        rollcall.key,
        max_attempts=max_sign_attempts,
    )
    if final_result is not None and final_result.success:
        return False
    attendance = (rollcall.status or "").strip().lower()
    return attendance not in COMPLETED_STATUSES


def handle_expired_rollcall(
    account_id: str,
    account_name: str,
    state: StateStore,
    notifier: Notifier | None,
    rollcall: Rollcall,
    sign_config: SignConfig | None,
) -> bool:
    """观察到期任务时记录一次到期，并为尚未确认签到的任务发送/重试提醒。"""
    if not is_rollcall_expired(rollcall):
        return False
    state.mark_expired_seen(account_id, rollcall.key)
    max_sign_attempts = sign_config.retry_max_attempts if sign_config else 10
    if notifier is None or not _expiry_alert_needed(
        account_id,
        rollcall,
        state,
        max_sign_attempts=max_sign_attempts,
    ):
        state.mark_expiry_notified(account_id, rollcall.key)
        return False
    if not state.should_attempt_expiry_notification(
        account_id,
        rollcall.key,
        max_attempts=NOTIFICATION_RETRY_MAX_ATTEMPTS,
    ):
        return False
    message = build_expired_message(
        account_name,
        rollcall,
        state.get_sign_status(account_id, rollcall.key),
    )
    return _send_tracked(
        state,
        notifier,
        account_id,
        rollcall.key,
        message,
        include_detection=False,
        include_result=False,
        include_expiry=True,
    )


def flush_pending_expiry_notifications(
    account_id: str,
    account_name: str,
    state: StateStore,
    notifier: Notifier | None,
    *,
    skip_keys: set[str] | None = None,
) -> int:
    if notifier is None:
        return 0
    delivered = 0
    skip = skip_keys or set()
    for row in state.list_pending_expiry_notifications(max_attempts=NOTIFICATION_RETRY_MAX_ATTEMPTS):
        rollcall_key = row["rollcall_key"]
        if rollcall_key in skip:
            continue
        type_label = row["type_label"] or "unknown"
        rollcall = Rollcall(
            id=rollcall_key,
            course_title=row["course_title"],
            is_radar=type_label == "radar",
            is_number=type_label == "number",
            is_qrcode=type_label == "qrcode",
        )
        message = build_expired_message(account_name, rollcall, row["sign_status"])
        if _send_tracked(
            state,
            notifier,
            account_id,
            rollcall_key,
            message,
            include_detection=False,
            include_result=False,
            include_expiry=True,
        ):
            delivered += 1
    return delivered


def fetch_active_rollcalls(client: Any) -> RollcallResponse:
    """优先走两路合并；只实现单路 get_rollcalls 的测试替身继续兼容。"""
    getter = getattr(client, "get_active_rollcalls", None)
    if callable(getter):
        return getter()
    return client.get_rollcalls()


def poll_once(
    account_id: str,
    account_name: str,
    client: TronClassClient,
    state: StateStore,
    notifier: Notifier | None = None,
    sign_config: SignConfig | None = None,
) -> list[Rollcall]:
    response = fetch_active_rollcalls(client)
    for source, error in response.source_errors.items():
        console.print(f"[{account_id}] 签到来源 {source} 暂不可用，已保留其他来源：{error}")
    new_rollcalls: list[Rollcall] = []
    for rollcall in response.rollcalls:
        is_new = state.upsert_seen(account_id, rollcall)
        if is_new:
            new_rollcalls.append(rollcall)
        if (
            sign_config
            and sign_config.enabled
            and not is_rollcall_expired(rollcall)
            and state.should_attempt_sign(
                account_id,
                rollcall.key,
                max_attempts=sign_config.retry_max_attempts,
            )
        ):
            try:
                runtime_sign_config = apply_cached_radar_location(state, account_id, rollcall, sign_config)
                result = attempt_sign(client, rollcall, runtime_sign_config)
            except TronClassError as error:
                if error.status_code == 401:
                    raise
                retryable, kind, retry_after = classify_exception(error)
                result = SignResult(
                    attempted=True,
                    success=False,
                    method=rollcall.type_label,
                    message=str(error),
                    rollcall_id=rollcall.key,
                    retryable=retryable,
                    error_kind=kind,
                    retry_after_seconds=retry_after,
                )
            retry_pending = record_sign_result(
                account_id,
                rollcall,
                result,
                state,
                notifier=notifier,
                sign_config=sign_config,
            )
            if not result.success and retry_pending:
                console.print(f"[{account_id}] 自动签到未成功，稍后重试：{result.message}")
        deliver_rollcall_notifications(
            account_id,
            account_name,
            state,
            notifier,
            rollcall,
            sign_config,
        )
        handle_expired_rollcall(
            account_id,
            account_name,
            state,
            notifier,
            rollcall,
            sign_config,
        )
    if notifier is not None:
        flush_pending_result_notifications(
            account_id,
            account_name,
            state,
            notifier,
            sign_config,
            skip_keys={rollcall.key for rollcall in response.rollcalls},
        )
        flush_pending_expiry_notifications(
            account_id,
            account_name,
            state,
            notifier,
            skip_keys={rollcall.key for rollcall in response.rollcalls},
        )
    return new_rollcalls


def watch(
    account_id: str,
    account_name: str,
    client: TronClassClient,
    state: StateStore,
    notifier: Notifier,
    *,
    interval_seconds: float,
    alert_cooldown_seconds: float,
    active_start: str,
    active_end: str,
    timezone_name: str,
    sign_config: SignConfig | None = None,
    prepare_session: Callable[[], None] | None = None,
    recover_session: Callable[[], bool] | None = None,
    stop_after: int | None = None,
    on_tick: Callable[[int, int, bool], None] | None = None,
    poll_backoff_base_seconds: float = 30.0,
    poll_backoff_max_seconds: float = 300.0,
    poll_backoff_jitter: float = 0.2,
) -> None:
    tick = 0
    transient_failures = 0
    start_time = parse_clock(active_start)
    end_time = parse_clock(active_end)
    while True:
        tick += 1
        active = is_within_active_window(now_in_timezone(timezone_name), start_time, end_time)
        if not active:
            if on_tick:
                on_tick(tick, 0, False)
            if stop_after is not None and tick >= stop_after:
                return
            time.sleep(interval_seconds)
            continue
        poll_succeeded = False
        transient_failure = False
        try:
            if prepare_session:
                prepare_session()
            new_rollcalls = poll_once(account_id, account_name, client, state, notifier, sign_config)
            poll_succeeded = True
        except TronClassError as error:
            recovered = False
            if error.status_code == 401 and recover_session:
                try:
                    recovered = recover_session()
                except Exception as recovery_error:
                    notify_error_once(
                        account_id,
                        account_name,
                        state,
                        notifier,
                        _for_notification(recovery_error),
                        alert_cooldown_seconds,
                    )
                    new_rollcalls = []
                    transient_failure = is_transient_poll_error(recovery_error)
                else:
                    if not recovered:
                        notify_error_once(
                            account_id,
                            account_name,
                            state,
                            notifier,
                            error,
                            alert_cooldown_seconds,
                        )
                        new_rollcalls = []
            else:
                notify_error_once(
                    account_id,
                    account_name,
                    state,
                    notifier,
                    error,
                    alert_cooldown_seconds,
                )
                new_rollcalls = []
                transient_failure = is_transient_poll_error(error)
            if recovered:
                try:
                    new_rollcalls = poll_once(account_id, account_name, client, state, notifier, sign_config)
                    poll_succeeded = True
                except Exception as retry_error:
                    notify_error_once(
                        account_id,
                        account_name,
                        state,
                        notifier,
                        _for_notification(retry_error),
                        alert_cooldown_seconds,
                    )
                    new_rollcalls = []
                    transient_failure = is_transient_poll_error(retry_error)
        except httpx.HTTPError as error:
            notify_error_once(
                account_id,
                account_name,
                state,
                notifier,
                TronClassError(f"network error: {error}"),
                alert_cooldown_seconds,
            )
            new_rollcalls = []
            transient_failure = True
        except Exception as error:
            notify_error_once(
                account_id,
                account_name,
                state,
                notifier,
                TronClassError(f"watcher error: {error}"),
                alert_cooldown_seconds,
            )
            new_rollcalls = []
        if poll_succeeded:
            transient_failures = 0
        elif transient_failure:
            transient_failures += 1
        else:
            transient_failures = 0
        if on_tick:
            on_tick(tick, len(new_rollcalls), True)
        if stop_after is not None and tick >= stop_after:
            return
        sleep_seconds = interval_seconds
        if transient_failures:
            backoff = compute_backoff_delay(
                transient_failures,
                base_seconds=poll_backoff_base_seconds,
                max_seconds=poll_backoff_max_seconds,
                jitter_ratio=poll_backoff_jitter,
            )
            sleep_seconds = max(sleep_seconds, backoff)
        time.sleep(sleep_seconds)
