from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version as metadata_version
from pathlib import Path
from typing import Annotated

import httpx
import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .client import TronClassClient, TronClassError
from .config import (
    AccountConfig,
    AppConfig,
    LoginConfig,
    NotifyConfig,
    SignConfig,
    default_config_path,
    load_config,
    load_raw_config,
    resolve_data_path,
    write_config_data,
    write_default_config,
)
from .diagnostics import describe_sign_plan
from .instance_lock import SingleInstanceLock
from .login import LoginError, login as login_with_form
from .models import LoginResult, NotificationMessage, SignResult
from .notify import Notifier
from .retry_policy import compute_backoff_delay
from .session import SessionStore
from .signer import attempt_sign, classify_exception, find_number_code, is_rollcall_expired
from .state import StateStore
from .watcher import (
    apply_cached_radar_location,
    deliver_rollcall_notifications,
    fetch_active_rollcalls,
    flush_pending_expiry_notifications,
    flush_pending_result_notifications,
    handle_expired_rollcall,
    is_transient_poll_error,
    is_within_active_window,
    notify_error_once,
    now_in_timezone,
    parse_clock,
    poll_once,
    record_sign_result,
    watch,
)


app = typer.Typer(help="USST TronClass rollcall watcher.")
console = Console()


def package_version() -> str:
    try:
        return metadata_version("usst-rollcall")
    except PackageNotFoundError:
        return __version__


def version_callback(value: bool) -> None:
    if value:
        console.print(f"usst-rollcall {package_version()}")
        raise typer.Exit()


def prompt_masked_password(prompt: str = "Password: ") -> str:
    """Read a password from the terminal, echoing one asterisk per character."""
    if os.name != "nt":
        import getpass

        return getpass.getpass(prompt)

    import msvcrt

    chars: list[str] = []
    sys.stdout.write(prompt)
    sys.stdout.flush()
    while True:
        ch = msvcrt.getwch()
        if ch in ("\r", "\n"):
            sys.stdout.write("\n")
            sys.stdout.flush()
            return "".join(chars)
        if ch == "\x03":
            sys.stdout.write("\n")
            sys.stdout.flush()
            raise KeyboardInterrupt
        if ch == "\b":
            if chars:
                chars.pop()
                sys.stdout.write("\b \b")
                sys.stdout.flush()
            continue
        if ch in ("\x00", "\xe0"):
            msvcrt.getwch()
            continue
        if ord(ch) < 32:
            continue
        chars.append(ch)
        sys.stdout.write("*")
        sys.stdout.flush()


def _load_runtime(config_path: Path | None) -> tuple[AppConfig, Path, StateStore]:
    config, resolved_config_path = load_config(config_path)
    state_store = StateStore(resolve_data_path(resolved_config_path, config.state_file))
    return config, resolved_config_path, state_store


def _session_store(config_path: Path, account: AccountConfig) -> SessionStore:
    return SessionStore(resolve_data_path(config_path, account.session_file))


def _select_account(config: AppConfig, account_id: str) -> AccountConfig:
    try:
        return config.get_account(account_id)
    except KeyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc


def _sign_config_for_account(config: AppConfig, account: AccountConfig, override: bool | None) -> SignConfig:
    sign_config = account.sign
    if override is None:
        return sign_config
    return sign_config.model_copy(update={"enabled": override})


def _login_config_for_account(config: AppConfig, account: AccountConfig) -> LoginConfig:
    return account.login


def _notify_config_for_account(config: AppConfig, account: AccountConfig) -> NotifyConfig:
    return account.notify


def _sign_override_label(value: bool | None) -> str:
    if value is True:
        return "enabled by --sign"
    if value is False:
        return "disabled by --no-sign"
    return "from config"


def _notify_channels_label(notify_config: NotifyConfig) -> str:
    channels: list[str] = []
    if notify_config.console.enabled:
        channels.append("console")
    if notify_config.bark.enabled:
        channels.append("bark")
    if notify_config.gotify.enabled:
        channels.append("gotify")
    if notify_config.email.enabled:
        channels.append("email")
    return ", ".join(channels) if channels else "none"


