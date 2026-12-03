"""Append/rewrite queue log for HARO state payloads."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .replay_client import StatePayload


class QueueLog:
    """Persist queued state payloads to a JSONL file."""

    def __init__(self, hass: Any, entry_id: str) -> None:
        self.hass = hass
        self.path = Path(hass.config.path(".storage", f"haro_queue.{entry_id}.jsonl"))

    async def async_load(self) -> list[StatePayload]:
        """Load queued payloads from disk."""
        return await self.hass.async_add_executor_job(self._load)

    async def async_append(self, payloads: Iterable[StatePayload]) -> None:
        """Append payloads to the log."""
        rows = list(payloads)
        if not rows:
            return
        await self.hass.async_add_executor_job(self._append, rows)

    async def async_rewrite(self, payloads: Iterable[StatePayload]) -> None:
        """Atomically rewrite the log with payloads."""
        await self.hass.async_add_executor_job(self._rewrite, list(payloads))

    async def async_truncate(self) -> None:
        """Clear the log while keeping the file path valid."""
        await self.hass.async_add_executor_job(self._truncate)

    async def async_remove(self) -> None:
        """Remove the log file if present."""
        await self.hass.async_add_executor_job(self._remove)

    def _load(self) -> list[StatePayload]:
        if not self.path.exists():
            return []
        payloads: list[StatePayload] = []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        for line_number, line in enumerate(lines, start=1):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                if line_number == len(lines):
                    break
                raise
            if isinstance(value, dict):
                payloads.append(value)
        return payloads

    def _append(self, payloads: list[StatePayload]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as file:
            for payload in payloads:
                file.write(json.dumps(payload, separators=(",", ":")))
                file.write("\n")
            file.flush()
            os.fsync(file.fileno())

    def _rewrite(self, payloads: list[StatePayload]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_suffix(f"{self.path.suffix}.tmp")
        with temp_path.open("w", encoding="utf-8") as file:
            for payload in payloads:
                file.write(json.dumps(payload, separators=(",", ":")))
                file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temp_path.replace(self.path)

    def _truncate(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8") as file:
            file.flush()
            os.fsync(file.fileno())

    def _remove(self) -> None:
        self.path.unlink(missing_ok=True)


class OverflowLog:
    """Disk spill for state payloads that don't fit in the in-memory queue.

    Lines are appended at the tail and read from the head. The read offset is kept in
    memory only, so after a restart the file is read again from the start; Replay
    ignores the duplicate states that causes.
    """

    def __init__(self, hass: Any, entry_id: str) -> None:
        self.hass = hass
        self.path = Path(hass.config.path(".storage", f"haro_overflow.{entry_id}.jsonl"))
        self._offset = 0
        self.pending_count = 0
        self.pending_bytes = 0

    async def async_load(self) -> None:
        """Count payloads left on disk by a previous run."""
        await self.hass.async_add_executor_job(self._load)

    async def async_append(self, lines: list[str]) -> None:
        """Append already-serialized payload lines."""
        if lines:
            await self.hass.async_add_executor_job(self._append, lines)

    async def async_read(self, limit: int) -> list[StatePayload]:
        """Return up to ``limit`` of the oldest payloads, removing them from the spill."""
        return await self.hass.async_add_executor_job(self._read, limit)

    async def async_remove(self) -> None:
        """Remove the spill file if present."""
        await self.hass.async_add_executor_job(self._remove)

    def _load(self) -> None:
        self._offset = 0
        self.pending_count = 0
        self.pending_bytes = 0
        if not self.path.exists():
            return
        with self.path.open("rb") as file:
            for line in file:
                if line.endswith(b"\n"):
                    self.pending_count += 1
                    self.pending_bytes += len(line)

    def _append(self, lines: list[str]) -> None:
        data = "".join(f"{line}\n" for line in lines).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        self.pending_count += len(lines)
        self.pending_bytes += len(data)

    def _read(self, limit: int) -> list[StatePayload]:
        payloads: list[StatePayload] = []
        if not self.path.exists():
            self._reset()
            return payloads
        with self.path.open("rb") as file:
            file.seek(self._offset)
            while len(payloads) < limit:
                line = file.readline()
                if not line.endswith(b"\n"):
                    # EOF, or a line torn by a crash mid-write.
                    break
                self._offset += len(line)
                self.pending_count -= 1
                self.pending_bytes -= len(line)
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    payloads.append(value)
            exhausted = not file.readline().endswith(b"\n")
        if exhausted:
            self._truncate()
        return payloads

    def _truncate(self) -> None:
        with self.path.open("wb") as file:
            file.flush()
            os.fsync(file.fileno())
        self._reset()

    def _reset(self) -> None:
        self._offset = 0
        self.pending_count = 0
        self.pending_bytes = 0

    def _remove(self) -> None:
        self.path.unlink(missing_ok=True)
        self._reset()
