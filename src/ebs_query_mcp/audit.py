"""Append-only JSONL audit log of every tool invocation.

One JSON object per line, opened in append mode for each write so that several
processes (or an editor tailing the file) never see a half-written record.

Auditing must never break a query: every failure path here degrades to a
``logging`` warning and returns normally.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

__all__ = ["AuditLogger", "utc_now_iso"]


def utc_now_iso() -> str:
    """Current UTC time as ISO-8601 with a trailing ``Z`` (no offset suffix)."""
    return (
        datetime.now(timezone.utc)
        .replace(tzinfo=None)
        .isoformat(timespec="milliseconds")
        + "Z"
    )


class AuditLogger:
    """Writes one JSON line per tool call to ``path``.

    Args:
        path: destination file; parent directories are created on demand.
        enabled: when ``False`` every :meth:`log` call is a no-op.
        log_row_data: when ``False`` (the default) the ``rows`` payload is never
            written — only SQL, counts and timings. Turn it on knowingly: it
            puts business data on disk.
    """

    def __init__(
        self,
        path: Path,
        *,
        enabled: bool = True,
        log_row_data: bool = False,
    ) -> None:
        self.path = Path(path)
        self.enabled = bool(enabled)
        self.log_row_data = bool(log_row_data)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ write

    def log(
        self,
        *,
        tool: str,
        datasource: Optional[str] = None,
        sql: Optional[str] = None,
        status: str,
        row_count: Optional[int] = None,
        elapsed_ms: Optional[int] = None,
        ora_code: Optional[str] = None,
        backend: Optional[str] = None,
        extra: Optional[dict[str, Any]] = None,
        rows: Optional[list] = None,
    ) -> None:
        """Append one audit record. Never raises."""
        if not self.enabled:
            return

        record: dict[str, Any] = {
            "ts": utc_now_iso(),
            "tool": tool,
            "datasource": datasource,
            "backend": backend,
            "sql": sql,
            "status": status,
            "row_count": row_count,
            "elapsed_ms": elapsed_ms,
            "ora_code": ora_code,
        }
        if extra:
            for key, value in extra.items():
                if key not in record:
                    record[key] = value
                else:
                    record[f"extra_{key}"] = value
        if self.log_row_data and rows is not None:
            record["rows"] = rows

        try:
            line = json.dumps(record, ensure_ascii=False, default=str)
        except Exception as exc:  # pragma: no cover - default=str makes this rare
            logger.warning("Audit record could not be serialised (%s); skipped.", exc)
            return

        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
        except Exception as exc:
            logger.warning(
                "Audit write to '%s' failed (%s); continuing without auditing. "
                "Check audit.path in config.yaml and the directory permissions.",
                self.path,
                exc,
            )

    # ------------------------------------------------------------------- read

    def read_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return the last ``limit`` records, oldest first. Never raises."""
        if limit <= 0:
            return []
        try:
            if not self.path.exists():
                return []
            with self.path.open("r", encoding="utf-8") as fh:
                lines = fh.readlines()
        except Exception as exc:
            logger.warning("Audit read from '%s' failed (%s).", self.path, exc)
            return []

        records: list[dict[str, Any]] = []
        for raw in lines[-limit * 2 :] if limit else lines:
            text = raw.strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                logger.warning("Skipping malformed audit line in '%s'.", self.path)
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
        return records[-limit:]
