"""Small shared models."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class GuardResult(BaseModel):
    """Outcome of the read-only / deny-list inspection of a statement."""

    allowed: bool
    reason: Optional[str] = None
    offending_token: Optional[str] = None
    matched_pattern: Optional[str] = None
    warnings: list[str] = Field(default_factory=list)


class SqlGuardError(Exception):
    """Raised when a statement fails the guard. Carries the guard verdict."""

    def __init__(self, result: "GuardResult") -> None:
        super().__init__(result.reason or "statement rejected by SQL guard")
        self.result = result
