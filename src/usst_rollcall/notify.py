from __future__ import annotations

import smtplib
import sys
from email.message import EmailMessage
from urllib.parse import quote

import httpx
from rich.console import Console

from .config import EmailConfig, NotifyConfig
from .models import NotificationMessage


class NotificationError(RuntimeError):
    pass


REMOTE_CHANNELS = ("bark", "gotify", "email")


def compose_email(config: EmailConfig, message: NotificationMessage) -> EmailMessage:
    """把通知组装成 UTF-8 纯文本邮件，保留正文的换行和分字段排版。"""
    email = EmailMessage()
    email["Subject"] = message.title
    email["From"] = config.from_addr
    email["To"] = ", ".join(config.to_addrs)
    body = message.body
    if message.url:
        body = f"{body}\n\n{message.url}"
    email.set_content(body, subtype="plain", charset="utf-8")
    return email


class Notifier:
    def __init__(self, config: NotifyConfig) -> None:
        self.config = config
        self.console = Console()

    @property
    def has_remote_channels(self) -> bool:
        return any((self.config.bark.enabled, self.config.gotify.enabled, self.config.email.enabled))

    def is_delivered(self, sent: list[str]) -> bool:
        if self.has_remote_channels:
            return any(name in sent for name in REMOTE_CHANNELS)
        return True

    def _secrets(self) -> list[str]:
        secrets = {
            self.config.bark.key,
            self.config.gotify.token,
            self.config.email.password,
            self.config.email.resolved_password(),
        }
        return sorted((secret for secret in secrets if secret), key=len, reverse=True)

    def _sanitize(self, text: str) -> str:
        for secret in self._secrets():
            text = text.replace(secret, "***")
        return text

    def send(self, message: NotificationMessage) -> list[str]:
        sent: list[str] = []
        errors: list[str] = []
        channels = (
            ("console", self.config.console.enabled, self._send_console),
            ("bark", self.config.bark.enabled, self._send_bark),
            ("gotify", self.config.gotify.enabled, self._send_gotify),
            ("email", self.config.email.enabled, self._send_email),
        )
        for name, enabled, sender in channels:
            if not enabled:
                continue
            try:
                sender(message)
            except Exception as exc:
                errors.append(f"{name}: {self._sanitize(str(exc))}")
            else:
                sent.append(name)
        if errors:
            print(f"[notify] {'; '.join(errors)}", file=sys.stderr)
        return sent

    def _send_console(self, message: NotificationMessage) -> None:
        self.console.print(f"[bold yellow]{message.title}[/bold yellow]")
        self.console.print(message.body)
        if message.url:
            self.console.print(message.url)

    def _send_bark(self, message: NotificationMessage) -> None:
        cfg = self.config.bark
        if not cfg.key:
            raise NotificationError("Bark is enabled but key is empty")
        title = quote(message.title, safe="")
        body = quote(message.body, safe="")
        url = f"{cfg.server.rstrip('/')}/{cfg.key}/{title}/{body}"
        params: dict[str, str] = {"group": cfg.group}
        if cfg.sound:
            params["sound"] = cfg.sound
        if message.url:
            params["url"] = message.url
        response = httpx.get(url, params=params, timeout=10)
        response.raise_for_status()

    def _send_gotify(self, message: NotificationMessage) -> None:
        cfg = self.config.gotify
        if not cfg.server or not cfg.token:
            raise NotificationError("Gotify is enabled but server/token is empty")
        response = httpx.post(
            f"{cfg.server.rstrip('/')}/message",
            params={"token": cfg.token},
            json={
                "title": message.title,
                "message": message.body,
                "priority": cfg.priority,
                "extras": {"client::display": {"contentType": "text/markdown"}},
            },
            timeout=10,
        )
        response.raise_for_status()

    def _send_email(self, message: NotificationMessage) -> None:
        cfg = self.config.email
        if not cfg.smtp_host or not cfg.from_addr or not cfg.to_addrs:
            raise NotificationError("Email is enabled but smtp_host/from_addr/to_addrs is incomplete")
        email = compose_email(cfg, message)
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as smtp:
            if cfg.use_tls:
                smtp.starttls()
            if cfg.username:
                smtp.login(cfg.username, cfg.resolved_password())
            smtp.send_message(email)