def _ensure_raw_account(data: dict, account_id: str) -> dict:
    accounts = data.setdefault("accounts", [])
    if not isinstance(accounts, list):
        console.print("[red]accounts must be a list[/red]")
        raise typer.Exit(1)
    for account in accounts:
        if isinstance(account, dict) and account.get("id") == account_id:
            return account
    account = {
        "id": account_id,
        "name": account_id.capitalize(),
        "enabled": True,
        "session_file": f"sessions/{account_id}.json",
    }
    accounts.append(account)
    return account


def _print_watch_start(
    config: AppConfig,
    accounts: list[AccountConfig],
    *,
    all_accounts: bool,
    account_id: str,
    interval_seconds: float,
    sign_override: bool | None,
) -> None:
    scope = "all enabled accounts (--all active)" if all_accounts else f"single account: {account_id} (--all not active)"
    console.print("[bold]USST rollcall watch started[/bold]")
    console.print(f"Version: {package_version()}")
    console.print(f"Scope: {scope}")
    console.print(f"Auto sign: {_sign_override_label(sign_override)}")
    console.print(f"Active window: {config.watch.active_start}-{config.watch.active_end} ({config.watch.timezone})")
    console.print(f"Interval: {interval_seconds:g}s")

    table = Table("Account", "Name", "Auto Login", "Auto Sign", "Notify")
    for account in accounts:
        sign_config = _sign_config_for_account(config, account, sign_override)
        login_config = _login_config_for_account(config, account)
        notify_config = _notify_config_for_account(config, account)
        table.add_row(
            account.id,
            account.name,
            "enabled" if login_config.enabled else "disabled",
            "enabled" if sign_config.enabled else "disabled",
            _notify_channels_label(notify_config),
        )
    console.print(table)


def _run_login(
    config: AppConfig,
    account: AccountConfig,
    session_store: SessionStore,
    *,
    force: bool = False,
) -> LoginResult:
    login_config = _login_config_for_account(config, account)
    if force:
        login_config = login_config.model_copy(update={"enabled": True})
    try:
        result = login_with_form(config.http, login_config, session_store)
    except (LoginError, TronClassError, httpx.HTTPError) as exc:
        return LoginResult(success=False, message=str(exc))
    return result


def _try_relogin(
    config: AppConfig,
    account: AccountConfig,
    session_store: SessionStore,
) -> bool:
    result = _run_login(config, account, session_store)
    if result.success:
        profile = result.profile_name or result.profile_id or "unknown"
        console.print(f"[{account.id}] 自动登录成功：{profile}")
        return True
    console.print(f"[yellow][{account.id}] 自动登录失败：{result.message}[/yellow]")
    return False


def _ensure_account_session(
    config: AppConfig,
    account: AccountConfig,
    session_store: SessionStore,
    *,
    exit_on_failure: bool = True,
) -> bool:
    if not session_store.load().is_empty():
        return True
    login_config = _login_config_for_account(config, account)
    if not login_config.enabled:
        console.print(
            f"[red][{account.id}] 当前没有可用登录状态，请先配置账号密码。[/red]"
        )
        if exit_on_failure:
            raise typer.Exit(1)
        return False
    console.print(f"[{account.id}] 当前没有缓存登录状态，正在自动登录...")
    if not _try_relogin(config, account, session_store):
        if exit_on_failure:
            raise typer.Exit(1)
        return False
    return True


