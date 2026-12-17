"""Trainer profiles (mirror: TrainerProfile in frontend/src/lib/trainerProfiles.ts)."""
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class TimeSlot(BaseModel):
    day: int = Field(ge=0, le=6)
    start: str = Field(pattern=r"^\d{2}:\d{2}$")
    end: str = Field(pattern=r"^\d{2}:\d{2}$")


class TrainerProfileIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    userId: str = Field(default="", max_length=80)
    name: str = Field(min_length=1, max_length=160)
    email: str = Field(default="", max_length=200)
    phone: str = Field(default="", max_length=40)
    photo: Optional[str] = Field(default=None, max_length=2_000_000)  # data URL
    summary: str = Field(default="", max_length=4000)
    qualifications: str = Field(default="", max_length=4000)
    expertise: List[str] = Field(default_factory=list, max_length=50)
    skills: List[str] = Field(default_factory=list, max_length=100)
    experienceYears: Optional[float] = Field(default=None, ge=0, le=80)
    availability: Literal["Available", "Unavailable"] = "Available"
    status: Literal["Active", "Inactive"] = "Active"
    weeklyDays: List[int] = Field(default_factory=list, max_length=7)
    slots: List[TimeSlot] = Field(default_factory=list, max_length=100)


class TrainerProfileOut(TrainerProfileIn):
    id: str
    updatedAt: str = ""


class TrainerImportIn(BaseModel):
    profiles: List[TrainerProfileOut] = Field(default_factory=list, max_length=500)


class TrainerSelfIn(BaseModel):
    """Fields a trainer may change on their own profile (PUT /api/trainer-profiles/me). Name, email, phone (account
    contact details), availability/status flags, links and course assignments stay admin-managed."""
    model_config = ConfigDict(extra="ignore")
    photo: Optional[str] = Field(default=None, max_length=2_000_000)
    summary: str = Field(default="", max_length=4000)
    qualifications: str = Field(default="", max_length=4000)
    expertise: List[str] = Field(default_factory=list, max_length=50)
    skills: List[str] = Field(default_factory=list, max_length=100)
    experienceYears: Optional[float] = Field(default=None, ge=0, le=80)
    weeklyDays: List[int] = Field(default_factory=list, max_length=7)
    slots: List[TimeSlot] = Field(default_factory=list, max_length=100)
