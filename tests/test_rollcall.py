from __future__ import annotations

import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from usst_rollcall.client import TronClassClient, TronClassError
from usst_rollcall.config import (
    AccountConfig,
    BarkConfig,
    ConsoleConfig,
    EmailConfig,
    HttpConfig,
    NotifyConfig,
    RadarLocationConfig,
    SignConfig,
)
from usst_rollcall.diagnostics import describe_sign_plan
from usst_rollcall.instance_lock import SingleInstanceLock
from usst_rollcall.logging_utils import TimestampedRotatingWriter
from usst_rollcall.models import NotificationMessage, Rollcall, RollcallResponse, SignResult
from usst_rollcall.notify import Notifier, compose_email
from usst_rollcall.retry_policy import compute_backoff_delay, parse_retry_after
from usst_rollcall.session import SessionStore
from usst_rollcall.signer import (
    attempt_number_sign,
    attempt_radar_sign,
    attempt_sign,
    classify_exception,
    extract_number_code,
    find_number_code,
)
from usst_rollcall.state import StateStore
from usst_rollcall.watcher import (
    NOTIFICATION_RETRY_MAX_ATTEMPTS,
    apply_cached_radar_location,
    build_error_message,
    build_sign_message,
    notify_error_once,
    poll_once,
    watch,
)


class FakeSignClient:
    def __init__(self, *, radar_responses=None, number_responses=None, details=None):
        self.radar_responses = list(radar_responses or [])
        self.number_responses = list(number_responses or [])
        self.details = list(details or [])
        self.radar_payloads = []
        self.number_payloads = []
        self.detail_calls = 0

    def answer_radar_rollcall(self, rollcall_id, payload):
        self.radar_payloads.append(payload)
        return self._next(self.radar_responses)

    def answer_number_rollcall(self, rollcall_id, number_code, device_id):
        self.number_payloads.append((number_code, device_id))
        return self._next(self.number_responses)

    def get_student_rollcalls(self, rollcall_id):
        self.detail_calls += 1
        return self._next(self.details, default={})

    @staticmethod
    def _next(values, default=None):
        if not values:
            return default
        item = values.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def make_radar_config():
    return SignConfig(
        enabled=True,
        radar_enabled=True,
        notify_result=False,
        device_id="device",
        radar_locations=[
            RadarLocationConfig(name="A", latitude=31.0, longitude=121.0),
            RadarLocationConfig(name="B", latitude=31.1, longitude=121.1),
        ],
    )


def make_rollcall(**overrides):
    values = {
        "id": "r1",
        "course_title": "Math",
        "is_radar": True,
        "is_expired": False,
        "status": "absent",
    }
    values.update(overrides)
    return Rollcall(**values)