def _print_dry_run_report(
    account: AccountConfig,
    response_rollcalls: list,
    *,
    sign_config: SignConfig,
    client: TronClassClient,
    state_store: StateStore,
    source_errors: dict[str, str] | None = None,
) -> None:
    """Read-only attendance check: no submissions, notifications, or state writes."""
    console.print(f"[bold][{account.id}] DRY RUN：只检查，不提交、不发通知、不改状态库。[/bold]")
    for source, error in (source_errors or {}).items():
        console.print(f"[yellow][{account.id}] 签到来源 {source} 暂不可用，已保留其他来源：{error}[/yellow]")
    if not response_rollcalls:
        console.print(f"[{account.id}] 当前没有签到任务。")
        return
    table = Table("Course", "Type", "Source", "Platform status", "What watch would do", "Read-only probe")
    for rollcall in response_rollcalls:
        plan = describe_sign_plan(rollcall, sign_config)
        previous_status = state_store.get_sign_status(account.id, rollcall.key)
        if previous_status == "success":
            plan = "本地已确认成功：不会重复提交"
        probe = "-"
        if (
            plan.startswith("数字签到：先试读")
            and sign_config.enabled
            and sign_config.number_enabled
            and rollcall.is_number
        ):
            try:
                detail = client.get_student_rollcalls(rollcall.key)
            except TronClassError as exc:
                probe = f"取码检查失败：HTTP {exc.status_code or 'unknown'}"
            else:
                probe = (
                    "平台当前下发数字码：是（未提交）"
                    if find_number_code(detail)
                    else "平台当前下发数字码：否 → 实际会直接转人工"
                )
        elif rollcall.is_qr:
            probe = "仅提醒，需本人手动扫码"
        table.add_row(
            rollcall.display_title,
            rollcall.type_label,
            ", ".join(rollcall.discovery_sources) or "-",
            rollcall.status or rollcall.rollcall_status or "-",
            plan,
            probe,
        )
    console.print(table)


def _process_rollcalls(
    account: AccountConfig,
    response_rollcalls: list,
    *,
    state_store: StateStore,
    notifier: Notifier | None,
    notify: bool,
    sign_config: SignConfig,
    client: TronClassClient,
    show_empty_result: bool = True,
) -> None:
    if not response_rollcalls:
        if notify and notifier:
            flush_pending_result_notifications(
                account.id,
                account.name,
                state_store,
                notifier,
                sign_config,
            )
            flush_pending_expiry_notifications(
                account.id,
                account.name,
                state_store,
                notifier,
            )
        if show_empty_result:
            console.print(f"[{account.id}] 当前没有签到任务。")
        return

    console_notifier_enabled = bool(notifier and notifier.config.console.enabled)

    for rollcall in response_rollcalls:
        is_new = state_store.upsert_seen(account.id, rollcall)
        if is_new and not console_notifier_enabled:
            console.print(f"[{account.id}] 发现签到任务：{rollcall.display_title}（{rollcall.type_label}）")
        elif not is_new and not console_notifier_enabled:
            console.print(f"[{account.id}] 仍可处理的签到：{rollcall.display_title}（{rollcall.type_label}）")

        if sign_config.enabled and not is_rollcall_expired(rollcall) and state_store.should_attempt_sign(
            account.id,
            rollcall.key,
            max_attempts=sign_config.retry_max_attempts,
        ):
            try:
                runtime_sign_config = apply_cached_radar_location(state_store, account.id, rollcall, sign_config)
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
                account.id,
                rollcall,
                result,
                state_store,
                notifier=notifier,
                sign_config=sign_config,
            )
            final_result = result.success or not retry_pending
            if not result.success and retry_pending:
                console.print(f"[{account.id}] 自动签到未成功，稍后重试：{rollcall.display_title}，{result.message}")
            if not console_notifier_enabled or not (notify and sign_config.notify_result and final_result):
                if result.success:
                    console.print(f"[{account.id}] 自动签到成功：{rollcall.display_title}")
                elif result.attempted:
                    console.print(f"[{account.id}] 自动签到失败：{rollcall.display_title}，{result.message}")
                else:
                    console.print(f"[{account.id}] 未执行自动签到：{rollcall.display_title}，{result.message}")

        if notify and notifier:
            deliver_rollcall_notifications(
                account.id,
                account.name,
                state_store,
                notifier,
                rollcall,
                sign_config,
            )
        handle_expired_rollcall(
            account.id,
            account.name,
            state_store,
            notifier,
            rollcall,
            sign_config,
        )
    if notify and notifier:
        flush_pending_result_notifications(
            account.id,
            account.name,
            state_store,
            notifier,
            sign_config,
            skip_keys={rollcall.key for rollcall in response_rollcalls},
        )
        flush_pending_expiry_notifications(
            account.id,
            account.name,
            state_store,
            notifier,
            skip_keys={rollcall.key for rollcall in response_rollcalls},
        )


