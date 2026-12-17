"""Phase 7A — lesson completion and per-learner course progress (pairs with frontend types when wired)."""
from typing import List, Optional

from pydantic import BaseModel, Field


class LessonCompleteIn(BaseModel):
    completed: bool = True


class ProgressImportIn(BaseModel):
    """The browser's `completedLessons` list for the signed-in learner (one-time move)."""
    lessonIds: List[str] = Field(default_factory=list, max_length=5000)


class LessonProgressOut(BaseModel):
    lessonId: str
    title: str = ""
    completed: bool = False          # manual completion OR all mapped videos completed
    manualCompleted: bool = False
    videoCompleted: bool = False
    completedAt: Optional[str] = None
    source: Optional[str] = None     # manual | import


class ProgressSummaryOut(BaseModel):
    courseId: str
    courseName: str = ""
    userId: str
    userName: str = ""
    totalLessons: int = 0
    completedLessons: int = 0
    percent: int = 0
    lastActivityAt: Optional[str] = None


class CourseProgressOut(ProgressSummaryOut):
    lessons: List[LessonProgressOut] = Field(default_factory=list)


class ProgressImportOut(BaseModel):
    imported: int = 0
    alreadyImported: bool = False
    courses: List[ProgressSummaryOut] = Field(default_factory=list)