class SignerTests(unittest.TestCase):
    def test_number_extraction_requires_explicit_four_digit_field(self):
        valid = [
            ({"number_code": "0042"}, "0042", "number_code"),
            ({"number_code": " 4829 "}, "4829", "number_code"),
            ({"number_code": 4829}, "4829", "number_code"),
            ({"numberCode": "0067"}, "0067", "numberCode"),
            ({"number_code": "123", "numberCode": "4829"}, "4829", "numberCode"),
        ]
        for payload, expected, source in valid:
            with self.subTest(payload=payload):
                self.assertEqual(find_number_code(payload), expected)
                match = extract_number_code(payload)
                self.assertIsNotNone(match)
                self.assertEqual(match.code, expected)
                self.assertEqual(match.source, source)

        invalid = [
            None,
            [],
            {},
            {"status": "absent"},
            {"number": "1234"},
            {"course": {"number_code": "1234"}},
            {"number_code": None},
            {"number_code": ""},
            {"number_code": "123"},
            {"number_code": "12345"},
            {"number_code": "12a4"},
            {"number_code": "12 4"},
            {"number_code": "１２３４"},
            {"number_code": True},
            {"number_code": False},
            {"number_code": 1234.0},
            {"number_code": 0},
            {"number_code": -1234},
            {"number_code": ["1234"]},
            {"number_code": {"value": "1234"}},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                self.assertIsNone(find_number_code(payload))
                self.assertIsNone(extract_number_code(payload))

    def test_number_sign_does_not_submit_non_code_fields(self):
        config = SignConfig(enabled=True, number_enabled=True, device_id="dev")
        client = FakeSignClient(
            number_responses=[None],
            details=[{"number": "1234", "course": {"number_code": "5678"}}],
        )
        result = attempt_number_sign(client, "r1", config)
        self.assertFalse(result.success)
        self.assertFalse(result.attempted)
        self.assertEqual(result.error_kind, "number_code_unavailable")
        self.assertEqual(client.number_payloads, [])

    def test_radar_explicit_failure_tries_next_candidate(self):
        client = FakeSignClient(
            radar_responses=[{"success": False, "message": "too far"}, {"success": True}],
            details=[{"status": "present"}],
        )
        result = attempt_radar_sign(client, "r1", make_radar_config())
        self.assertTrue(result.success)
        self.assertEqual(len(client.radar_payloads), 2)
        self.assertIn("B", result.message)
        self.assertEqual(result.submitted_location["name"], "B")

    def test_radar_explicit_success_still_requires_status_confirmation(self):
        client = FakeSignClient(
            radar_responses=[{"success": True}],
            details=[{"status": "absent"}, {}],
        )
        result = attempt_radar_sign(client, "r1", make_radar_config())
        self.assertFalse(result.success)
        self.assertEqual(len(client.radar_payloads), 2)
        self.assertEqual(client.detail_calls, 2)

    def test_radar_empty_response_requires_status_confirmation(self):
        client = FakeSignClient(
            radar_responses=[None, None],
            details=[{"status": "absent"}, {"status": "on_call_fine"}],
        )
        result = attempt_radar_sign(client, "r1", make_radar_config())
        self.assertTrue(result.success)
        self.assertEqual(len(client.radar_payloads), 2)
        self.assertEqual(client.detail_calls, 2)
        self.assertIn("B", result.message)

    def test_radar_all_candidates_unconfirmed_is_retryable_failure(self):
        client = FakeSignClient(
            radar_responses=[None, None],
            details=[{"status": "absent"}, {"status": "absent"}],
        )
        result = attempt_radar_sign(client, "r1", make_radar_config())
        self.assertFalse(result.success)
        self.assertTrue(result.attempted)
        self.assertTrue(result.retryable)
        self.assertEqual(len(client.radar_payloads), 2)

    def test_radar_verification_error_continues_to_next_candidate(self):
        client = FakeSignClient(
            radar_responses=[None, None],
            details=[httpx.ConnectError("network down"), {"status": "present"}],
        )
        result = attempt_radar_sign(client, "r1", make_radar_config())
        self.assertTrue(result.success)
        self.assertEqual(len(client.radar_payloads), 2)
        self.assertEqual(client.detail_calls, 2)
        self.assertIn("B", result.message)

    def test_number_sign_confirms_detail_status(self):
        config = SignConfig(enabled=True, number_enabled=True, device_id="dev")
        client = FakeSignClient(
            number_responses=[None],
            details=[{"number_code": "0042"}, {"status": "present"}],
        )
        result = attempt_number_sign(client, "r1", config)
        self.assertTrue(result.success)
        self.assertEqual(client.number_payloads, [("0042", "dev")])
        self.assertEqual(client.detail_calls, 2)
        self.assertEqual(result.number_code, "0042")
        self.assertEqual(result.number_code_source, "number_code")
        self.assertIn("code 0042 from number_code", result.message)

    def test_number_sign_unconfirmed_is_retryable_failure(self):
        config = SignConfig(enabled=True, number_enabled=True, device_id="dev")
        client = FakeSignClient(
            number_responses=[None],
            details=[{"number_code": "0042"}, {"status": "absent"}],
        )
        result = attempt_number_sign(client, "r1", config)
        self.assertFalse(result.success)
        self.assertTrue(result.attempted)
        self.assertTrue(result.retryable)
        self.assertEqual(result.error_kind, "unconfirmed")
        self.assertEqual(result.number_code, "0042")
        self.assertEqual(result.number_code_source, "number_code")
        self.assertIn("code 0042 from number_code", result.message)

    def test_number_sign_rejected_response_is_failure(self):
        config = SignConfig(enabled=True, number_enabled=True, device_id="dev")
        client = FakeSignClient(
            number_responses=[{"success": False}],
            details=[{"number_code": "0042"}],
        )
        result = attempt_number_sign(client, "r1", config)
        self.assertFalse(result.success)
        self.assertTrue(result.attempted)
        self.assertFalse(result.retryable)
        self.assertEqual(result.error_kind, "rejected")
        self.assertEqual(client.detail_calls, 1)

    def test_number_explicit_success_still_requires_status_confirmation(self):
        config = SignConfig(enabled=True, number_enabled=True, device_id="dev")
        client = FakeSignClient(
            number_responses=[{"success": True}],
            details=[{"number_code": "0042"}, {"status": "absent"}],
        )
        result = attempt_number_sign(client, "r1", config)
        self.assertFalse(result.success)
        self.assertTrue(result.attempted)
        self.assertEqual(client.detail_calls, 2)

    def test_number_missing_code_is_terminal_and_needs_manual_action(self):
        config = SignConfig(enabled=True, number_enabled=True, device_id="dev")
        client = FakeSignClient(details=[{"status": "absent"}])
        result = attempt_number_sign(client, "r1", config)
        self.assertFalse(result.success)
        self.assertFalse(result.attempted)
        self.assertFalse(result.retryable)
        self.assertEqual(result.error_kind, "number_code_unavailable")
        self.assertEqual(result.message, "number code was not found in student_rollcalls response")
        self.assertEqual(client.number_payloads, [])

    def test_radar_all_candidates_explicitly_rejected_is_terminal(self):
        client = FakeSignClient(
            radar_responses=[{"success": False}, {"success": False}],
            details=[{"status": "absent"}, {"status": "absent"}],
        )
        result = attempt_radar_sign(client, "r1", make_radar_config())
        self.assertFalse(result.success)
        self.assertTrue(result.attempted)
        self.assertFalse(result.retryable)
        self.assertEqual(result.error_kind, "rejected")
        self.assertEqual(len(client.radar_payloads), 2)

    def test_rate_limited_submission_is_retryable_with_server_delay(self):
        config = SignConfig(enabled=True, number_enabled=True, device_id="dev")
        client = FakeSignClient(
            number_responses=[TronClassError("PUT failed: HTTP 429", status_code=429, retry_after_seconds=120.0)],
            details=[{"number_code": "0042"}],
        )
        rollcall = Rollcall(id="r1", course_title="Math", is_number=True)
        result = attempt_sign(client, rollcall, config)
        self.assertTrue(result.attempted)
        self.assertFalse(result.success)
        self.assertTrue(result.retryable)
        self.assertEqual(result.error_kind, "rate_limited")
        self.assertEqual(result.retry_after_seconds, 120.0)

    def test_client_rejected_submission_is_not_retryable(self):
        config = SignConfig(enabled=True, number_enabled=True, device_id="dev")
        client = FakeSignClient(
            number_responses=[TronClassError("PUT failed: HTTP 400", status_code=400)],
            details=[{"number_code": "0042"}],
        )
        rollcall = Rollcall(id="r1", course_title="Math", is_number=True)
        result = attempt_sign(client, rollcall, config)
        self.assertFalse(result.success)
        self.assertFalse(result.retryable)
        self.assertEqual(result.error_kind, "http_client_error")

    def test_classify_exception_separates_transient_and_terminal_errors(self):
        self.assertEqual(
            classify_exception(TronClassError("busy", status_code=503)),
            (True, "transient_http", None),
        )
        self.assertEqual(
            classify_exception(TronClassError("slow down", status_code=429, retry_after_seconds=7.0)),
            (True, "rate_limited", 7.0),
        )
        self.assertEqual(
            classify_exception(TronClassError("bad request", status_code=400)),
            (False, "http_client_error", None),
        )
        self.assertEqual(
            classify_exception(httpx.ReadTimeout("timed out")),
            (True, "timeout", None),
        )

    def test_client_rejects_redirect_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_store = SessionStore(Path(tmp) / "session.json")
            client = TronClassClient(HttpConfig(), session_store)
            try:
                class RedirectHTTP:
                    def request(self, method, url, **kwargs):
                        return httpx.Response(
                            302,
                            headers={"Location": "/login"},
                            request=httpx.Request(method, "https://1906.usst.edu.cn" + url),
                        )

                    def close(self):
                        pass

                client.client = RedirectHTTP()
                with self.assertRaises(TronClassError) as ctx:
                    client.answer_radar_rollcall("r1", {})
                self.assertEqual(ctx.exception.status_code, 302)
            finally:
                client.close()

    def test_client_reads_retry_after_header_on_rate_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_store = SessionStore(Path(tmp) / "session.json")
            client = TronClassClient(HttpConfig(), session_store)
            try:
                class RateLimitedHTTP:
                    def request(self, method, url, **kwargs):
                        return httpx.Response(
                            429,
                            headers={"Retry-After": "7"},
                            request=httpx.Request(method, "https://1906.usst.edu.cn" + url),
                        )

                    def close(self):
                        pass

                client.client = RateLimitedHTTP()
                with self.assertRaises(TronClassError) as ctx:
                    client.get_rollcalls()
                self.assertEqual(ctx.exception.status_code, 429)
                self.assertEqual(ctx.exception.retry_after_seconds, 7.0)
            finally:
                client.close()


class RetryPolicyTests(unittest.TestCase):
    def test_retry_after_accepts_seconds_and_http_date(self):
        self.assertEqual(parse_retry_after("12"), 12.0)
        self.assertIsNone(parse_retry_after("-1"))
        self.assertIsNone(parse_retry_after("not-a-date"))
        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_retry_after("Wed, 16 Dec 2026 12:01:30 GMT", now=now), 90.0)

    def test_backoff_is_exponential_capped_and_jittered(self):
        kwargs = dict(base_seconds=30.0, max_seconds=900.0)
        self.assertEqual(compute_backoff_delay(1, **kwargs), 30.0)
        self.assertEqual(compute_backoff_delay(2, **kwargs), 60.0)
        self.assertEqual(compute_backoff_delay(3, **kwargs), 120.0)
        self.assertEqual(compute_backoff_delay(10, **kwargs), 900.0)
        low = compute_backoff_delay(1, **kwargs, jitter_ratio=0.2, rand=lambda: 0.0)
        high = compute_backoff_delay(1, **kwargs, jitter_ratio=0.2, rand=lambda: 1.0)
        self.assertEqual(low, 24.0)
        self.assertEqual(high, 36.0)

    def test_server_retry_after_is_a_lower_bound(self):
        kwargs = dict(base_seconds=30.0, max_seconds=900.0)
        self.assertEqual(compute_backoff_delay(1, **kwargs, retry_after_seconds=120.0), 120.0)
        self.assertEqual(compute_backoff_delay(5, **kwargs, retry_after_seconds=5.0), 480.0)
        self.assertEqual(compute_backoff_delay(1, **kwargs, retry_after_seconds=2000.0), 2000.0)

    def test_zero_base_disables_wait_for_testing(self):
        self.assertEqual(compute_backoff_delay(3, base_seconds=0.0, max_seconds=900.0), 0.0)


