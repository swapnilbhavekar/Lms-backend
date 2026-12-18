"""Learning content + video models — mirrored by CModule/Chapter/CLesson/Resource (pages/ContentManagement.tsx),
VideoItem (lib/types.ts) and StoredFile (lib/files.ts)."""
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Visibility = Literal["Visible", "Enrolled only", "Hidden"]
PublishState = Literal["Draft", "Published", "Scheduled"]


class Resource(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=64)
    type: Literal["Video", "PDF", "Presentation", "Download", "Link"]
    title: str = Field(min_length=1, max_length=300)
    url: str = Field(min_length=1, max_length=2000)
    fileId: Optional[str] = None
    fileSize: Optional[int] = None


class LessonSnapshot(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str
    topics: List[str] = []
    resources: List[Resource] = []


class ContentVersion(BaseModel):
    model_config = ConfigDict(extra="ignore")
    version: int
    note: str = ""
    savedAt: str
    snapshot: LessonSnapshot


class CLesson(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=300)
    topics: List[str] = []
    resources: List[Resource] = []
    visibility: Visibility = "Visible"
    publish: PublishState = "Draft"
    publishAt: Optional[str] = None
    prerequisiteIds: List[str] = []
    completion: int = 0
    version: int = 1
    versions: List[ContentVersion] = []


class Chapter(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=300)
    lessons: List[CLesson] = []


class CModule(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=300)
    visibility: Visibility = "Visible"
    publish: PublishState = "Draft"
    chapters: List[Chapter] = []


class ContentTree(BaseModel):
    courseId: str
    initialized: bool
    revision: int = 0
    canManage: bool = False
    modules: List[CModule] = []


class TitleIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)


class ModulePatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=300)
    visibility: Optional[Visibility] = None
    publish: Optional[PublishState] = None


class LessonPublishIn(BaseModel):
    """Status-only change for one lesson (no new content version)."""
    publish: Literal["Published", "Draft"]


class LessonSave(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    topics: List[str] = []
    resources: List[Resource] = []
    visibility: Visibility = "Visible"
    publish: PublishState = "Draft"
    publishAt: Optional[str] = None
    prerequisiteIds: List[str] = []
    note: str = ""


class MoveIn(BaseModel):
    kind: Literal["module", "chapter", "lesson"]
    id: str
    delta: Literal[-1, 1]


class RestoreIn(BaseModel):
    version: int


class StoredFile(BaseModel):
    id: str
    name: str
    size: int
    contentType: str
    courseId: str
    url: str


class VideoIn(BaseModel):
    """Admin-editable video metadata (progress is per learner, see VideoProgressIn)."""
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    category: str = ""
    courseId: str = Field(min_length=1)
    lessonId: Optional[str] = None
    sourceType: Literal["Upload", "Stream"]
    src: str = ""
    fileId: Optional[str] = None
    fileName: Optional[str] = None
    fileSize: Optional[int] = None
    provider: str = ""
    qualities: List[str] = []
    access: Literal["All enrolled", "Roles", "Groups"] = "All enrolled"
    accessRoles: List[str] = []
    accessGroups: List[str] = []
    availableFrom: Optional[str] = None
    availableUntil: Optional[str] = None
    durationSec: int = 0


class VideoOut(VideoIn):
    id: str
    status: Literal["Uploading", "Processing", "Ready"] = "Ready"
    uploadProgress: int = 100
    # The signed-in user's own progress (merged from video_progress).
    progressSec: int = 0
    completed: bool = False
    lastWatchedAt: Optional[str] = None
    completedAt: Optional[str] = None  # first incomplete → completed transition (not backfilled for older completions)


class VideoImportItem(VideoOut):
    id: str = Field(min_length=1, max_length=64)


class VideoProgressIn(BaseModel):
    progressSec: float = Field(ge=0)
    durationSec: float = Field(ge=0)
    completed: bool = False
