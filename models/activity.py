"""Learner's own activity events (mirror: frontend/src/lib/learner.tsx LearnerActivityEvent)."""
from typing import Literal

from pydantic import BaseModel


class LearnerActivityEventOut(BaseModel):
    kind: Literal["lesson_reopened", "video_completed"]
    courseId: str
    itemId: str  # lesson id or video id
    title: str
    at: str
