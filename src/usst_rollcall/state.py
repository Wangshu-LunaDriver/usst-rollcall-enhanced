from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import Rollcall, SignResult


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rollcall_events (
                account_id TEXT NOT NULL DEFAULT 'main',
                rollcall_key TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                course_title TEXT,
                type_label TEXT,
                status TEXT,
                notification_sent_at TEXT,
                notification_attempt_count INTEGER NOT NULL DEFAULT 0,
                result_notification_sent_at TEXT,
                result_notification_attempt_count INTEGER NOT NULL DEFAULT 0,
                expired_seen_at TEXT,
                expiry_notification_sent_at TEXT,
                expiry_notification_attempt_count INTEGER NOT NULL DEFAULT 0,
                sign_attempted_at TEXT,
                sign_status TEXT,
                sign_message TEXT,
                sign_attempt_count INTEGER NOT NULL DEFAULT 0,
                sign_retryable INTEGER NOT NULL DEFAULT 0,
                sign_next_retry_at TEXT,
                sign_error_kind TEXT,
                sign_number_code TEXT,
                sign_number_code_source TEXT,
                raw_json TEXT NOT NULL,
                PRIMARY KEY (account_id, rollcall_key)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_events (
                account_id TEXT NOT NULL,
                alert_key TEXT NOT NULL,
                first_sent_at TEXT NOT NULL,
                last_sent_at TEXT NOT NULL,
                sent_count INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (account_id, alert_key)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS radar_location_cache (
                account_id TEXT NOT NULL,
                course_key TEXT NOT NULL,
                course_title TEXT,
                name TEXT,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                accuracy REAL NOT NULL,
                altitude REAL,
                altitude_accuracy REAL,
                heading REAL,
                speed REAL,
                updated_at TEXT NOT NULL,
                success_count INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (account_id, course_key)
            )
            """
        )
        self._migrate_account_id()
        self._migrate_rollcall_event_columns()
        self.conn.commit()

    def _migrate_account_id(self) -> None:
        columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(rollcall_events)").fetchall()
        }
        if "account_id" in columns:
            return
        self.conn.execute("ALTER TABLE rollcall_events RENAME TO rollcall_events_old")
        self.conn.execute(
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
                result_notification_sent_at TEXT,
                result_notification_attempt_count INTEGER NOT NULL DEFAULT 0,
                expired_seen_at TEXT,
                expiry_notification_sent_at TEXT,
                expiry_notification_attempt_count INTEGER NOT NULL DEFAULT 0,
                sign_attempted_at TEXT,
                sign_status TEXT,
                sign_message TEXT,
                sign_attempt_count INTEGER NOT NULL DEFAULT 0,
                sign_retryable INTEGER NOT NULL DEFAULT 0,
                sign_next_retry_at TEXT,
                sign_error_kind TEXT,
                sign_number_code TEXT,
                sign_number_code_source TEXT,
                raw_json TEXT NOT NULL,
                PRIMARY KEY (account_id, rollcall_key)
            )
            """
        )
        self.conn.execute(
            """
            INSERT INTO rollcall_events (
                account_id, rollcall_key, first_seen_at, last_seen_at, course_title,
                type_label, status, notification_sent_at, raw_json
            )
            SELECT 'main', rollcall_key, first_seen_at, last_seen_at, course_title,
                   type_label, status, notification_sent_at, raw_json
            FROM rollcall_events_old
            """
        )
        self.conn.execute("DROP TABLE rollcall_events_old")

    def _migrate_rollcall_event_columns(self) -> None:
        columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(rollcall_events)").fetchall()
        }
        migrations = {
            "notification_attempt_count": "ALTER TABLE rollcall_events ADD COLUMN notification_attempt_count INTEGER NOT NULL DEFAULT 0",
            "result_notification_sent_at": "ALTER TABLE rollcall_events ADD COLUMN result_notification_sent_at TEXT",
            "result_notification_attempt_count": "ALTER TABLE rollcall_events ADD COLUMN result_notification_attempt_count INTEGER NOT NULL DEFAULT 0",
            "expired_seen_at": "ALTER TABLE rollcall_events ADD COLUMN expired_seen_at TEXT",
            "expiry_notification_sent_at": "ALTER TABLE rollcall_events ADD COLUMN expiry_notification_sent_at TEXT",
            "expiry_notification_attempt_count": "ALTER TABLE rollcall_events ADD COLUMN expiry_notification_attempt_count INTEGER NOT NULL DEFAULT 0",
            "sign_attempted_at": "ALTER TABLE rollcall_events ADD COLUMN sign_attempted_at TEXT",
            "sign_status": "ALTER TABLE rollcall_events ADD COLUMN sign_status TEXT",
            "sign_message": "ALTER TABLE rollcall_events ADD COLUMN sign_message TEXT",
            "sign_attempt_count": "ALTER TABLE rollcall_events ADD COLUMN sign_attempt_count INTEGER NOT NULL DEFAULT 0",
            "sign_retryable": "ALTER TABLE rollcall_events ADD COLUMN sign_retryable INTEGER NOT NULL DEFAULT 0",
            "sign_next_retry_at": "ALTER TABLE rollcall_events ADD COLUMN sign_next_retry_at TEXT",
            "sign_error_kind": "ALTER TABLE rollcall_events ADD COLUMN sign_error_kind TEXT",
            "sign_number_code": "ALTER TABLE rollcall_events ADD COLUMN sign_number_code TEXT",
            "sign_number_code_source": "ALTER TABLE rollcall_events ADD COLUMN sign_number_code_source TEXT",
        }
        for column, sql in migrations.items():
            if column not in columns:
                self.conn.execute(sql)
        if "result_notification_sent_at" not in columns:
            # 旧版本把发现提醒和签到结果分开发送；已有的提醒记录按已处理迁移，避免升级后补发重复结果。
            self.conn.execute(
                """
                UPDATE rollcall_events
                SET result_notification_sent_at = notification_sent_at
                WHERE notification_sent_at IS NOT NULL
                """
            )

    def upsert_seen(self, account_id: str, rollcall: Rollcall) -> bool:
        key = rollcall.key
        existing = self.conn.execute(
            "SELECT rollcall_key FROM rollcall_events WHERE account_id = ? AND rollcall_key = ?",
            (account_id, key),
        ).fetchone()
        timestamp = now_iso()
        if existing:
            self.conn.execute(
                """
                UPDATE rollcall_events
                SET last_seen_at = ?, status = ?, raw_json = ?
                WHERE account_id = ? AND rollcall_key = ?
                """,
                (timestamp, rollcall.status, rollcall.model_dump_json(), account_id, key),
            )
            self.conn.commit()
            return False
        self.conn.execute(
            """
            INSERT INTO rollcall_events (
                account_id, rollcall_key, first_seen_at, last_seen_at, course_title,
                type_label, status, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                key,
                timestamp,
                timestamp,
                rollcall.display_title,
                rollcall.type_label,
                rollcall.status,
                rollcall.model_dump_json(),
            ),
        )
        self.conn.commit()
        return True

    def mark_notified(self, account_id: str, rollcall_key: str) -> None:
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET notification_sent_at = ?
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (now_iso(), account_id, rollcall_key),
        )
        self.conn.commit()

    def was_notified(self, account_id: str, rollcall_key: str) -> bool:
        row = self.conn.execute(
            """
            SELECT notification_sent_at
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        return bool(row and row["notification_sent_at"])

    def should_attempt_notification(
        self,
        account_id: str,
        rollcall_key: str,
        *,
        max_attempts: int,
    ) -> bool:
        row = self.conn.execute(
            """
            SELECT notification_sent_at, notification_attempt_count
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        if row is None or row["notification_sent_at"]:
            return False
        return (row["notification_attempt_count"] or 0) < max_attempts

    def mark_notification_attempt(self, account_id: str, rollcall_key: str) -> int:
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET notification_attempt_count = notification_attempt_count + 1
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT notification_attempt_count FROM rollcall_events WHERE account_id = ? AND rollcall_key = ?",
            (account_id, rollcall_key),
        ).fetchone()
        return int(row["notification_attempt_count"] or 0) if row else 0

    def was_result_notified(self, account_id: str, rollcall_key: str) -> bool:
        row = self.conn.execute(
            """
            SELECT result_notification_sent_at
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        return bool(row and row["result_notification_sent_at"])

    def should_attempt_result_notification(
        self,
        account_id: str,
        rollcall_key: str,
        *,
        max_attempts: int,
    ) -> bool:
        row = self.conn.execute(
            """
            SELECT result_notification_sent_at, result_notification_attempt_count
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        if row is None or row["result_notification_sent_at"]:
            return False
        return (row["result_notification_attempt_count"] or 0) < max_attempts

    def mark_result_notification_attempt(self, account_id: str, rollcall_key: str) -> int:
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET result_notification_attempt_count = result_notification_attempt_count + 1
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        )
        self.conn.commit()
        row = self.conn.execute(
            """
            SELECT result_notification_attempt_count
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        return int(row["result_notification_attempt_count"] or 0) if row else 0

    def mark_result_notified(self, account_id: str, rollcall_key: str) -> None:
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET result_notification_sent_at = COALESCE(result_notification_sent_at, ?)
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (now_iso(), account_id, rollcall_key),
        )
        self.conn.commit()

    def was_expiry_notified(self, account_id: str, rollcall_key: str) -> bool:
        row = self.conn.execute(
            """
            SELECT expiry_notification_sent_at
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        return bool(row and row["expiry_notification_sent_at"])

    def mark_expired_seen(self, account_id: str, rollcall_key: str) -> None:
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET expired_seen_at = COALESCE(expired_seen_at, ?)
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (now_iso(), account_id, rollcall_key),
        )
        self.conn.commit()

    def should_attempt_expiry_notification(
        self,
        account_id: str,
        rollcall_key: str,
        *,
        max_attempts: int,
    ) -> bool:
        row = self.conn.execute(
            """
            SELECT expired_seen_at, expiry_notification_sent_at, expiry_notification_attempt_count
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        if row is None or not row["expired_seen_at"] or row["expiry_notification_sent_at"]:
            return False
        return (row["expiry_notification_attempt_count"] or 0) < max_attempts

    def mark_expiry_notification_attempt(self, account_id: str, rollcall_key: str) -> int:
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET expiry_notification_attempt_count = expiry_notification_attempt_count + 1
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        )
        self.conn.commit()
        row = self.conn.execute(
            """
            SELECT expiry_notification_attempt_count
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        return int(row["expiry_notification_attempt_count"] or 0) if row else 0

    def mark_expiry_notified(self, account_id: str, rollcall_key: str) -> None:
        timestamp = now_iso()
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET expired_seen_at = COALESCE(expired_seen_at, ?),
                expiry_notification_sent_at = COALESCE(expiry_notification_sent_at, ?)
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (timestamp, timestamp, account_id, rollcall_key),
        )
        self.conn.commit()

    def list_pending_expiry_notifications(self, *, max_attempts: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT rollcall_key, course_title, type_label, sign_status
            FROM rollcall_events
            WHERE expired_seen_at IS NOT NULL
              AND expiry_notification_sent_at IS NULL
              AND expiry_notification_attempt_count < ?
            ORDER BY expired_seen_at
            """,
            (max_attempts,),
        ).fetchall()

    def should_attempt_sign(self, account_id: str, rollcall_key: str, *, max_attempts: int) -> bool:
        row = self.conn.execute(
            """
            SELECT sign_attempted_at, sign_status, sign_attempt_count, sign_retryable,
                   sign_next_retry_at
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        if row is None or not row["sign_attempted_at"]:
            return True
        if (row["sign_status"] or "").strip().lower() == "success":
            return False
        if not bool(row["sign_retryable"]) or (row["sign_attempt_count"] or 0) >= max_attempts:
            return False
        next_retry_at = row["sign_next_retry_at"]
        if not next_retry_at:
            return True
        try:
            return parse_iso(next_retry_at) <= datetime.now(timezone.utc)
        except (TypeError, ValueError):
            return True

    def is_sign_retry_pending(self, account_id: str, rollcall_key: str, *, max_attempts: int) -> bool:
        row = self.conn.execute(
            """
            SELECT sign_attempted_at, sign_status, sign_retryable, sign_attempt_count
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        if row is None or not row["sign_attempted_at"]:
            return False
        if (row["sign_status"] or "").strip().lower() == "success":
            return False
        return bool(row["sign_retryable"]) and (row["sign_attempt_count"] or 0) < max_attempts

    @staticmethod
    def _sign_result_from_row(row: sqlite3.Row, *, max_attempts: int) -> SignResult | None:
        if row is None or not row["sign_attempted_at"]:
            return None
        status = (row["sign_status"] or "").strip().lower()
        if not status:
            return None
        retryable = bool(row["sign_retryable"])
        attempt_count = int(row["sign_attempt_count"] or 0)
        if status != "success" and retryable and attempt_count < max_attempts:
            return None
        return SignResult(
            attempted=status in {"success", "failed"},
            success=status == "success",
            method=row["type_label"] or "unknown",
            message=row["sign_message"] or "",
            rollcall_id=row["rollcall_key"],
            retryable=retryable,
            error_kind=row["sign_error_kind"] if "sign_error_kind" in row.keys() else None,
            number_code=row["sign_number_code"] if "sign_number_code" in row.keys() else None,
            number_code_source=(
                row["sign_number_code_source"] if "sign_number_code_source" in row.keys() else None
            ),
        )

    def get_final_sign_result(
        self,
        account_id: str,
        rollcall_key: str,
        *,
        max_attempts: int,
    ) -> SignResult | None:
        row = self.conn.execute(
            """
            SELECT rollcall_key, type_label, sign_attempted_at, sign_status,
                   sign_message, sign_attempt_count, sign_retryable, sign_error_kind,
                   sign_number_code, sign_number_code_source
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        return self._sign_result_from_row(row, max_attempts=max_attempts)

    def get_sign_status(self, account_id: str, rollcall_key: str) -> str | None:
        row = self.conn.execute(
            "SELECT sign_status FROM rollcall_events WHERE account_id = ? AND rollcall_key = ?",
            (account_id, rollcall_key),
        ).fetchone()
        if not row or not row["sign_status"]:
            return None
        return str(row["sign_status"]).strip().lower() or None

    def list_pending_final_results(self, *, max_attempts: int) -> list[tuple[sqlite3.Row, SignResult]]:
        rows = self.conn.execute(
            """
            SELECT rollcall_key, course_title, type_label, notification_sent_at,
                   result_notification_sent_at, result_notification_attempt_count,
                   sign_attempted_at, sign_status, sign_message,
                   sign_attempt_count, sign_retryable, sign_error_kind,
                   sign_number_code, sign_number_code_source
            FROM rollcall_events
            WHERE sign_attempted_at IS NOT NULL
              AND result_notification_sent_at IS NULL
            ORDER BY sign_attempted_at
            """
        ).fetchall()
        pending: list[tuple[sqlite3.Row, SignResult]] = []
        for row in rows:
            result = self._sign_result_from_row(row, max_attempts=max_attempts)
            if result is not None:
                pending.append((row, result))
        return pending

    def mark_sign_result(self, account_id: str, rollcall_key: str, result: SignResult) -> int:
        status = "success" if result.success else "skipped"
        if result.attempted and not result.success:
            status = "failed"
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET sign_attempted_at = ?, sign_status = ?, sign_message = ?,
                sign_attempt_count = sign_attempt_count + 1,
                sign_retryable = ?, sign_error_kind = ?, sign_next_retry_at = NULL,
                sign_number_code = ?, sign_number_code_source = ?
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (
                now_iso(),
                status,
                result.message,
                1 if result.retryable else 0,
                result.error_kind,
                result.number_code,
                result.number_code_source,
                account_id,
                rollcall_key,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            """
            SELECT sign_attempt_count
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        return int(row["sign_attempt_count"] or 0) if row else 0

    def schedule_sign_retry(self, account_id: str, rollcall_key: str, next_retry_at: str) -> None:
        self.conn.execute(
            """
            UPDATE rollcall_events
            SET sign_next_retry_at = ?
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (next_retry_at, account_id, rollcall_key),
        )
        self.conn.commit()

    def get_sign_next_retry_at(self, account_id: str, rollcall_key: str) -> str | None:
        row = self.conn.execute(
            """
            SELECT sign_next_retry_at
            FROM rollcall_events
            WHERE account_id = ? AND rollcall_key = ?
            """,
            (account_id, rollcall_key),
        ).fetchone()
        return str(row["sign_next_retry_at"]) if row and row["sign_next_retry_at"] else None

    def remember_radar_location(
        self,
        account_id: str,
        course_key: str,
        course_title: str,
        location: dict,
    ) -> None:
        """Remember a radar location only after the platform confirmed success."""
        self.conn.execute(
            """
            INSERT INTO radar_location_cache (
                account_id, course_key, course_title, name, latitude, longitude,
                accuracy, altitude, altitude_accuracy, heading, speed,
                updated_at, success_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(account_id, course_key) DO UPDATE SET
                course_title = excluded.course_title,
                name = excluded.name,
                latitude = excluded.latitude,
                longitude = excluded.longitude,
                accuracy = excluded.accuracy,
                altitude = excluded.altitude,
                altitude_accuracy = excluded.altitude_accuracy,
                heading = excluded.heading,
                speed = excluded.speed,
                updated_at = excluded.updated_at,
                success_count = radar_location_cache.success_count + 1
            """,
            (
                account_id,
                course_key,
                course_title,
                location.get("name"),
                float(location["latitude"]),
                float(location["longitude"]),
                float(location.get("accuracy", 35.0)),
                location.get("altitude"),
                location.get("altitude_accuracy"),
                location.get("heading"),
                location.get("speed"),
                now_iso(),
            ),
        )
        self.conn.commit()

    def get_cached_radar_location(self, account_id: str, course_key: str) -> dict | None:
        row = self.conn.execute(
            """
            SELECT name, latitude, longitude, accuracy, altitude, altitude_accuracy,
                   heading, speed, course_title, updated_at, success_count
            FROM radar_location_cache
            WHERE account_id = ? AND course_key = ?
            """,
            (account_id, course_key),
        ).fetchone()
        return dict(row) if row else None

    def should_send_alert(self, account_id: str, alert_key: str, cooldown_seconds: float) -> bool:
        row = self.conn.execute(
            """
            SELECT last_sent_at
            FROM alert_events
            WHERE account_id = ? AND alert_key = ?
            """,
            (account_id, alert_key),
        ).fetchone()
        if not row:
            return True
        if cooldown_seconds <= 0:
            return True
        last_sent_at = parse_iso(row["last_sent_at"])
        elapsed = datetime.now(timezone.utc) - last_sent_at
        return elapsed.total_seconds() >= cooldown_seconds

    def mark_alert_sent(self, account_id: str, alert_key: str) -> None:
        timestamp = now_iso()
        self.conn.execute(
            """
            INSERT INTO alert_events (
                account_id, alert_key, first_sent_at, last_sent_at, sent_count
            ) VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(account_id, alert_key) DO UPDATE SET
                last_sent_at = excluded.last_sent_at,
                sent_count = sent_count + 1
            """,
            (account_id, alert_key, timestamp, timestamp),
        )
        self.conn.commit()