class DiagnosticsTests(unittest.TestCase):
    def test_plan_describes_each_sign_type_without_submitting(self):
        config = SignConfig(
            enabled=True,
            number_enabled=True,
            radar_enabled=True,
            radar_locations=[
                RadarLocationConfig(name="A", latitude=31.0, longitude=121.0),
                RadarLocationConfig(name="B", latitude=31.1, longitude=121.1),
            ],
        )
        number = describe_sign_plan(Rollcall(id="n1", is_number=True), config)
        self.assertIn("取不到直接转人工，不重试", number)
        qr = describe_sign_plan(Rollcall(id="q1", is_qrcode=True), config)
        self.assertEqual(qr, "二维码签到：不自动提交，转人工扫码")
        radar = describe_sign_plan(Rollcall(id="r1", is_radar=True), config)
        self.assertEqual(radar, "雷达签到：将依次尝试 2 个配置坐标并回查确认")
        disabled = describe_sign_plan(Rollcall(id="r2", is_radar=True), SignConfig(enabled=False))
        self.assertEqual(disabled, "自动签到已关闭：只检查与通知")
        expired = describe_sign_plan(Rollcall(id="r3", is_radar=True, is_expired=True), config)
        self.assertEqual(expired, "已过期：跳过自动签到")
        completed = describe_sign_plan(Rollcall(id="r4", is_radar=True, status="attended"), config)
        self.assertEqual(completed, "平台显示已完成：不会重复提交")
        no_location = describe_sign_plan(
            Rollcall(id="r5", is_radar=True), SignConfig(enabled=True, radar_enabled=True)
        )
        self.assertEqual(no_location, "雷达签到：未配置坐标，转人工")

    def test_dry_run_report_probes_number_code_without_submit_or_state_writes(self):
        from usst_rollcall.cli import _print_dry_run_report

        config = SignConfig(enabled=True, number_enabled=True, notify_result=True, device_id="dev")
        account = AccountConfig(id="main", name="Main")
        rollcall = Rollcall(id="n1", course_title="Math", is_number=True, status="absent")
        client = FakeSignClient(details=[{"number_code": "0042"}])
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            state.upsert_seen("main", rollcall)
            with patch("usst_rollcall.cli.console.print"):
                _print_dry_run_report(
                    account,
                    [rollcall],
                    sign_config=config,
                    client=client,
                    state_store=state,
                )
            self.assertEqual(client.detail_calls, 1)
            self.assertEqual(client.number_payloads, [])
            self.assertEqual(client.radar_payloads, [])
            self.assertIsNone(state.get_sign_status("main", "n1"))
            self.assertIsNone(state.get_sign_next_retry_at("main", "n1"))
            self.assertFalse(state.was_notified("main", "n1"))
            self.assertFalse(state.was_result_notified("main", "n1"))