@app.command("init-config")
def init_config(
    path: Annotated[Path | None, typer.Option(help="Config file path.")] = None,
    force: Annotated[bool, typer.Option(help="Overwrite existing config.")] = False,
) -> None:
    config_path = write_default_config(path, force=force)
    console.print(f"Config written: {config_path}")


@app.command("where")
def where() -> None:
    console.print(default_config_path())


@app.command("version")
def version_command() -> None:
    console.print(f"usst-rollcall {package_version()}")


@app.command("set-account")
def set_account_command(
    username: Annotated[str, typer.Option(prompt=True, help="学号或账号。")],
    password: Annotated[str | None, typer.Option(help="登录密码；不传则交互输入，显示星号。")] = None,
    account_id: Annotated[str, typer.Option("--account", "-a", help="Account ID.")] = "main",
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    if password is None:
        password = prompt_masked_password()
    if not password:
        console.print("[red]密码不能为空。[/red]")
        raise typer.Exit(1)

    raw_config, resolved_config_path = load_raw_config(config_path)
    if not raw_config and not resolved_config_path.exists():
        write_default_config(resolved_config_path, force=True)
        raw_config, resolved_config_path = load_raw_config(resolved_config_path)

    account = _ensure_raw_account(raw_config, account_id)
    account["enabled"] = True
    account.setdefault("session_file", f"sessions/{account_id}.json")
    account["login"] = {
        **(account.get("login") or {}),
        "enabled": True,
        "username": username,
        "password": password,
        "password_env": None,
    }
    account["sign"] = {
        **(account.get("sign") or {}),
        "enabled": True,
    }

    write_config_data(resolved_config_path, raw_config)
    console.print(f"账号已保存：{account_id}")
    console.print("已默认开启自动登录和自动签到。")
    console.print(f"配置文件：{resolved_config_path}")


@app.command("accounts")
def accounts(config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None) -> None:
    config, resolved_config_path = load_config(config_path)
    table = Table("ID", "Name", "Enabled", "Session File", "Auto Login", "Auto Sign", "Notify")
    for account in config.accounts:
        login_config = _login_config_for_account(config, account)
        sign_config = _sign_config_for_account(config, account, None)
        notify_config = _notify_config_for_account(config, account)
        table.add_row(
            account.id,
            account.name,
            str(account.enabled),
            str(resolve_data_path(resolved_config_path, account.session_file)),
            "enabled" if login_config.enabled else "disabled",
            "enabled" if sign_config.enabled else "disabled",
            _notify_channels_label(notify_config),
        )
    console.print(table)


@app.command("login-status")
def login_status(
    account_id: Annotated[str, typer.Option("--account", "-a", help="Account ID.")] = "main",
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    config, resolved_config_path = load_config(config_path)
    account = _select_account(config, account_id)
    login_config = _login_config_for_account(config, account)
    store = _session_store(resolved_config_path, account)
    tokens = store.load()
    table = Table("Field", "Value")
    table.add_row("config", str(resolved_config_path))
    table.add_row("account_id", account.id)
    table.add_row("account_name", account.name)
    table.add_row("login_enabled", str(login_config.enabled))
    table.add_row("username", login_config.username or "<empty>")
    table.add_row(
        "password_source",
        f"env:{login_config.password_env}" if login_config.password_env else ("inline" if login_config.password else "<empty>"),
    )
    table.add_row("session_cache", str(store.path))
    table.add_row("cached_session", "yes" if not tokens.is_empty() else "no")
    table.add_row("cache_updated_at", str(tokens.updated_at or "<never>"))
    console.print(table)


@app.command("login")
def login_command(
    account_id: Annotated[str, typer.Option("--account", "-a", help="Account ID.")] = "main",
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    config, resolved_config_path = load_config(config_path)
    account = _select_account(config, account_id)
    session_store = _session_store(resolved_config_path, account)
    result = _run_login(config, account, session_store, force=True)
    if not result.success:
        console.print(f"[red]{account.id} 登录失败：{result.message}[/red]")
        raise typer.Exit(1)
    profile = result.profile_name or result.profile_id or "<unknown>"
    console.print(f"{account.id} 登录成功：{profile}")


@app.command("poll-once")
def poll_once_command(
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    account_id: Annotated[str, typer.Option("--account", "-a", help="Account ID.")] = "main",
    all_accounts: Annotated[bool, typer.Option("--all", help="Poll all enabled accounts.")] = False,
    notify: Annotated[bool, typer.Option(help="Send notification for newly seen rollcalls.")] = False,
    sign: Annotated[bool | None, typer.Option("--sign/--no-sign", help="Override auto sign for this run.")] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="只读检查当前签到与计划，不提交签到、不发通知、不改状态库。"),
    ] = False,
) -> None:
    config, resolved_config_path, state_store = _load_runtime(config_path)
    accounts_to_poll = config.enabled_accounts() if all_accounts else [_select_account(config, account_id)]
    try:
        with state_store:
            for account in accounts_to_poll:
                notifier = Notifier(_notify_config_for_account(config, account)) if notify and not dry_run else None
                sign_config = _sign_config_for_account(config, account, sign)
                session_store = _session_store(resolved_config_path, account)
                _ensure_account_session(config, account, session_store)
                try:
                    with TronClassClient(config.http, session_store) as client:
                        response = fetch_active_rollcalls(client)
                        if dry_run:
                            _print_dry_run_report(
                                account,
                                response.rollcalls,
                                sign_config=sign_config,
                                client=client,
                                state_store=state_store,
                                source_errors=response.source_errors,
                            )
                        else:
                            for source, error in response.source_errors.items():
                                console.print(
                                    f"[yellow][{account.id}] 签到来源 {source} 暂不可用，已保留其他来源：{error}[/yellow]"
                                )
                            _process_rollcalls(
                                account,
                                response.rollcalls,
                                state_store=state_store,
                                notifier=notifier,
                                notify=notify,
                                sign_config=sign_config,
                                client=client,
                                show_empty_result=True,
                            )
                except TronClassError as exc:
                    if exc.status_code != 401 or not _try_relogin(config, account, session_store):
                        raise
                    with TronClassClient(config.http, session_store) as client:
                        response = fetch_active_rollcalls(client)
                        if dry_run:
                            _print_dry_run_report(
                                account,
                                response.rollcalls,
                                sign_config=sign_config,
                                client=client,
                                state_store=state_store,
                                source_errors=response.source_errors,
                            )
                        else:
                            for source, error in response.source_errors.items():
                                console.print(
                                    f"[yellow][{account.id}] 签到来源 {source} 暂不可用，已保留其他来源：{error}[/yellow]"
                                )
                            _process_rollcalls(
                                account,
                                response.rollcalls,
                                state_store=state_store,
                                notifier=notifier,
                                notify=notify,
                                sign_config=sign_config,
                                client=client,
                                show_empty_result=True,
                            )
    except TronClassError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc


@app.command("watch")
def watch_command(
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    account_id: Annotated[str, typer.Option("--account", "-a", help="Account ID.")] = "main",
    all_accounts: Annotated[bool, typer.Option("--all", help="Watch all enabled accounts.")] = False,
    interval: Annotated[float | None, typer.Option(help="Override interval seconds.")] = None,
    sign: Annotated[bool | None, typer.Option("--sign/--no-sign", help="Override auto sign while watching.")] = None,
    ticks: Annotated[int | None, typer.Option(help="Stop after N ticks, useful for testing.")] = None,
) -> None:
    config, resolved_config_path = load_config(config_path)
    accounts_to_watch = config.enabled_accounts() if all_accounts else [_select_account(config, account_id)]
    interval_seconds = interval if interval is not None else config.watch.interval_seconds
    lock = SingleInstanceLock(resolved_config_path.parent / "watch.lock")
    if not lock.acquire():
        console.print("已经有一个 watch 实例在运行，本次不再启动。")
        return
    state_store = StateStore(resolve_data_path(resolved_config_path, config.state_file))
    _print_watch_start(
        config,
        accounts_to_watch,
        all_accounts=all_accounts,
        account_id=account_id,
        interval_seconds=interval_seconds,
        sign_override=sign,
    )

    idle_log_every = max(1, round(600 / interval_seconds)) if interval_seconds > 0 else 1
    last_active: bool | None = None

    def on_tick(tick: int, new_count: int, active: bool) -> None:
        nonlocal last_active
        if active:
            console.print(f"tick={tick} new_rollcalls={new_count}")
        elif last_active is not False or tick % idle_log_every == 0:
            console.print(f"tick={tick} idle=outside-active-window")
        last_active = active

    try:
        with state_store:
            if len(accounts_to_watch) == 1:
                account = accounts_to_watch[0]
                notifier = Notifier(_notify_config_for_account(config, account))
                sign_config = _sign_config_for_account(config, account, sign)
                session_store = _session_store(resolved_config_path, account)
                with TronClassClient(config.http, session_store) as client:
                    def prepare_session() -> None:
                        if not _ensure_account_session(
                            config, account, session_store, exit_on_failure=False
                        ):
                            raise TronClassError("没有可用登录状态，自动登录失败")

                    def recover_session() -> bool:
                        if not _try_relogin(config, account, session_store):
                            return False
                        client.reload_session()
                        return True

                    watch(
                        account.id,
                        account.name,
                        client,
                        state_store,
                        notifier,
                        interval_seconds=interval_seconds,
                        alert_cooldown_seconds=config.watch.alert_cooldown_seconds,
                        active_start=config.watch.active_start,
                        active_end=config.watch.active_end,
                        timezone_name=config.watch.timezone,
                        sign_config=sign_config,
                        prepare_session=prepare_session,
                        recover_session=recover_session,
                        stop_after=ticks,
                        on_tick=on_tick,
                        poll_backoff_base_seconds=config.watch.poll_backoff_base_seconds,
                        poll_backoff_max_seconds=config.watch.poll_backoff_max_seconds,
                        poll_backoff_jitter=config.watch.poll_backoff_jitter,
                    )
                return

            tick = 0
            active_start = parse_clock(config.watch.active_start)
            active_end = parse_clock(config.watch.active_end)
            account_transient_failures = {account.id: 0 for account in accounts_to_watch}
            while True:
                tick += 1
                total_new = 0
                active = is_within_active_window(now_in_timezone(config.watch.timezone), active_start, active_end)
                if active:
                    for account in accounts_to_watch:
                        previous_failures = account_transient_failures[account.id]
                        poll_succeeded = False
                        transient_failure = False
                        notifier = Notifier(_notify_config_for_account(config, account))
                        sign_config = _sign_config_for_account(config, account, sign)
                        session_store = _session_store(resolved_config_path, account)
                        try:
                            if not _ensure_account_session(
                                config, account, session_store, exit_on_failure=False
                            ):
                                raise TronClassError("没有可用登录状态，自动登录失败")
                            with TronClassClient(config.http, session_store) as client:
                                try:
                                    total_new += len(
                                        poll_once(
                                            account.id,
                                            account.name,
                                            client,
                                            state_store,
                                            notifier,
                                            sign_config,
                                        )
                                    )
                                except TronClassError as error:
                                    if error.status_code == 401 and _try_relogin(config, account, session_store):
                                        try:
                                            with TronClassClient(config.http, session_store) as retry_client:
                                                total_new += len(
                                                    poll_once(
                                                        account.id,
                                                        account.name,
                                                        retry_client,
                                                        state_store,
                                                        notifier,
                                                        sign_config,
                                                    )
                                                )
                                            poll_succeeded = True
                                        except Exception as retry_error:
                                            wrapped_retry = (
                                                retry_error
                                                if isinstance(retry_error, TronClassError)
                                                else TronClassError(f"{type(retry_error).__name__}: {retry_error}")
                                            )
                                            notify_error_once(
                                                account.id,
                                                account.name,
                                                state_store,
                                                notifier,
                                                wrapped_retry,
                                                config.watch.alert_cooldown_seconds,
                                            )
                                            transient_failure = is_transient_poll_error(retry_error)
                                    else:
                                        notify_error_once(
                                            account.id,
                                            account.name,
                                            state_store,
                                            notifier,
                                            error,
                                            config.watch.alert_cooldown_seconds,
                                        )
                                        transient_failure = is_transient_poll_error(error)
                                else:
                                    poll_succeeded = True
                        except Exception as error:
                            wrapped = (
                                error
                                if isinstance(error, TronClassError)
                                else TronClassError(f"{type(error).__name__}: {error}")
                            )
                            notify_error_once(
                                account.id,
                                account.name,
                                state_store,
                                notifier,
                                wrapped,
                                config.watch.alert_cooldown_seconds,
                            )
                            if not poll_succeeded:
                                transient_failure = is_transient_poll_error(error)
                        if poll_succeeded:
                            account_transient_failures[account.id] = 0
                        elif transient_failure:
                            account_transient_failures[account.id] = previous_failures + 1
                        else:
                            account_transient_failures[account.id] = 0
                else:
                    account_transient_failures = {account.id: 0 for account in accounts_to_watch}
                if active:
                    console.print(f"tick={tick} accounts={len(accounts_to_watch)} new_rollcalls={total_new}")
                elif last_active is not False or tick % idle_log_every == 0:
                    console.print(f"tick={tick} accounts={len(accounts_to_watch)} idle=outside-active-window")
                last_active = active
                if ticks is not None and tick >= ticks:
                    return
                sleep_seconds = interval_seconds
                worst_failures = max(account_transient_failures.values(), default=0)
                if worst_failures:
                    backoff = compute_backoff_delay(
                        worst_failures,
                        base_seconds=config.watch.poll_backoff_base_seconds,
                        max_seconds=config.watch.poll_backoff_max_seconds,
                        jitter_ratio=config.watch.poll_backoff_jitter,
                    )
                    sleep_seconds = max(sleep_seconds, backoff)
                time.sleep(sleep_seconds)
    except KeyboardInterrupt:
        console.print("Stopped.")
    except TronClassError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    finally:
        lock.release()


@app.command("notify-test")
def notify_test(
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    account_id: Annotated[str, typer.Option("--account", "-a", help="Account ID.")] = "main",
    all_accounts: Annotated[bool, typer.Option("--all", help="Send test notifications to all enabled accounts.")] = False,
) -> None:
    config, _resolved_config_path = load_config(config_path)
    accounts_to_notify = config.enabled_accounts() if all_accounts else [_select_account(config, account_id)]
    for account in accounts_to_notify:
        notify_config = _notify_config_for_account(config, account)
        sent = Notifier(notify_config).send(
            NotificationMessage(
                title="USST rollcall test",
                body=f"Notification channel is working for account: {account.name}.",
            )
        )
        console.print(f"[{account.id}] Sent via: {', '.join(sent) if sent else '<none>'}")


@app.callback()
def app_callback(
    _version: Annotated[
        bool | None,
        typer.Option("--version", callback=version_callback, help="Show version and exit."),
    ] = None,
) -> None:
    return None


def main() -> None:
    app()
