"""Infrastructure primitives: SQLite WAL connections, optimistic-lock transactions, hashing, and atomic JSON."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Iterator


class CampusAbError(Exception):
    """Base error for campus recruitment A/B traffic routing and guardrail systems."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "details": self.details,
        }


class InvalidTrafficSpecError(CampusAbError):
    """Raised when bucket range, weight, or graduate request schema is invalid."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__("INVALID_TRAFFIC_SPEC", message, details)


class EpochConflictError(CampusAbError):
    """Raised when an optimistic-lock epoch update fails due to stale expected version."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__("EPOCH_VERSION_CONFLICT", message, details)


class StaleConfigHashError(CampusAbError):
    """Raised when downstream consumer cache or request config_hash mismatches active epoch."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__("STALE_CONFIG_HASH", message, details)


class CircuitBrokenError(CampusAbError):
    """Raised when an experiment is halted by fake-job report-rate circuit breaker."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__("CIRCUIT_BREAKER_OPEN", message, details)


def utc_now_iso() -> str:
    """Return ISO-8601 UTC timestamp string with second precision."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def resolve_db_path(explicit_path: str | Path | None = None) -> Path:
    """Resolve SQLite database path from explicit argument or CAMPUS_AB_DB_PATH env."""
    if explicit_path is not None:
        path = Path(explicit_path)
    else:
        env_val = os.environ.get("CAMPUS_AB_DB_PATH", "").strip()
        if env_val:
            path = Path(env_val)
        else:
            path = Path.cwd() / "var" / "campus_ab.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def open_wal_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open SQLite connection configured with WAL journal mode and strict foreign keys."""
    resolved = resolve_db_path(db_path)
    conn = sqlite3.connect(str(resolved), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def begin_immediate(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Execute statements inside an exclusive SQLite BEGIN IMMEDIATE transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize payload into deterministic sorted-key UTF-8 JSON bytes."""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def compute_config_hash(payload: Any) -> str:
    """Compute SHA-256 hex digest over canonical serialized payload."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Atomically write JSON payload using NamedTemporaryFile + fsync + os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    return dest


def load_json_file(file_path: str | Path) -> Any:
    """Read and parse a UTF-8 JSON file with explicit diagnostic error if malformed."""
    path = Path(file_path)
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)
