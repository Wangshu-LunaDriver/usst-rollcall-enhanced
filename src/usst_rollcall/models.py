from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Rollcall(BaseModel):
    """Flexible model for TronClass rollcall payloads."""

    model_config = ConfigDict(extra="allow")

    rollcall_id: str | int | None = None
    id: str | int | None = None
    course_title: str | None = None
    title: str | None = None
    created_by_name: str | None = None
    department_name: str | None = None
    is_expired: bool | None = None
    is_number: bool | None = None
    is_radar: bool | None = None
    is_qrcode: bool | None = None
    is_qr_code: bool | None = None
    rollcall_status: str | None = None
    status: str | None = None
    scored: bool | None = None
    discovery_sources: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _infer_type_flags_from_tokens(self) -> "Rollcall":
        """平台有些列表只在 source/type 里写类型，补齐成布尔标记供后续逻辑使用。"""
        raw = self.model_extra or {}
        tokens: set[str] = set()
        for key in ("source", "type", "rollcall_type", "sign_type", "attendance_type"):
            value = raw.get(key)
            if isinstance(value, str):
                tokens.update(re.split(r"[^a-z0-9]+", value.strip().lower()))
        if tokens & {"radar", "location"} and self.is_radar is not True:
            self.is_radar = True
        if tokens & {"number", "digit"} and self.is_number is not True:
            self.is_number = True
        return self

    @property
    def key(self) -> str:
        value = self.rollcall_id if self.rollcall_id is not None else self.id
        if value is not None:
            return str(value)
        payload = json.dumps(self.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        return str(abs(hash(payload)))

    @property
    def display_title(self) -> str:
        return self.course_title or self.title or "Unknown course"

    @property
    def course_key(self) -> str | None:
        """Stable cache key for the course, preferring the platform course id."""
        raw = self.model_extra or {}
        for key in ("course_id", "courseId", "course_code"):
            value = raw.get(key)
            if value is not None and str(value).strip():
                return f"id:{str(value).strip()}"
        title = (self.course_title or self.title or "").strip()
        if title:
            return f"title:{title.casefold()}"
        return None

    @property
    def is_qr(self) -> bool:
        if self.is_qrcode or self.is_qr_code:
            return True
        raw = self.model_extra or {}
        if any(raw.get(key) is True for key in ("is_qr", "isQrcode", "qrcode")):
            return True
        for key in ("source", "type", "rollcall_type", "sign_type", "attendance_type"):
            value = raw.get(key)
            if isinstance(value, str):
                tokens = set(re.split(r"[^a-z0-9]+", value.strip().lower()))
                if tokens & {"qr", "qrcode"}:
                    return True
        return False

    @property
    def type_label(self) -> str:
        if self.is_qr:
            return "qrcode"
        if self.is_radar:
            return "radar"
        if self.is_number:
            return "number"
        return "unknown"


class RollcallResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    rollcalls: list[Rollcall] = Field(default_factory=list)
    source_errors: dict[str, str] = Field(default_factory=dict)


_TYPE_FLAGS = ("is_number", "is_radar", "is_qrcode", "is_qr", "is_qr_code")


def _is_missing(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _merge_duplicate(primary: Rollcall, secondary: Rollcall) -> Rollcall:
    """同一场签到出现在两路结果里时保留雷达主记录，并补齐它缺的字段。"""
    merged = primary.model_dump()
    for key, value in secondary.model_dump().items():
        if key == "discovery_sources":
            continue
        if _is_missing(merged.get(key)) and not _is_missing(value):
            merged[key] = value
        elif key in _TYPE_FLAGS and value is True:
            merged[key] = True
    sources = list(dict.fromkeys([*primary.discovery_sources, *secondary.discovery_sources]))
    merged["discovery_sources"] = sources
    return Rollcall.model_validate(merged)


def merge_rollcall_sources(sources: list[tuple[str, list[Rollcall]]]) -> list[Rollcall]:
    """按平台签到 id 合并多路结果；保留首次出现顺序，重复项只出现一次。"""
    merged: dict[str, Rollcall] = {}
    order: list[str] = []
    for source_name, rollcalls in sources:
        for rollcall in rollcalls:
            tagged = rollcall.model_copy(
                update={
                    "discovery_sources": list(
                        dict.fromkeys([*rollcall.discovery_sources, source_name])
                    )
                }
            )
            key = tagged.key
            if key not in merged:
                merged[key] = tagged
                order.append(key)
            else:
                merged[key] = _merge_duplicate(merged[key], tagged)
    return [merged[key] for key in order]


class SessionTokens(BaseModel):
    x_session_id: str | None = None
    cookies: dict[str, str] = Field(default_factory=dict)
    updated_at: datetime | None = None

    def is_empty(self) -> bool:
        return not self.x_session_id and not self.cookies


class NotificationMessage(BaseModel):
    title: str
    body: str
    url: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class SignResult(BaseModel):
    attempted: bool
    success: bool
    method: str
    message: str
    rollcall_id: str | None = None
    raw: Any | None = None
    retryable: bool = False
    error_kind: str | None = None
    retry_after_seconds: float | None = None
    submitted_location: dict[str, Any] | None = None
    number_code: str | None = None
    number_code_source: str | None = None


class LoginResult(BaseModel):
    success: bool
    message: str
    final_url: str | None = None
    profile_id: str | None = None
    profile_name: str | None = None
