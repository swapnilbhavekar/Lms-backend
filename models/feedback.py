"""Feedback & Surveys (mirror: FeedbackForm / FeedbackResponse in frontend/src/components/feedback/feedbackData.ts)."""
from typing import Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

Answer = Union[int, float, str, List[str]]


class FeedbackQuestion(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=60)
    text: str = Field(min_length=1, max_length=1000)
    type: Literal["rating", "single", "multiple", "text", "yesno"]
    required: bool = False
    options: List[str] = Field(default_factory=list, max_length=50)
    metric: Literal["", "overall", "content", "experience", "difficulty", "teaching", "communication", "knowledge"] = ""


class FeedbackFormIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: Optional[str] = Field(default=None, max_length=60)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    category: Literal["Course", "Trainer"]
    active: bool = True
    courseIds: List[str] = Field(default_factory=list, max_length=1000)
    trainerNames: List[str] = Field(default_factory=list, max_length=500)
    availableFrom: str = Field(default="", max_length=10)
    availableUntil: str = Field(default="", max_length=10)
    questions: List[FeedbackQuestion] = Field(min_length=1, max_length=100)


class FeedbackFormOut(FeedbackFormIn):
    id: str
    updatedAt: str = ""


class FeedbackResponseIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: Optional[str] = Field(default=None, max_length=60)
    formId: str = Field(min_length=1, max_length=60)
    courseId: str = Field(min_length=1, max_length=80)
    trainerName: str = Field(default="", max_length=160)
    answers: Dict[str, Answer] = Field(default_factory=dict)


class FeedbackResponseOut(BaseModel):
    id: str
    formId: str
    formTitle: str
    category: Literal["Course", "Trainer"]
    userId: str
    courseId: str
    trainerName: str = ""
    trainerId: str = ""  # trainer profile id (server-derived; "" on older responses)
    answers: Dict[str, Answer] = Field(default_factory=dict)
    submittedAt: str
    updatedAt: Optional[str] = None
    hidden: bool = False


class AnswersIn(BaseModel):
    answers: Dict[str, Answer] = Field(default_factory=dict)


class HiddenIn(BaseModel):
    hidden: bool


class TrainerScore(BaseModel):
    avg: Optional[float] = None
    count: int = 0


class FeedbackImportIn(BaseModel):
    forms: List[FeedbackFormOut] = Field(default_factory=list, max_length=200)
    responses: List[FeedbackResponseOut] = Field(default_factory=list, max_length=20000)
