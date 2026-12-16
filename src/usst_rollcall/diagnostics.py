from __future__ import annotations

from .config import SignConfig
from .models import Rollcall
from .signer import COMPLETED_STATUSES, is_rollcall_expired


def describe_sign_plan(rollcall: Rollcall, sign_config: SignConfig) -> str:
    """Describe what watch would do, without calling the signer or platform."""
    if is_rollcall_expired(rollcall):
        return "已过期：跳过自动签到"
    status = (rollcall.status or rollcall.rollcall_status or "").strip().lower()
    if status in COMPLETED_STATUSES:
        return "平台显示已完成：不会重复提交"
    if status and status != "absent":
        return f"状态为 {status}：不满足自动签到条件"
    if not sign_config.enabled:
        return "自动签到已关闭：只检查与通知"
    if rollcall.is_qr:
        return "二维码签到：不自动提交，转人工扫码"
    if rollcall.is_number:
        if not sign_config.number_enabled:
            return "数字签到：自动提交已关闭，转人工"
        return "数字签到：先试读平台数字码；取不到直接转人工，不重试"
    if rollcall.is_radar:
        if not sign_config.radar_enabled:
            return "雷达签到：自动提交已关闭，转人工"
        candidates = sign_config.radar_locations or [sign_config.radar_location]
        configured = [
            location
            for location in candidates
            if location.latitude is not None and location.longitude is not None
        ]
        if not configured:
            return "雷达签到：未配置坐标，转人工"
        return f"雷达签到：将依次尝试 {len(configured)} 个配置坐标并回查确认"
    return "未知类型：不自动提交，转人工"
