from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from .dexscreener import utc_now


ZERO_HASH = "0" * 64


class JournalError(RuntimeError):
    pass


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _reject_secrets(value: Any, path: str = "payload") -> None:
    forbidden = {"apikey", "privatekey", "secret", "seedphrase", "mnemonic", "signingmaterial"}
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = str(key).lower().replace("_", "").replace("-", "")
            if normalized in forbidden:
                raise JournalError(f"refusing to journal credential/signing field at {path}.{key}")
            _reject_secrets(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_secrets(child, f"{path}[{index}]")


def _calculate_hash(record_without_hash: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(record_without_hash).encode("utf-8")).hexdigest()


def _decode_and_verify(raw: bytes) -> list[dict[str, Any]]:
    if not raw:
        return []
    if not raw.endswith(b"\n"):
        raise JournalError("journal has an incomplete final line; progression paused")
    events: list[dict[str, Any]] = []
    expected_previous = ZERO_HASH
    for line_number, line in enumerate(raw.splitlines(), start=1):
        if not line:
            raise JournalError(f"journal contains an empty line at {line_number}; progression paused")
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise JournalError(f"journal JSON error on line {line_number}; progression paused") from exc
        if not isinstance(record, dict):
            raise JournalError(f"journal record {line_number} is not an object; progression paused")
        record_hash = record.get("record_hash")
        unsigned = {key: value for key, value in record.items() if key != "record_hash"}
        if record.get("sequence") != line_number:
            raise JournalError(f"journal sequence mismatch on line {line_number}; progression paused")
        if record.get("previous_hash") != expected_previous:
            raise JournalError(f"journal hash link mismatch on line {line_number}; progression paused")
        if not isinstance(record_hash, str) or _calculate_hash(unsigned) != record_hash:
            raise JournalError(f"journal record hash mismatch on line {line_number}; progression paused")
        expected_previous = record_hash
        events.append(record)
    return events


class EventJournal:
    """Append-only JSONL journal with process locking and a verifiable hash chain."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def append(self, event_type: str, payload: dict[str, Any], *, role: str = "RECORDER") -> dict[str, Any]:
        if not event_type.strip():
            raise ValueError("event_type cannot be empty")
        _reject_secrets(payload)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | os.O_APPEND
        fd = os.open(self.path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.lseek(fd, 0, os.SEEK_SET)
            raw_parts = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                raw_parts.append(chunk)
            events = _decode_and_verify(b"".join(raw_parts))
            previous_hash = events[-1]["record_hash"] if events else ZERO_HASH
            record_without_hash = {
                "sequence": len(events) + 1,
                "event_id": str(uuid4()),
                "event_type": event_type,
                "timestamp_utc": utc_now(),
                "role": role,
                "payload": payload,
                "previous_hash": previous_hash,
            }
            record = {
                **record_without_hash,
                "record_hash": _calculate_hash(record_without_hash),
            }
            encoded = (canonical_json(record) + "\n").encode("utf-8")
            view = memoryview(encoded)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise JournalError("journal write returned no bytes; progression paused")
                view = view[written:]
            os.fsync(fd)
            return record
        except JournalError:
            raise
        except OSError as exc:
            raise JournalError(f"journal append failed ({type(exc).__name__}); progression paused") from exc
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def read_events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except OSError as exc:
            raise JournalError(f"journal read failed ({type(exc).__name__}); progression paused") from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            chunks = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            return _decode_and_verify(b"".join(chunks))
        except JournalError:
            raise
        except OSError as exc:
            raise JournalError(f"journal read failed ({type(exc).__name__}); progression paused") from exc
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def verify(self) -> dict[str, Any]:
        events = self.read_events()
        return {
            "ok": True,
            "record_count": len(events),
            "last_sequence": len(events),
            "last_hash": events[-1]["record_hash"] if events else ZERO_HASH,
        }
