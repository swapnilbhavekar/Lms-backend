"""Course catalog models — mirrored by the Course / CourseModule / Lesson interfaces in frontend/src/lib/types.ts."""

from typing import List, Literal, Optional

from pydantic import BaseModel, Field


class Lesson(BaseModel):
    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    duration: str
    type: Literal["Video", "Reading", "Quiz"]


class CourseModule(BaseModel):
    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    lessons: List[Lesson] = []


class CourseSettings(BaseModel):
    """Per-course admin settings (stored on the course document, written only via PUT /courses/{id}/settings)."""
    subcategory: str = ""
    visibility: Literal["Public", "Private", "Invite only"] = "Public"
    prerequisites: List[str] = []
    enrollmentLimit: Optional[int] = Field(default=None, ge=1)
    validityDays: Optional[int] = Field(default=None, ge=1)
    availableUntil: str = Field(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$")


class TrainerRef(BaseModel):
    id: str
    name: str


class CourseTrainersIn(BaseModel):
    trainerIds: List[str] = []


class Course(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    thumbnail: Optional[str] = None
    category: str = Field(min_length=1)
    instructor: str = Field(min_length=1)
    duration: str = Field(min_length=1)
    difficulty: Literal["Beginner", "Intermediate", "Advanced"]
    deliveryMode: Optional[Literal["Pre-recorded", "Live Instructor-led", "Hybrid"]] = None
    students: int = 0
    rating: float = 0
    status: Literal["Draft", "Published", "Archived"]
    completion: int = 0
    gradient: str
    curriculum: List[CourseModule] = []
    # Read-only on POST/PUT (excluded there); managed by /settings and /trainers endpoints.
    settings: Optional[CourseSettings] = None
    trainerIds: Optional[List[str]] = None
    trainers: Optional[List[TrainerRef]] = None
