from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from urllib.parse import urljoin

import httpx

from .config import HttpConfig
from .models import RollcallResponse, merge_rollcall_sources
from .retry_policy import parse_retry_after
from .session import SessionStore


COURSE_CACHE_TTL_SECONDS = 30 * 60


class TronClassError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class TronClassClient:
    def __init__(self, http_config: HttpConfig, session_store: SessionStore) -> None:
        self.http_config = http_config
        self.session_store = session_store
        self.tokens = session_store.load()
        self._course_ids: list[str] | None = None
        self._course_ids_expire_at = 0.0
        self.client = httpx.Client(
            base_url=http_config.base_url,
            timeout=http_config.timeout_seconds,
            follow_redirects=False,
            headers=self._base_headers(),
            cookies=self.tokens.cookies,
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "TronClassClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _base_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-Hans",
            "Origin": self.http_config.origin,
            "Referer": self.http_config.referer,
            "User-Agent": self.http_config.user_agent,
            "X-Requested-With": "XMLHttpRequest",
        }
        if self.tokens.x_session_id:
            headers["X-SESSION-ID"] = self.tokens.x_session_id
        return headers

    def _persist_response_session(self, response: httpx.Response) -> None:
        x_session_id = response.headers.get("X-SESSION-ID")
        cookies = dict(response.cookies)
        if not x_session_id and not cookies:
            return
        self.tokens = self.session_store.update(x_session_id=x_session_id, cookies=cookies)
        if self.tokens.x_session_id:
            self.client.headers["X-SESSION-ID"] = self.tokens.x_session_id
        for name, value in self.tokens.cookies.items():
            self.client.cookies.set(name, value)

    def reload_session(self) -> None:
        self.tokens = self.session_store.load()
        if self.tokens.x_session_id:
            self.client.headers["X-SESSION-ID"] = self.tokens.x_session_id
        else:
            self.client.headers.pop("X-SESSION-ID", None)
        self.client.cookies.clear()
        for name, value in self.tokens.cookies.items():
            self.client.cookies.set(name, value)

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        response = self.client.request(method, url, **kwargs)
        self._persist_response_session(response)
        if response.status_code >= 300:
            raise TronClassError(
                f"{method} {url} failed: HTTP {response.status_code}",
                status_code=response.status_code,
                retry_after_seconds=parse_retry_after(response.headers.get("Retry-After")),
            )
        return response

    def _json_request(self, method: str, url: str, **kwargs: Any) -> Any:
        response = self._request(method, url, **kwargs)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise TronClassError(f"{method} {url} did not return JSON") from exc

    def get_rollcalls(self) -> RollcallResponse:
        data = self._json_request(
            "GET",
            "/api/radar/rollcalls",
            params={"api_version": self.http_config.api_version},
        )
        return RollcallResponse.model_validate(data)

    @staticmethod
    def _extract_course_ids(payload: Any) -> list[str]:
        rows: Any = None
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            for key in ("courses", "data", "items"):
                if isinstance(payload.get(key), list):
                    rows = payload[key]
                    break
        if rows is None:
            raise TronClassError("GET /api/my-courses returned an unrecognized course list")
        course_ids: list[str] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            value = row.get("id")
            if isinstance(value, bool) or value is None:
                continue
            course_id = str(value).strip()
            if course_id and course_id not in seen:
                seen.add(course_id)
                course_ids.append(course_id)
        return course_ids

    def get_course_ids(self, *, refresh: bool = False) -> list[str]:
        """取当前账号的课程 id；课表查询需要它，长驻进程缓存半小时。"""
        if (
            not refresh
            and self._course_ids is not None
            and time.monotonic() < self._course_ids_expire_at
        ):
            return list(self._course_ids)
        data = self._json_request("GET", "/api/my-courses", params={"per_page": 1000})
        course_ids = self._extract_course_ids(data)
        self._course_ids = course_ids
        self._course_ids_expire_at = time.monotonic() + COURSE_CACHE_TTL_SECONDS
        return list(course_ids)

    def get_timetable_rollcalls(
        self,
        course_ids: Sequence[str] | None = None,
        *,
        rollcall_date: str | None = None,
    ) -> RollcallResponse:
        ids = [str(course_id) for course_id in course_ids] if course_ids is not None else self.get_course_ids()
        if not ids:
            return RollcallResponse()
        params: list[tuple[str, str]] = [("course_ids[]", course_id) for course_id in ids]
        if rollcall_date:
            params.append(("rollcall_date", rollcall_date))
        data = self._json_request("GET", "/api/timetable_rollcalls", params=params)
        return RollcallResponse.model_validate(data)

    def get_active_rollcalls(self, *, rollcall_date: str | None = None) -> RollcallResponse:
        """合并雷达与课表两路活动签到；课表来源故障时仍返回雷达结果并标明原因。"""
        radar = self.get_rollcalls()
        source_errors: dict[str, str] = {}
        timetable_rollcalls = []
        try:
            date_value = rollcall_date or datetime.now().astimezone().date().isoformat()
            timetable = self.get_timetable_rollcalls(rollcall_date=date_value)
            timetable_rollcalls = timetable.rollcalls
        except TronClassError as error:
            if error.status_code == 401:
                raise
            source_errors["timetable"] = str(error)
        except httpx.HTTPError as error:
            source_errors["timetable"] = f"{type(error).__name__}: {error}"
        except ValueError as error:
            source_errors["timetable"] = f"响应格式无法识别：{error}"
        merged = merge_rollcall_sources(
            [("radar", radar.rollcalls), ("timetable", timetable_rollcalls)]
        )
        return RollcallResponse(rollcalls=merged, source_errors=source_errors)

    def get_profile(self) -> Any:
        return self._json_request("GET", "/api/profile")

    def rollcall_url(self, rollcall_id: str) -> str:
        return urljoin(self.http_config.base_url, f"/api/rollcall/{rollcall_id}")

    def get_student_rollcalls(self, rollcall_id: str) -> Any:
        return self._json_request("GET", f"/api/rollcall/{rollcall_id}/student_rollcalls")

    def answer_number_rollcall(self, rollcall_id: str, number_code: str, device_id: str) -> Any:
        return self._json_request(
            "PUT",
            f"/api/rollcall/{rollcall_id}/answer_number_rollcall",
            json={"deviceId": device_id, "numberCode": number_code},
        )

    def answer_radar_rollcall(self, rollcall_id: str, payload: dict[str, Any]) -> Any:
        return self._json_request("PUT", f"/api/rollcall/{rollcall_id}/answer", json=payload)
