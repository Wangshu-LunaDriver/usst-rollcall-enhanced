from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterator
from typing import Any, NamedTuple

import httpx

from .client import TronClassClient, TronClassError
from .config import RadarLocationConfig, SignConfig
from .models import Rollcall, SignResult
from .retry_policy import TRANSIENT_HTTP_STATUSES


COMPLETED_STATUSES = {"on_call_fine", "attended", "present", "signed", "submitted"}
EXPIRED_STATUSES = {"expired", "ended"}
FAILED_STATUS_VALUES = {"error", "failed", "failure", "fail", "invalid", "rejected", "denied"}
NON_RETRYABLE_KINDS = frozenset(
    {"rejected", "http_client_error", "http_redirect", "auth_required", "unexpected_error", "http_error"}
)


def classify_exception(exc: BaseException) -> tuple[bool, str, float | None]:
    """Classify an exception as transient/retryable or terminal.

    Returns ``(retryable, error_kind, retry_after_seconds)``. Authentication
    failures are handled by the caller so the session can be refreshed.
    """
    if isinstance(exc, TronClassError):
        status = exc.status_code
        if status == 429:
            return True, "rate_limited", exc.retry_after_seconds
        if status in TRANSIENT_HTTP_STATUSES or (status is not None and 500 <= status < 600):
            return True, "transient_http", exc.retry_after_seconds
        if status in (401, 403):
            return False, "auth_required", None
        if status is not None and 400 <= status < 500:
            return False, "http_client_error", None
        if status is not None and 300 <= status < 400:
            return False, "http_redirect", None
        if status is None:
            return True, "invalid_response", None
        return False, "http_error", None
    if isinstance(exc, httpx.TimeoutException):
        return True, "timeout", None
    if isinstance(exc, httpx.HTTPError):
        return True, "network", None
    return False, "unexpected_error", None


def _is_false_flag(value: Any) -> bool:
    return value is False or value == 0 or (
        isinstance(value, str) and value.strip().lower() in {"false", "0"}
    )


def _walk_payload(payload: Any) -> Iterator[Any]:
    if isinstance(payload, dict):
        yield payload
        for value in payload.values():
            yield from _walk_payload(value)
    elif isinstance(payload, list):
        for item in payload:
            yield from _walk_payload(item)


def _summarize_payload(payload: Any) -> str:
    if payload is None:
        return "empty response"
    try:
        text = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(payload)
    if len(text) > 240:
        return text[:237] + "..."
    return text


def payload_indicates_failure(payload: Any) -> bool:
    for item in _walk_payload(payload):
        if not isinstance(item, dict):
            continue
        for key in ("success", "ok", "is_success"):
            if key in item and _is_false_flag(item[key]):
                return True
        if item.get("error") not in (None, "", False, {}, []):
            return True
        status = item.get("status")
        if isinstance(status, str) and status.strip().lower() in FAILED_STATUS_VALUES:
            return True
    return False


