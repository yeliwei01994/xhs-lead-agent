"""Frozen data contracts shared across vision, filtering, storage, outreach, and dashboard."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

DemandType = Literal["token_compute", "video_compute", "both", "none"]
IntentLevel = Literal["high", "medium", "low", "none"]
OutreachChannel = Literal["comment", "dm"]
OutreachStatus = Literal["pending", "dry_run", "sent", "skipped", "failed", "paused_risk"]


@dataclass
class OCRBlock:
    text: str
    x: float
    y: float
    w: float
    h: float
    confidence: float = 1.0

    def center(self) -> tuple[int, int]:
        return (int(round(self.x + self.w / 2.0)), int(round(self.y + self.h / 2.0)))


@dataclass
class CommentItem:
    comment_id: str
    author: str
    content: str
    time_text: str = ""


@dataclass
class NoteItem:
    note_id: str
    title: str
    body: str
    author: str
    source_section: str
    note_url: str = ""
    screenshot_path: str = ""
    comments: list[CommentItem] = field(default_factory=list)
    captured_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LeadResult:
    note_id: str
    is_target: bool
    demand_type: DemandType
    intent_level: IntentLevel
    reason: str
    pain_points: list[str]
    target_users: list[str]
    suggested_comment: str
    suggested_dm: str
    tokens_used: int = 0
    model_used: str = ""
    source_section: str = ""
    note_title: str = ""
    note_url: str = ""
    screenshot_path: str = ""
    matched_comment: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BudgetState:
    max_tokens: int
    max_fallback_calls: int
    tokens_used: int = 0
    fallback_calls: int = 0
    api_calls: int = 0
    tripped: bool = False
    trip_reason: str = ""

    def can_spend_tokens(self, estimated_tokens: int = 0) -> bool:
        if self.tripped:
            return False
        return (self.tokens_used + max(0, estimated_tokens)) <= self.max_tokens

    def can_use_fallback(self) -> bool:
        if self.tripped:
            return False
        return self.fallback_calls < self.max_fallback_calls

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ActionRecord:
    action_id: str
    note_id: str
    target_user: str
    channel: OutreachChannel
    message: str
    status: OutreachStatus
    detail: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class RiskPauseError(RuntimeError):
    """Raised when a captcha, login prompt, or risk-control popup is detected."""

    def __init__(self, reason: str, matched_keyword: str = "", screenshot_path: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.matched_keyword = matched_keyword
        self.screenshot_path = screenshot_path
