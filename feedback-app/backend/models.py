"""Pydantic models for the feedback loop application."""

from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel


class FeedbackItem(BaseModel):
    category: Literal[
        "name_corruption",
        "period_label",
        "missing_table",
        "quote_integrity",
        "other",
    ]
    description: str
    company: Optional[str] = None
    corrupted_value: Optional[str] = None
    correct_value: Optional[str] = None


class FeedbackSubmission(BaseModel):
    items: List[FeedbackItem]
    report_zip: Optional[str] = None


class FixJob(BaseModel):
    id: str
    status: Literal[
        "pending", "running", "completed", "failed", "approved", "rejected"
    ]
    feedback: FeedbackSubmission
    diff: Optional[str] = None
    claude_output: Optional[str] = None
    error: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None
