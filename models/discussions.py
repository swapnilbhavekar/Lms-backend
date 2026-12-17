"""Course discussions (mirror: Discussion / DiscussionReply in frontend/src/components/forum/forumData.ts)."""
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

ForumRole = Literal["Admin", "Trainer", "Learner"]


class DiscussionEvent(BaseModel):
    at: str = Field(max_length=40)
    byId: str = Field(default="", max_length=80)
    byName: str = Field(default="", max_length=160)
    byRole: ForumRole = "Learner"
    action: str = Field(max_length=700)


class Discussion(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=60)
    courseId: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=20000)
    authorId: str = ""
    authorName: str = ""
    authorRole: ForumRole = "Learner"
    createdAt: str = ""
    editedAt: Optional[str] = None
    status: Literal["Open", "Resolved", "Closed"] = "Open"
    pinned: bool = False
    moderated: Optional[str] = Field(default=None, max_length=500)
    history: List[DiscussionEvent] = Field(default_factory=list, max_length=1000)


class DiscussionReply(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=60)
    discussionId: str = Field(min_length=1, max_length=60)
    authorId: str = ""
    authorName: str = ""
    authorRole: ForumRole = "Learner"
    body: str = Field(min_length=1, max_length=20000)
    createdAt: str = ""
    editedAt: Optional[str] = None
    moderated: Optional[str] = Field(default=None, max_length=500)


class ForumOut(BaseModel):
    discussions: List[Discussion] = Field(default_factory=list)
    replies: List[DiscussionReply] = Field(default_factory=list)