class RadarCacheTests(unittest.TestCase):
    def test_radar_cache_persists_and_only_confirmed_success_is_learned(self):
        config = SignConfig(
            enabled=True,
            radar_enabled=True,
            notify_result=True,
            retry_backoff_base_seconds=0,
            device_id="dev",
            radar_locations=[
                RadarLocationConfig(name="A", latitude=31.0, longitude=121.0),
                RadarLocationConfig(name="B", latitude=31.1, longitude=121.1),
            ],
        )
        rollcall = make_rollcall(id="r1", course_title="Math")
        failure = SignResult(
            attempted=True,
            success=False,
            method="radar",
            message="radar sign not confirmed: B: timeout",
            rollcall_id="r1",
            retryable=True,
            submitted_location=config.radar_locations[1].model_dump(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            with StateStore(path) as state:
                with patch("usst_rollcall.watcher.attempt_sign", return_value=failure):
                    poll_once("main", "Main", RollcallClient([rollcall]), state, FakeNotifier(), config)
                self.assertIsNone(state.get_cached_radar_location("main", "title:math"))
            success_config = SignConfig(
                enabled=True,
                radar_enabled=True,
                notify_result=True,
                device_id="dev",
                radar_locations=config.radar_locations,
            )
            success = SignResult(
                attempted=True,
                success=True,
                method="radar",
                message="radar rollcall signed via B; sign status confirmed",
                rollcall_id="r1",
                submitted_location=config.radar_locations[1].model_dump(),
            )
            with StateStore(path) as state:
                with patch("usst_rollcall.watcher.attempt_sign", return_value=success):
                    poll_once("main", "Main", RollcallClient([rollcall]), state, FakeNotifier(), success_config)
            with StateStore(path) as reopened:
                cached = reopened.get_cached_radar_location("main", "title:math")
                self.assertIsNotNone(cached)
                self.assertEqual(cached["name"], "B")
                self.assertEqual(cached["latitude"], 31.1)
                self.assertEqual(cached["longitude"], 121.1)
                self.assertEqual(cached["course_title"], "Math")
                self.assertEqual(cached["success_count"], 1)

    def test_cached_location_goes_first_then_original_candidates(self):
        config = make_radar_config()
        math = make_rollcall(id="r1", course_title="Math")
        physics = make_rollcall(id="p1", course_title="Physics")
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            self.assertIs(apply_cached_radar_location(state, "main", math, config), config)
            state.remember_radar_location(
                "main",
                "title:math",
                "Math",
                {
                    "name": "示例教学楼",
                    "latitude": 31.29682385,
                    "longitude": 121.5514541,
                    "accuracy": 4.9,
                    "altitude": 0.0,
                },
            )
            prepared = apply_cached_radar_location(state, "main", math, config)
            self.assertEqual([loc.name for loc in prepared.radar_locations], ["示例教学楼", "A", "B"])
            self.assertEqual(prepared.radar_locations[0].accuracy, 4.9)
            self.assertIs(apply_cached_radar_location(state, "main", physics, config), config)

    def test_cached_coordinate_already_configured_uses_latest_config_fields(self):
        config = make_radar_config()
        math = make_rollcall(id="r1", course_title="Math")
        stale_b = RadarLocationConfig(
            name="旧名字",
            latitude=31.1,
            longitude=121.1,
            accuracy=99.0,
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            state.remember_radar_location("main", "title:math", "Math", stale_b.model_dump())
            prepared = apply_cached_radar_location(state, "main", math, config)
            self.assertEqual([loc.name for loc in prepared.radar_locations], ["B", "A"])
            self.assertEqual(len(prepared.radar_locations), 2)
            self.assertEqual(prepared.radar_locations[0].accuracy, 35.0)

    def test_ambiguous_failure_does_not_replace_cached_location(self):
        config = make_radar_config()
        math = make_rollcall(id="r1", course_title="Math")
        failed_confirmation = SignResult(
            attempted=True,
            success=False,
            method="radar",
            message="radar sign not confirmed: B: timeout",
            rollcall_id="r1",
            retryable=True,
            submitted_location=config.radar_locations[1].model_dump(),
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            state.remember_radar_location("main", "title:math", "Math", config.radar_locations[0].model_dump())
            with patch("usst_rollcall.watcher.attempt_sign", return_value=failed_confirmation):
                poll_once("main", "Main", RollcallClient([math]), state, FakeNotifier(), config)
            cached = state.get_cached_radar_location("main", "title:math")
            self.assertEqual(cached["name"], "A")


class ErrorNotificationTests(unittest.TestCase):
    def test_error_notifications_are_actionable_chinese(self):
        rate_limited = build_error_message("Main", TronClassError("HTTP 429", status_code=429))
        self.assertEqual(rate_limited.title, "请求过于频繁｜Main")
        self.assertIn("发生了什么：平台返回 429", rate_limited.body)
        self.assertIn("下一步：程序会按退避策略稍后重试", rate_limited.body)
        self.assertIn("技术信息：HTTP 429", rate_limited.body)

        expired_login = build_error_message("Main", TronClassError("HTTP 401", status_code=401))
        self.assertEqual(expired_login.title, "登录状态失效｜Main")
        self.assertIn("请运行 usst-rollcall login 重新登录", expired_login.body)

        unavailable = build_error_message("Main", TronClassError("HTTP 503", status_code=503))
        self.assertEqual(unavailable.title, "平台暂时不可用｜Main")
        self.assertIn("程序会自动退避重试", unavailable.body)

        network = build_error_message("Main", TronClassError("ConnectError: network down"))
        self.assertEqual(network.title, "网络异常｜Main")
        self.assertIn("未完成，签到结果尚未确认", network.body)
        self.assertIn("ConnectError", network.body)

        unknown = build_error_message("Main", TronClassError("RuntimeError: boom"))
        self.assertEqual(unknown.title, "监控遇到错误｜Main")
        self.assertIn("可运行 poll-once --dry-run", unknown.body)


class RollcallClient:
    def __init__(self, rollcalls):
        self.rollcalls = rollcalls

    def get_rollcalls(self):
        return RollcallResponse(rollcalls=self.rollcalls)


class FakeNotifier:
    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [["email"]])
        self.messages = []

    def send(self, message):
        self.messages.append(message)
        if self.outcomes:
            return self.outcomes.pop(0)
        return ["email"]

    def is_delivered(self, sent):
        return bool(sent)


class WatcherTests(unittest.TestCase):
    def test_sign_runs_before_detection_notification(self):
        events = []

        def fake_sign(client, rollcall, sign_config):
            events.append("sign")
            return SignResult(
                attempted=True,
                success=True,
                method="radar",
                message="ok",
                rollcall_id=rollcall.key,
            )

        class EventNotifier:
            def send(self, message):
                events.append("notify:" + message.title)
                return ["email"]

            def is_delivered(self, sent):
                return True

        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=False)
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                client = RollcallClient([make_rollcall()])
                with patch("usst_rollcall.watcher.attempt_sign", side_effect=fake_sign):
                    poll_once("main", "Main", client, state, EventNotifier(), sign_config)
                self.assertEqual(events, ["sign", "notify:发现签到任务｜Math"])
            finally:
                state.close()

    def test_failed_notification_is_retried_until_delivered(self):
        notifier = FakeNotifier([[], ["email"]])
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                client = RollcallClient([make_rollcall(is_radar=False)])
                sign_config = SignConfig(enabled=False)
                poll_once("main", "Main", client, state, notifier, sign_config)
                self.assertFalse(state.was_notified("main", "r1"))
                poll_once("main", "Main", client, state, notifier, sign_config)
                self.assertTrue(state.was_notified("main", "r1"))
                poll_once("main", "Main", client, state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 2)
            finally:
                state.close()

    def test_notification_retries_are_bounded(self):
        notifier = FakeNotifier([[] for _ in range(10)])
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                client = RollcallClient([make_rollcall(is_radar=False)])
                sign_config = SignConfig(enabled=False)
                for _ in range(7):
                    poll_once("main", "Main", client, state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 5)
                self.assertFalse(state.was_notified("main", "r1"))
            finally:
                state.close()

    def test_expired_rollcall_sends_one_expiry_alert_not_discovery(self):
        notifier = FakeNotifier()
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                client = RollcallClient([make_rollcall(is_expired=True, is_radar=False)])
                poll_once("main", "Main", client, state, notifier, SignConfig(enabled=False))
                poll_once("main", "Main", client, state, notifier, SignConfig(enabled=False))
                self.assertEqual(len(notifier.messages), 1)
                self.assertTrue(notifier.messages[0].title.startswith("签到已过期｜"))
                self.assertIn("状态：已过期", notifier.messages[0].body)
                self.assertFalse(state.was_notified("main", "r1"))
            finally:
                state.close()

    def test_alert_is_marked_only_after_delivery(self):
        notifier = FakeNotifier([[], ["email"]])
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                error = TronClassError("network down")
                self.assertFalse(notify_error_once("main", "Main", state, notifier, error, 3600))
                self.assertTrue(state.should_send_alert("main", "poll_error:unknown", 3600))
                self.assertTrue(notify_error_once("main", "Main", state, notifier, error, 3600))
                self.assertFalse(state.should_send_alert("main", "poll_error:unknown", 3600))
            finally:
                state.close()

    def test_watch_survives_session_recovery_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                notifier = FakeNotifier()
                ticks = []

                def recover():
                    raise httpx.ConnectError("login network down")

                with (
                    patch("usst_rollcall.watcher.is_within_active_window", return_value=True),
                    patch(
                        "usst_rollcall.watcher.poll_once",
                        side_effect=TronClassError("unauthorized", status_code=401),
                    ),
                ):
                    watch(
                        "main",
                        "Main",
                        object(),
                        state,
                        notifier,
                        interval_seconds=0,
                        alert_cooldown_seconds=0,
                        active_start="00:00",
                        active_end="23:59",
                        timezone_name="Asia/Shanghai",
                        recover_session=recover,
                        stop_after=1,
                        on_tick=lambda tick, new_count, active: ticks.append((tick, new_count, active)),
                    )
                self.assertEqual(ticks, [(1, 0, True)])
                self.assertEqual(len(notifier.messages), 1)
                self.assertIn("ConnectError", notifier.messages[0].body)
            finally:
                state.close()

    def test_watch_survives_unexpected_poll_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                notifier = FakeNotifier()
                with (
                    patch("usst_rollcall.watcher.is_within_active_window", return_value=True),
                    patch("usst_rollcall.watcher.poll_once", side_effect=RuntimeError("boom")),
                ):
                    watch(
                        "main",
                        "Main",
                        object(),
                        state,
                        notifier,
                        interval_seconds=0,
                        alert_cooldown_seconds=0,
                        active_start="00:00",
                        active_end="23:59",
                        timezone_name="Asia/Shanghai",
                        stop_after=1,
                    )
                self.assertEqual(len(notifier.messages), 1)
                self.assertIn("boom", notifier.messages[0].body)
            finally:
                state.close()

    def test_watch_backs_off_on_transient_poll_errors_then_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                notifier = FakeNotifier()
                responses = [
                    TronClassError("busy", status_code=503),
                    TronClassError("busy again", status_code=503),
                    [],
                ]

                def fake_poll(*_args, **_kwargs):
                    item = responses.pop(0)
                    if isinstance(item, BaseException):
                        raise item
                    return item

                sleeps = []
                with (
                    patch("usst_rollcall.watcher.is_within_active_window", return_value=True),
                    patch("usst_rollcall.watcher.poll_once", side_effect=fake_poll),
                    patch("usst_rollcall.watcher.time.sleep", side_effect=sleeps.append),
                ):
                    watch(
                        "main",
                        "Main",
                        object(),
                        state,
                        notifier,
                        interval_seconds=7,
                        alert_cooldown_seconds=0,
                        active_start="00:00",
                        active_end="23:59",
                        timezone_name="Asia/Shanghai",
                        stop_after=3,
                        poll_backoff_base_seconds=10,
                        poll_backoff_max_seconds=100,
                        poll_backoff_jitter=0.0,
                    )
                self.assertEqual(sleeps, [10.0, 20.0])
                self.assertEqual(len(notifier.messages), 2)
            finally:
                state.close()

    def test_watch_non_transient_error_keeps_normal_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.sqlite3")
            try:
                sleeps = []
                with (
                    patch("usst_rollcall.watcher.is_within_active_window", return_value=True),
                    patch("usst_rollcall.watcher.poll_once", side_effect=RuntimeError("boom")),
                    patch("usst_rollcall.watcher.time.sleep", side_effect=sleeps.append),
                ):
                    watch(
                        "main",
                        "Main",
                        object(),
                        state,
                        FakeNotifier(),
                        interval_seconds=7,
                        alert_cooldown_seconds=0,
                        active_start="00:00",
                        active_end="23:59",
                        timezone_name="Asia/Shanghai",
                        stop_after=2,
                        poll_backoff_base_seconds=10,
                        poll_backoff_max_seconds=100,
                        poll_backoff_jitter=0.0,
                    )
                self.assertEqual(sleeps, [7.0])
            finally:
                state.close()


class NotifyTests(unittest.TestCase):
    def test_bark_key_is_redacted_from_error_output(self):
        config = NotifyConfig(
            console=ConsoleConfig(enabled=False),
            bark=BarkConfig(enabled=True, key="SECRETKEY"),
        )
        notifier = Notifier(config)
        stderr = io.StringIO()
        with (
            patch.object(
                Notifier,
                "_send_bark",
                side_effect=RuntimeError("failed https://api.day.app/SECRETKEY/title"),
            ),
            redirect_stderr(stderr),
        ):
            sent = notifier.send(NotificationMessage(title="t", body="b"))
        self.assertEqual(sent, [])
        self.assertNotIn("SECRETKEY", stderr.getvalue())
        self.assertIn("***", stderr.getvalue())

    def test_delivery_requires_remote_channel_when_configured(self):
        notifier = Notifier(
            NotifyConfig(
                console=ConsoleConfig(enabled=True),
                email=EmailConfig(enabled=True),
            )
        )
        self.assertFalse(notifier.is_delivered(["console"]))
        self.assertTrue(notifier.is_delivered(["email"]))
        console_only = Notifier(NotifyConfig(console=ConsoleConfig(enabled=True)))
        self.assertTrue(console_only.is_delivered(["console"]))

    def test_email_password_env(self):
        with patch.dict(os.environ, {"USST_TEST_SMTP_CODE": "abc"}):
            config = EmailConfig(password="", password_env="USST_TEST_SMTP_CODE")
            self.assertEqual(config.resolved_password(), "abc")


class NotificationDeliveryTests(unittest.TestCase):
    COURSE = "高等数学（示例课程）"
    ACCOUNT = "2026000001"

    @staticmethod
    def _radar_success():
        return SignResult(
            attempted=True,
            success=True,
            method="radar",
            message="radar rollcall signed via 示例教学楼; sign status confirmed",
            rollcall_id="r1",
        )

    def test_success_sends_one_readable_combined_notification(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()):
                new_rollcalls = poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
            self.assertEqual(len(new_rollcalls), 1)
            self.assertEqual(len(notifier.messages), 1)
            message = notifier.messages[0]
            self.assertEqual(message.title, f"自动签到成功｜{self.COURSE}")
            self.assertIn("检测到签到，已自动完成，无需手动操作。", message.body)
            self.assertIn(f"账号：{self.ACCOUNT}", message.body)
            self.assertIn("签到方式：雷达签到", message.body)
            self.assertIn("签到地点：示例教学楼", message.body)
            self.assertIn("结果：已签到（平台已确认）", message.body)
            self.assertNotIn("radar rollcall", message.body)
            self.assertNotIn("success", message.body)
            self.assertTrue(state.was_notified("main", "r1"))
            self.assertTrue(state.was_result_notified("main", "r1"))

    def test_compose_email_keeps_utf8_plain_text_layout(self):
        notifier_config = EmailConfig(
            enabled=True,
            smtp_host="smtp.example.com",
            from_addr="sender@example.com",
            to_addrs=["reader@example.com"],
        )
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        message = build_sign_message(self.ACCOUNT, rollcall, self._radar_success())
        email = compose_email(notifier_config, message)
        self.assertEqual(email.get_content_type(), "text/plain")
        self.assertEqual(email.get_content_charset(), "utf-8")
        body = email.get_content()
        self.assertIn(f"账号：{self.ACCOUNT}\n", body)
        self.assertIn("课程：高等数学（示例课程）", body)
        self.assertIn("签到方式：雷达签到\n", body)
        self.assertIn("签到地点：示例教学楼\n", body)
        self.assertIn("结果：已签到（平台已确认）\n", body)
        self.assertNotIn("radar rollcall", body)

    def test_number_success_records_plaintext_code_and_source(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(enabled=True, number_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="n1", course_title=self.COURSE, is_radar=False, is_number=True)
        result = SignResult(
            attempted=True,
            success=True,
            method="number",
            message="number rollcall signed with code 0042 from number_code; sign status confirmed",
            rollcall_id="n1",
            number_code="0042",
            number_code_source="number_code",
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=result):
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
            row = state.conn.execute(
                """
                SELECT sign_status, sign_message, sign_number_code, sign_number_code_source
                FROM rollcall_events WHERE account_id = ? AND rollcall_key = ?
                """,
                ("main", "n1"),
            ).fetchone()
            self.assertEqual(row["sign_status"], "success")
            self.assertEqual(row["sign_message"], result.message)
            self.assertEqual(row["sign_number_code"], "0042")
            self.assertEqual(row["sign_number_code_source"], "number_code")
            self.assertEqual(len(notifier.messages), 1)
            body = notifier.messages[0].body
            self.assertIn("签到方式：数字签到", body)
            self.assertIn("签到码：0042（字段：number_code）", body)
            self.assertIn("结果：已签到（平台已确认）", body)

    def test_persisted_number_code_is_restored_for_retried_notification(self):
        rollcall = make_rollcall(id="n1", course_title=self.COURSE, is_radar=False, is_number=True)
        result = SignResult(
            attempted=True,
            success=True,
            method="number",
            message="number rollcall signed with code 0042 from number_code; sign status confirmed",
            rollcall_id="n1",
            number_code="0042",
            number_code_source="number_code",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            with StateStore(path) as state:
                state.upsert_seen("main", rollcall)
                state.mark_sign_result("main", "n1", result)
            with StateStore(path) as reopened:
                final_result = reopened.get_final_sign_result("main", "n1", max_attempts=10)
                self.assertIsNotNone(final_result)
                self.assertEqual(final_result.number_code, "0042")
                self.assertEqual(final_result.number_code_source, "number_code")
                pending = reopened.list_pending_final_results(max_attempts=10)
                self.assertEqual(len(pending), 1)
                restored = pending[0][1]
                self.assertEqual(restored.number_code, "0042")
                message = build_sign_message(self.ACCOUNT, rollcall, restored)
                self.assertIn("签到码：0042（字段：number_code）", message.body)
                self.assertIn("结果：已签到（平台已确认）", message.body)

    def test_success_notification_retry_rebuilds_full_result_after_restart(self):
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.sqlite3"
            first_notifier = FakeNotifier([[]])
            with StateStore(state_path) as state:
                with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()) as sign_mock:
                    poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, first_notifier, sign_config)
                    self.assertEqual(sign_mock.call_count, 1)
                self.assertEqual(len(first_notifier.messages), 1)
                self.assertFalse(state.was_notified("main", "r1"))
                self.assertFalse(state.was_result_notified("main", "r1"))
            second_notifier = FakeNotifier([["email"]])
            with StateStore(state_path) as reopened:
                with patch("usst_rollcall.watcher.attempt_sign") as sign_again:
                    poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), reopened, second_notifier, sign_config)
                    sign_again.assert_not_called()
                self.assertEqual(len(second_notifier.messages), 1)
                message = second_notifier.messages[0]
                self.assertTrue(message.title.startswith("自动签到成功｜"))
                self.assertIn("签到地点：示例教学楼", message.body)
                self.assertIn("结果：已签到（平台已确认）", message.body)
                self.assertTrue(reopened.was_notified("main", "r1"))
                self.assertTrue(reopened.was_result_notified("main", "r1"))

    def test_last_notification_is_delivered_after_task_disappears(self):
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()):
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, FakeNotifier([[]]), sign_config)
            retry_notifier = FakeNotifier([["email"]])
            poll_once("main", self.ACCOUNT, RollcallClient([]), state, retry_notifier, sign_config)
            self.assertEqual(len(retry_notifier.messages), 1)
            self.assertTrue(retry_notifier.messages[0].title.startswith("自动签到成功｜"))
            self.assertIn("签到地点：示例教学楼", retry_notifier.messages[0].body)
            self.assertTrue(state.was_notified("main", "r1"))
            self.assertTrue(state.was_result_notified("main", "r1"))

    def test_pending_result_is_retried_after_platform_marks_rollcall_completed(self):
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()):
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, FakeNotifier([[]]), sign_config)
            completed = make_rollcall(id="r1", status="attended", course_title=self.COURSE)
            retry_notifier = FakeNotifier([["email"]])
            poll_once("main", self.ACCOUNT, RollcallClient([completed]), state, retry_notifier, sign_config)
            self.assertEqual(len(retry_notifier.messages), 1)
            self.assertTrue(retry_notifier.messages[0].title.startswith("自动签到成功｜"))
            self.assertIn("签到地点：示例教学楼", retry_notifier.messages[0].body)
            self.assertTrue(state.was_result_notified("main", "r1"))

    def test_retry_pending_sends_nothing_until_final_success(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(
            enabled=True,
            radar_enabled=True,
            notify_result=True,
            retry_max_attempts=3,
            retry_backoff_base_seconds=0,
            device_id="dev",
        )
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        pending = SignResult(
            attempted=True,
            success=False,
            method="radar",
            message="radar sign not confirmed: 示例教学楼: submission status could not be verified: timeout",
            rollcall_id="r1",
            retryable=True,
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", side_effect=[pending, self._radar_success()]) as sign_mock:
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(notifier.messages, [])
                self.assertTrue(state.is_sign_retry_pending("main", "r1", max_attempts=3))
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 1)
                self.assertTrue(notifier.messages[0].title.startswith("自动签到成功｜"))
                self.assertEqual(sign_mock.call_count, 2)
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 1)

    def test_transient_failure_backoff_is_persisted_across_restart(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(
            enabled=True,
            radar_enabled=True,
            notify_result=True,
            retry_max_attempts=3,
            retry_backoff_base_seconds=30,
            retry_backoff_max_seconds=900,
            retry_backoff_jitter=0.0,
            device_id="dev",
        )
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        pending = SignResult(
            attempted=True,
            success=False,
            method="radar",
            message="radar sign not confirmed: 示例教学楼: HTTP 429",
            rollcall_id="r1",
            retryable=True,
            error_kind="rate_limited",
            retry_after_seconds=60.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.sqlite3"
            with StateStore(state_path) as state:
                with patch("usst_rollcall.watcher.attempt_sign", return_value=pending) as sign_mock:
                    poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                    self.assertEqual(sign_mock.call_count, 1)
                self.assertEqual(notifier.messages, [])
                self.assertTrue(state.is_sign_retry_pending("main", "r1", max_attempts=3))
                self.assertFalse(state.should_attempt_sign("main", "r1", max_attempts=3))
                next_retry_at = state.get_sign_next_retry_at("main", "r1")
                self.assertIsNotNone(next_retry_at)
                delta = (datetime.fromisoformat(next_retry_at) - datetime.now(timezone.utc)).total_seconds()
                self.assertGreater(delta, 55.0)
                self.assertLessEqual(delta, 60.1)
            with StateStore(state_path) as reopened:
                with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()) as sign_again:
                    poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), reopened, notifier, sign_config)
                    self.assertEqual(sign_again.call_count, 0)
                    reopened.schedule_sign_retry(
                        "main", "r1", (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
                    )
                    poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), reopened, notifier, sign_config)
                    self.assertEqual(sign_again.call_count, 1)
                self.assertEqual(len(notifier.messages), 1)
                self.assertTrue(notifier.messages[0].title.startswith("自动签到成功｜"))
                self.assertIsNone(reopened.get_sign_next_retry_at("main", "r1"))

    def test_number_missing_code_prompts_manual_once_without_retry(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(
            enabled=True,
            number_enabled=True,
            notify_result=True,
            retry_max_attempts=5,
            retry_backoff_base_seconds=30,
            device_id="dev",
        )
        rollcall = make_rollcall(
            id="n1",
            course_title=self.COURSE,
            is_radar=False,
            is_number=True,
        )
        client = FakeSignClient(details=[{"status": "absent"}])
        client.get_rollcalls = lambda: RollcallResponse(rollcalls=[rollcall])
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            poll_once("main", self.ACCOUNT, client, state, notifier, sign_config)
            poll_once("main", self.ACCOUNT, client, state, notifier, sign_config)
            self.assertEqual(len(notifier.messages), 1)
            message = notifier.messages[0]
            self.assertTrue(message.title.startswith("未自动签到，请手动处理｜"))
            self.assertIn("原因：未能从平台获取数字签到码", message.body)
            self.assertEqual(client.detail_calls, 1)
            self.assertEqual(state.get_sign_status("main", "n1"), "skipped")
            self.assertFalse(state.is_sign_retry_pending("main", "n1", max_attempts=5))
            self.assertIsNone(state.get_sign_next_retry_at("main", "n1"))

    def test_explicit_rejection_is_terminal_and_notifies_once(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(
            enabled=True,
            radar_enabled=True,
            notify_result=True,
            retry_max_attempts=2,
            device_id="dev",
        )
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        failure = SignResult(
            attempted=True,
            success=False,
            method="radar",
            message="radar sign not confirmed: 示例教学楼: platform rejected submission: {'error': 'too far'}",
            rollcall_id="r1",
            retryable=False,
            error_kind="rejected",
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=failure) as sign_mock:
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 1)
                message = notifier.messages[0]
                self.assertEqual(message.title, f"自动签到未成功｜{self.COURSE}")
                self.assertIn("结果：平台拒绝了本次提交，未再重试", message.body)
                self.assertIn("原因：平台拒绝了本次提交", message.body)
                self.assertIn("下一步：请立即打开课程手动签到，并在平台核实签到记录。", message.body)
                self.assertNotIn("platform rejected", message.body)
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 1)
                self.assertEqual(sign_mock.call_count, 1)
                self.assertTrue(state.was_result_notified("main", "r1"))

    def test_retry_exhaustion_sends_one_actionable_readable_notification(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(
            enabled=True,
            radar_enabled=True,
            notify_result=True,
            retry_max_attempts=2,
            retry_backoff_base_seconds=0,
            device_id="dev",
        )
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        failure = SignResult(
            attempted=True,
            success=False,
            method="radar",
            message="radar sign not confirmed: 示例教学楼: timeout",
            rollcall_id="r1",
            retryable=True,
            error_kind="timeout",
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=failure) as sign_mock:
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(notifier.messages, [])
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 1)
                message = notifier.messages[0]
                self.assertEqual(message.title, f"自动签到未成功｜{self.COURSE}")
                self.assertIn("结果：自动重试已停止，仍未成功", message.body)
                self.assertIn("原因：网络异常，未能确认签到结果", message.body)
                self.assertIn("下一步：请立即打开课程手动签到，并在平台核实签到记录。", message.body)
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 1)
                self.assertEqual(sign_mock.call_count, 2)
                self.assertTrue(state.was_result_notified("main", "r1"))

    def test_actionable_skip_prompts_manual_sign(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True)
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        skipped = SignResult(
            attempted=False,
            success=False,
            method="radar",
            message="radar sign is disabled",
            rollcall_id="r1",
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=skipped):
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
            self.assertEqual(len(notifier.messages), 1)
            message = notifier.messages[0]
            self.assertEqual(message.title, f"未自动签到，请手动处理｜{self.COURSE}")
            self.assertIn("结果：未自动提交", message.body)
            self.assertIn("原因：配置未启用雷达签到自动提交", message.body)
            self.assertIn("下一步：请立即打开课程手动完成签到。", message.body)

    def test_qr_rollcall_sends_one_manual_scan_email_without_retry(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(enabled=True, radar_enabled=True, number_enabled=True, notify_result=True)
        qr_rollcall = make_rollcall(
            id="qr1",
            course_title=self.COURSE,
            is_radar=False,
            is_number=False,
            is_qrcode=True,
        )
        self.assertEqual(qr_rollcall.type_label, "qrcode")
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            client = RollcallClient([qr_rollcall])
            poll_once("main", self.ACCOUNT, client, state, notifier, sign_config)
            poll_once("main", self.ACCOUNT, client, state, notifier, sign_config)
            self.assertEqual(len(notifier.messages), 1)
            message = notifier.messages[0]
            self.assertEqual(message.title, f"二维码签到，请手动扫码｜{self.COURSE}")
            self.assertIn("签到方式：二维码签到", message.body)
            self.assertIn("下一步：请使用手机扫码或按平台要求完成签到。", message.body)
            self.assertNotIn("success", message.body)
            self.assertEqual(state.get_sign_status("main", "qr1"), "skipped")
            self.assertFalse(state.is_sign_retry_pending("main", "qr1", max_attempts=10))
            self.assertTrue(state.was_result_notified("main", "qr1"))

    def test_qr_type_can_also_be_recognized_from_payload_type(self):
        qr_rollcall = Rollcall(id="qr2", course_title="Math", type="qrcode")
        self.assertTrue(qr_rollcall.is_qr)
        self.assertEqual(qr_rollcall.type_label, "qrcode")

    def test_qr_type_is_recognized_from_source_or_type_tokens(self):
        for payload in (
            {"source": "qr", "type": "another"},
            {"type": "qr_rollcall"},
            {"type": "QRCode"},
            {"type": "qr-code"},
        ):
            with self.subTest(payload=payload):
                rollcall = Rollcall(id="qr3", **payload)
                self.assertTrue(rollcall.is_qr)
                self.assertEqual(rollcall.type_label, "qrcode")
        radar = Rollcall(
            id="r3",
            source="radar",
            type="another",
            is_radar=True,
            is_number=False,
            is_qrcode=None,
            is_qr_code=None,
        )
        self.assertFalse(radar.is_qr)
        self.assertEqual(radar.type_label, "radar")

    def test_qr_rollcall_with_null_flags_sends_manual_scan_email_without_retry(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(enabled=True, radar_enabled=True, number_enabled=True, notify_result=True)
        qr_rollcall = Rollcall(
            rollcall_id=765620,
            course_title="医用生物化学(2026-2027-1)-19003684-01",
            is_expired=False,
            is_number=False,
            is_radar=False,
            is_qrcode=None,
            is_qr_code=None,
            rollcall_status="in_progress",
            status="absent",
            source="qr",
            type="qr_rollcall",
        )
        self.assertTrue(qr_rollcall.is_qr)
        self.assertEqual(qr_rollcall.type_label, "qrcode")
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            client = RollcallClient([qr_rollcall])
            poll_once("main", self.ACCOUNT, client, state, notifier, sign_config)
            poll_once("main", self.ACCOUNT, client, state, notifier, sign_config)
            self.assertEqual(len(notifier.messages), 1)
            message = notifier.messages[0]
            self.assertEqual(message.title, f"二维码签到，请手动扫码｜{qr_rollcall.course_title}")
            self.assertIn("签到方式：二维码签到", message.body)
            self.assertIn("下一步：请使用手机扫码或按平台要求完成签到。", message.body)
            self.assertNotIn("未知类型", message.body)
            self.assertEqual(state.get_sign_status("main", "765620"), "skipped")
            self.assertFalse(state.is_sign_retry_pending("main", "765620", max_attempts=10))
            self.assertTrue(state.was_result_notified("main", "765620"))
            row = state.conn.execute(
                "SELECT type_label FROM rollcall_events WHERE account_id = ? AND rollcall_key = ?",
                ("main", "765620"),
            ).fetchone()
            self.assertEqual(row["type_label"], "qrcode")

    def test_retry_pending_then_expired_sends_only_one_expiry_alert(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(
            enabled=True,
            radar_enabled=True,
            notify_result=True,
            retry_max_attempts=3,
            device_id="dev",
        )
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        pending = SignResult(
            attempted=True,
            success=False,
            method="radar",
            message="radar sign not confirmed: timeout",
            rollcall_id="r1",
            retryable=True,
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=pending) as sign_mock:
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(notifier.messages, [])
                expired = make_rollcall(id="r1", course_title=self.COURSE, is_expired=True)
                poll_once("main", self.ACCOUNT, RollcallClient([expired]), state, notifier, sign_config)
                poll_once("main", self.ACCOUNT, RollcallClient([expired]), state, notifier, sign_config)
                self.assertEqual(sign_mock.call_count, 1)
            self.assertEqual(len(notifier.messages), 1)
            message = notifier.messages[0]
            self.assertEqual(message.title, f"签到已过期｜{self.COURSE}")
            self.assertIn("自动签到未能成功，这条签到任务已经过期。", message.body)
            self.assertIn("状态：已过期", message.body)
            self.assertIn("请联系老师处理", message.body)
            self.assertTrue(state.was_expiry_notified("main", "r1"))

    def test_successful_sign_does_not_send_expiry_alert_later(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()):
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                expired = make_rollcall(id="r1", course_title=self.COURSE, is_expired=True, status="on_call_fine")
                poll_once("main", self.ACCOUNT, RollcallClient([expired]), state, notifier, sign_config)
            self.assertEqual(len(notifier.messages), 1)
            self.assertTrue(notifier.messages[0].title.startswith("自动签到成功｜"))
            self.assertTrue(state.was_expiry_notified("main", "r1"))

    def test_expiry_alert_retries_and_survives_task_disappearing(self):
        notifier = FakeNotifier([[]])
        sign_config = SignConfig(enabled=False)
        expired = make_rollcall(id="r1", is_radar=False, course_title=self.COURSE, is_expired=True)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            poll_once("main", self.ACCOUNT, RollcallClient([expired]), state, notifier, sign_config)
            self.assertEqual(len(notifier.messages), 1)
            self.assertFalse(state.was_expiry_notified("main", "r1"))
            retry_notifier = FakeNotifier([["email"]])
            poll_once("main", self.ACCOUNT, RollcallClient([]), state, retry_notifier, sign_config)
            self.assertEqual(len(retry_notifier.messages), 1)
            self.assertTrue(retry_notifier.messages[0].title.startswith("签到已过期｜"))
            self.assertIn(f"账号：{self.ACCOUNT}", retry_notifier.messages[0].body)
            self.assertTrue(state.was_expiry_notified("main", "r1"))

    def test_already_signed_rollcall_does_not_send_result_or_discovery(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True)
        rollcall = make_rollcall(id="r1", status="attended", course_title=self.COURSE)
        skipped = SignResult(
            attempted=False,
            success=False,
            method="radar",
            message="rollcall is already completed: attended",
            rollcall_id="r1",
        )
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=skipped):
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
            self.assertEqual(notifier.messages, [])
            self.assertTrue(state.was_result_notified("main", "r1"))

    def test_notify_result_false_keeps_only_one_discovery_notification(self):
        notifier = FakeNotifier()
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=False, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()) as sign_mock:
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(sign_mock.call_count, 1)
            self.assertEqual(len(notifier.messages), 1)
            message = notifier.messages[0]
            self.assertEqual(message.title, f"发现签到任务｜{self.COURSE}")
            self.assertIn("签到方式：雷达签到", message.body)
            self.assertNotIn("自动签到成功", message.body)
            self.assertTrue(state.was_notified("main", "r1"))
            self.assertTrue(state.was_result_notified("main", "r1"))

    def test_poll_once_without_notify_does_not_queue_old_result_for_watch(self):
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()):
                poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, None, sign_config)
            self.assertTrue(state.was_result_notified("main", "r1"))
            self.assertFalse(state.was_notified("main", "r1"))
            self.assertEqual(state.list_pending_final_results(max_attempts=10), [])

    def test_result_notification_retries_stop_after_five_failed_deliveries(self):
        notifier = FakeNotifier([[] for _ in range(10)])
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.watcher.attempt_sign", return_value=self._radar_success()):
                for _ in range(7):
                    poll_once("main", self.ACCOUNT, RollcallClient([rollcall]), state, notifier, sign_config)
                self.assertEqual(len(notifier.messages), 5)
                self.assertFalse(state.was_result_notified("main", "r1"))
                self.assertFalse(
                    state.should_attempt_result_notification(
                        "main",
                        "r1",
                        max_attempts=NOTIFICATION_RETRY_MAX_ATTEMPTS,
                    )
                )

    def test_poll_once_command_path_also_sends_one_combined_notification(self):
        from usst_rollcall.cli import _process_rollcalls

        notifier = FakeNotifier()
        notifier.config = NotifyConfig(console=ConsoleConfig(enabled=False))
        sign_config = SignConfig(enabled=True, radar_enabled=True, notify_result=True, device_id="dev")
        rollcall = make_rollcall(id="r1", course_title=self.COURSE)
        account = AccountConfig(id="main", name=self.ACCOUNT)
        with tempfile.TemporaryDirectory() as tmp, StateStore(Path(tmp) / "state.sqlite3") as state:
            with patch("usst_rollcall.cli.attempt_sign", return_value=self._radar_success()):
                _process_rollcalls(
                    account,
                    [rollcall],
                    state_store=state,
                    notifier=notifier,
                    notify=True,
                    sign_config=sign_config,
                    client=object(),
                )
            self.assertEqual(len(notifier.messages), 1)
            self.assertTrue(notifier.messages[0].title.startswith("自动签到成功｜"))
            self.assertIn(f"账号：{self.ACCOUNT}", notifier.messages[0].body)
            self.assertIn("签到地点：示例教学楼", notifier.messages[0].body)
            self.assertTrue(state.was_notified("main", "r1"))
            self.assertTrue(state.was_result_notified("main", "r1"))

    def test_existing_notified_rows_are_backfilled_during_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            conn = sqlite3.connect(path)
            conn.execute(
                """
                CREATE TABLE rollcall_events (
                    account_id TEXT NOT NULL DEFAULT 'main',
                    rollcall_key TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    course_title TEXT,
                    type_label TEXT,
                    status TEXT,
                    notification_sent_at TEXT,
                    notification_attempt_count INTEGER NOT NULL DEFAULT 0,
                    sign_attempted_at TEXT,
                    sign_status TEXT,
                    sign_message TEXT,
                    sign_attempt_count INTEGER NOT NULL DEFAULT 0,
                    sign_retryable INTEGER NOT NULL DEFAULT 0,
                    raw_json TEXT NOT NULL,
                    PRIMARY KEY (account_id, rollcall_key)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO rollcall_events (
                    account_id, rollcall_key, first_seen_at, last_seen_at, course_title,
                    type_label, status, notification_sent_at, sign_attempted_at,
                    sign_status, sign_message, sign_attempt_count, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "main",
                    "765266",
                    "2026-12-16T08:53:44+00:00",
                    "2026-12-16T08:53:44+00:00",
                    self.COURSE,
                    "radar",
                    "absent",
                    "2026-12-16T08:53:47+00:00",
                    "2026-12-16T08:53:45+00:00",
                    "success",
                    "radar rollcall signed via 示例教学楼; sign status confirmed",
                    1,
                    "{}",
                ),
            )
            conn.commit()
            conn.close()
            with StateStore(path) as migrated:
                self.assertTrue(migrated.was_result_notified("main", "765266"))
                self.assertFalse(
                    migrated.should_attempt_result_notification(
                        "main",
                        "765266",
                        max_attempts=NOTIFICATION_RETRY_MAX_ATTEMPTS,
                    )
                )
                self.assertEqual(migrated.list_pending_final_results(max_attempts=10), [])
                columns = {
                    row["name"] for row in migrated.conn.execute("PRAGMA table_info(rollcall_events)").fetchall()
                }
                self.assertIn("sign_number_code", columns)
                self.assertIn("sign_number_code_source", columns)


class LoggingAndLockTests(unittest.TestCase):
    def test_writer_timestamps_lines_and_rotates_while_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watch.log"
            writer = TimestampedRotatingWriter(path, max_bytes=80)
            try:
                for index in range(8):
                    writer.write(f"line {index}\n")
                writer.flush()
            finally:
                writer.close()
            old_path = path.with_name("watch.log.old")
            self.assertTrue(path.exists())
            self.assertTrue(old_path.exists())
            combined = old_path.read_text(encoding="utf-8") + path.read_text(encoding="utf-8")
            lines = [line for line in combined.splitlines() if line.strip()]
            self.assertGreater(lines.__len__(), 0)
            for line in lines:
                self.assertRegex(line, r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] ")

    def test_single_instance_lock_blocks_second_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watch.lock"
            first = SingleInstanceLock(path)
            second = SingleInstanceLock(path)
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            first.release()
            self.assertTrue(second.acquire())
            second.release()


class QueueHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, "params": kwargs.get("params")})
        status, payload = self.responses.pop(0)
        return httpx.Response(
            status,
            json=payload,
            request=httpx.Request(method, "https://1906.usst.edu.cn" + url),
        )

    def close(self):
        pass


class ActiveDiscoveryTests(unittest.TestCase):
    def make_client(self, responses):
        client = TronClassClient(HttpConfig(), SessionStore(Path("__unused_test_session__.json")))
        client.client.close()
        fake_http = QueueHTTP(responses)
        client.client = fake_http
        return client, fake_http

    def test_timetable_rollcalls_uses_all_course_ids_and_caches_courses(self):
        courses = {"courses": [{"id": 101}, {"id": "202"}, {"id": 101}, {"name": "无 id"}]}
        client, fake = self.make_client(
            [(200, courses), (200, {"rollcalls": []}), (200, {"rollcalls": []})]
        )
        try:
            first = client.get_timetable_rollcalls(rollcall_date="2026-12-17")
            second = client.get_timetable_rollcalls(rollcall_date="2026-12-17")
        finally:
            client.close()
        self.assertEqual(first.rollcalls, [])
        self.assertEqual(second.rollcalls, [])
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(fake.calls[0]["url"], "/api/my-courses")
        self.assertEqual(fake.calls[0]["params"], {"per_page": 1000})
        self.assertEqual(
            fake.calls[1]["params"],
            [("course_ids[]", "101"), ("course_ids[]", "202"), ("rollcall_date", "2026-12-17")],
        )
        self.assertEqual(fake.calls[2]["url"], "/api/timetable_rollcalls")

    def test_active_rollcalls_merges_and_dedupes_two_sources(self):
        radar = {
            "rollcalls": [
                {"rollcall_id": "r1", "course_title": "Math", "is_radar": True, "course_id": "c1"},
                {"rollcall_id": "shared", "course_id": "c1", "is_qrcode": False},
            ]
        }
        timetable = {
            "rollcalls": [
                {"rollcall_id": "shared", "source": "number", "type": "another", "course_title": "Physics"},
                {"rollcall_id": "t1", "source": "radar", "type": "another", "course_title": "English"},
            ]
        }
        client, fake = self.make_client(
            [(200, radar), (200, {"courses": [{"id": "c1"}]}), (200, timetable)]
        )
        try:
            response = client.get_active_rollcalls(rollcall_date="2026-12-17")
        finally:
            client.close()
        self.assertEqual([item.key for item in response.rollcalls], ["r1", "shared", "t1"])
        self.assertEqual([call["url"] for call in fake.calls], ["/api/radar/rollcalls", "/api/my-courses", "/api/timetable_rollcalls"])
        self.assertEqual(response.source_errors, {})
        by_id = {item.key: item for item in response.rollcalls}
        self.assertEqual(by_id["r1"].discovery_sources, ["radar"])
        self.assertEqual(by_id["shared"].discovery_sources, ["radar", "timetable"])
        self.assertTrue(by_id["shared"].is_number)
        self.assertEqual(by_id["shared"].course_title, "Physics")
        self.assertTrue(by_id["t1"].is_radar)
        self.assertEqual(by_id["t1"].type_label, "radar")
        self.assertEqual(by_id["t1"].discovery_sources, ["timetable"])

    def test_active_rollcalls_degrades_when_course_list_fails(self):
        radar = {"rollcalls": [{"rollcall_id": "r1", "is_radar": True}]}
        client, fake = self.make_client(
            [(200, radar), (403, {"message": "forbidden"})]
        )
        try:
            response = client.get_active_rollcalls(rollcall_date="2026-12-17")
        finally:
            client.close()
        self.assertEqual([item.key for item in response.rollcalls], ["r1"])
        self.assertIn("HTTP 403", response.source_errors["timetable"])
        self.assertEqual(len(fake.calls), 2)

    def test_active_rollcalls_degrades_when_timetable_fails(self):
        radar = {"rollcalls": [{"rollcall_id": "r1", "is_radar": True}]}
        client, fake = self.make_client(
            [(200, radar), (200, {"courses": [{"id": 1}]}), (503, {"message": "busy"})]
        )
        try:
            response = client.get_active_rollcalls(rollcall_date="2026-12-17")
        finally:
            client.close()
        self.assertEqual([item.key for item in response.rollcalls], ["r1"])
        self.assertIn("HTTP 503", response.source_errors["timetable"])
        self.assertEqual(len(fake.calls), 3)

    def test_active_rollcalls_relogin_signal_from_secondary_source_is_not_swallowed(self):
        radar = {"rollcalls": []}
        client, _fake = self.make_client([(200, radar), (401, {"message": "unauthorized"})])
        try:
            with self.assertRaises(TronClassError) as ctx:
                client.get_active_rollcalls(rollcall_date="2026-12-17")
        finally:
            client.close()
        self.assertEqual(ctx.exception.status_code, 401)

    def test_fetch_active_rollcalls_prefers_two_source_method(self):
        from usst_rollcall.watcher import fetch_active_rollcalls

        class Dual:
            def get_rollcalls(self):
                raise AssertionError("应优先调用两路合并方法")

            def get_active_rollcalls(self):
                return RollcallResponse(rollcalls=[make_rollcall(id="merged")])

        result = fetch_active_rollcalls(Dual())
        self.assertEqual([item.id for item in result.rollcalls], ["merged"])
        legacy = RollcallResponse(rollcalls=[make_rollcall(id="legacy")])

        class Legacy:
            def get_rollcalls(self):
                return legacy

        self.assertEqual(fetch_active_rollcalls(Legacy()).rollcalls[0].id, "legacy")


if __name__ == "__main__":
    unittest.main()