def rollcall_status_from_detail(payload: Any) -> bool | None:
    """True 表示已签到，False 表示有明确状态但未签到，None 表示无法判断。"""
    saw_status = False
    for item in _walk_payload(payload):
        if not isinstance(item, dict):
            continue
        for key in ("status", "rollcall_status", "attendance_status"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                saw_status = True
                if value.strip().lower() in COMPLETED_STATUSES:
                    return True
        for key in ("signed", "is_signed", "submitted", "is_submitted"):
            value = item.get(key)
            if isinstance(value, bool):
                saw_status = True
                if value:
                    return True
    return False if saw_status else None


def confirm_sign_submission(
    client: TronClassClient,
    rollcall_id: str,
    payload: Any,
) -> tuple[bool | None, str, str | None, float | None]:
    """Return ``(confirmed, message, error_kind, retry_after_seconds)``."""
    if payload_indicates_failure(payload):
        return False, f"platform rejected submission: {_summarize_payload(payload)}", "rejected", None
    try:
        detail = client.get_student_rollcalls(rollcall_id)
    except Exception as exc:
        _, kind, retry_after = classify_exception(exc)
        if kind == "unexpected_error":
            kind = "unconfirmed"
        return None, f"submission status could not be verified: {exc}", kind, retry_after
    confirmed = rollcall_status_from_detail(detail)
    if confirmed is True:
        return True, "sign status confirmed", None, None
    if confirmed is False:
        return False, f"platform did not confirm sign: {_summarize_payload(detail)}", "unconfirmed", None
    return None, f"submission status response not recognized: {_summarize_payload(detail)}", "unconfirmed", None


_NUMBER_CODE_FIELDS = ("number_code", "numberCode")
_NUMBER_CODE_PATTERN = re.compile(r"[0-9]{4}")


class NumberCodeMatch(NamedTuple):
    code: str
    source: str


def extract_number_code(payload: Any) -> NumberCodeMatch | None:
    """只从签到详情顶层的数字码字段读取四位 ASCII 数字，其他字段一律忽略。"""
    if not isinstance(payload, dict):
        return None
    for key in _NUMBER_CODE_FIELDS:
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            value = str(value)
        elif isinstance(value, str):
            value = value.strip()
        else:
            continue
        if _NUMBER_CODE_PATTERN.fullmatch(value):
            return NumberCodeMatch(code=value, source=key)
    return None


def find_number_code(payload: Any) -> str | None:
    match = extract_number_code(payload)
    return match.code if match is not None else None


def is_rollcall_expired(rollcall: Rollcall) -> bool:
    if rollcall.is_expired:
        return True
    return any(
        str(value).strip().lower() in EXPIRED_STATUSES
        for value in (rollcall.status, rollcall.rollcall_status)
        if value
    )


def should_skip_rollcall(rollcall: Rollcall) -> str | None:
    if is_rollcall_expired(rollcall):
        return "rollcall is expired"
    status = (rollcall.status or rollcall.rollcall_status or "").strip().lower()
    if status in COMPLETED_STATUSES:
        return f"rollcall is already completed: {status}"
    if status and status != "absent":
        return f"rollcall status is not signable: {status}"
    return None


def resolve_device_id(config: SignConfig) -> str:
    return config.device_id or uuid.uuid4().hex


def build_radar_payload(
    config: SignConfig,
    location: RadarLocationConfig | None = None,
    device_id: str | None = None,
) -> dict[str, Any]:
    location = location or config.radar_location
    return {
        "accuracy": location.accuracy,
        "altitude": location.altitude,
        "altitudeAccuracy": location.altitude_accuracy,
        "deviceId": device_id or resolve_device_id(config),
        "heading": location.heading,
        "latitude": location.latitude,
        "longitude": location.longitude,
        "speed": location.speed,
    }


def attempt_sign(client: TronClassClient, rollcall: Rollcall, config: SignConfig) -> SignResult:
    rollcall_id = rollcall.key
    if not config.enabled:
        return SignResult(
            attempted=False,
            success=False,
            method="disabled",
            message="auto sign is disabled",
            rollcall_id=rollcall_id,
        )

    skip_reason = should_skip_rollcall(rollcall)
    if skip_reason:
        return SignResult(
            attempted=False,
            success=False,
            method=rollcall.type_label,
            message=skip_reason,
            rollcall_id=rollcall_id,
        )
    if rollcall.is_qr:
        return SignResult(
            attempted=False,
            success=False,
            method="qrcode",
            message="qrcode sign is not supported",
            rollcall_id=rollcall_id,
        )

    try:
        if rollcall.is_number:
            return attempt_number_sign(client, rollcall_id, config)
        if rollcall.is_radar:
            return attempt_radar_sign(client, rollcall_id, config)
    except TronClassError as error:
        if error.status_code == 401:
            raise
        retryable, kind, retry_after = classify_exception(error)
        return SignResult(
            attempted=True,
            success=False,
            method=rollcall.type_label,
            message=str(error),
            rollcall_id=rollcall_id,
            retryable=retryable,
            error_kind=kind,
            retry_after_seconds=retry_after,
        )
    except Exception as exc:
        retryable, kind, retry_after = classify_exception(exc)
        return SignResult(
            attempted=True,
            success=False,
            method=rollcall.type_label,
            message=f"sign failed before submit: {exc}",
            rollcall_id=rollcall_id,
            retryable=retryable,
            error_kind=kind,
            retry_after_seconds=retry_after,
        )

    return SignResult(
        attempted=False,
        success=False,
        method=rollcall.type_label,
        message="unsupported rollcall type",
        rollcall_id=rollcall_id,
    )


def attempt_number_sign(client: TronClassClient, rollcall_id: str, config: SignConfig) -> SignResult:
    if not config.number_enabled:
        return SignResult(
            attempted=False,
            success=False,
            method="number",
            message="number sign is disabled",
            rollcall_id=rollcall_id,
        )
    detail = client.get_student_rollcalls(rollcall_id)
    match = extract_number_code(detail)
    if match is None:
        return SignResult(
            attempted=False,
            success=False,
            method="number",
            message="number code was not found in student_rollcalls response",
            rollcall_id=rollcall_id,
            raw=detail,
            retryable=False,
            error_kind="number_code_unavailable",
        )
    raw = client.answer_number_rollcall(rollcall_id, match.code, resolve_device_id(config))
    confirmed, message, kind, retry_after = confirm_sign_submission(client, rollcall_id, raw)
    if confirmed is True:
        return SignResult(
            attempted=True,
            success=True,
            method="number",
            message=f"number rollcall signed with code {match.code} from {match.source}; {message}",
            rollcall_id=rollcall_id,
            raw=raw,
            number_code=match.code,
            number_code_source=match.source,
        )
    retryable = kind not in NON_RETRYABLE_KINDS
    return SignResult(
        attempted=True,
        success=False,
        method="number",
        message=f"number rollcall not confirmed using code {match.code} from {match.source}; {message}",
        rollcall_id=rollcall_id,
        raw=raw,
        retryable=retryable,
        error_kind=kind or "unconfirmed",
        retry_after_seconds=retry_after,
        number_code=match.code,
        number_code_source=match.source,
    )


def attempt_radar_sign(client: TronClassClient, rollcall_id: str, config: SignConfig) -> SignResult:
    if not config.radar_enabled:
        return SignResult(
            attempted=False,
            success=False,
            method="radar",
            message="radar sign is disabled",
            rollcall_id=rollcall_id,
        )
    candidates = config.radar_locations or [config.radar_location]
    configured = [
        (index, location)
        for index, location in enumerate(candidates, start=1)
        if location.latitude is not None and location.longitude is not None
    ]
    if not configured:
        return SignResult(
            attempted=False,
            success=False,
            method="radar",
            message="radar latitude/longitude are not configured",
            rollcall_id=rollcall_id,
        )
    device_id = resolve_device_id(config)
    failures: list[str] = []
    candidate_kinds: list[str] = []
    candidate_retryable: list[bool] = []
    retry_after_values: list[float] = []
    last_raw: Any = None
    for index, location in configured:
        label = location.name or f"radar location {index}"
        try:
            raw = client.answer_radar_rollcall(
                rollcall_id,
                build_radar_payload(config, location, device_id),
            )
        except Exception as exc:
            if isinstance(exc, TronClassError) and exc.status_code == 401:
                raise
            failures.append(f"{label}: {exc}")
            retryable, kind, retry_after = classify_exception(exc)
            candidate_kinds.append(kind)
            candidate_retryable.append(retryable)
            if retry_after is not None:
                retry_after_values.append(retry_after)
            continue
        last_raw = raw
        confirmed, message, kind, retry_after = confirm_sign_submission(client, rollcall_id, raw)
        if confirmed is True:
            return SignResult(
                attempted=True,
                success=True,
                method="radar",
                message=f"radar rollcall signed via {label}; {message}",
                rollcall_id=rollcall_id,
                raw=raw,
                submitted_location=location.model_dump(),
            )
        failures.append(f"{label}: {message}")
        candidate_kinds.append(kind or "unconfirmed")
        candidate_retryable.append(kind not in NON_RETRYABLE_KINDS)
        if retry_after is not None:
            retry_after_values.append(retry_after)
    retryable = any(candidate_retryable)
    error_kind = next(
        (kind for kind, can_retry in zip(candidate_kinds, candidate_retryable) if can_retry == retryable),
        "unconfirmed",
    )
    return SignResult(
        attempted=True,
        success=False,
        method="radar",
        message="radar sign not confirmed: " + "; ".join(failures),
        rollcall_id=rollcall_id,
        raw=last_raw,
        retryable=retryable,
        error_kind=error_kind,
        retry_after_seconds=max(retry_after_values) if retry_after_values else None,
    )
