from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Column, LargeBinary, Text, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True, max_length=30)
    email: str = Field(index=True, unique=True, max_length=254)
    password_hash: str
    bio: Optional[str] = Field(default=None, max_length=160)
    github_url: Optional[str] = Field(default=None, max_length=300)
    created_at: datetime = Field(default_factory=utcnow)


class Project(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("user_id", "slug", name="uq_project_user_slug"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    slug: str = Field(index=True, max_length=80)
    title: str = Field(default="", max_length=120)
    tagline: str = Field(default="", max_length=200)
    problem_md: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    decisions_md: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    tech_stack: str = Field(default="", max_length=400)
    repo_url: Optional[str] = Field(default=None, max_length=500)
    live_url: Optional[str] = Field(default=None, max_length=500)
    screenshot_url: Optional[str] = Field(default=None, max_length=500)
    stars_count: int = Field(default=0)
    is_published: bool = Field(default=True)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ProjectEvent(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    event_type: str = Field(index=True, max_length=20)  # view | demo_click | repo_click
    created_at: datetime = Field(default_factory=utcnow)


class UploadedImage(SQLModel, table=True):
    """Screenshots uploaded from the editor, stored in the database so they
    survive restarts on hosts with a temporary filesystem (Vercel, Render)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    content_type: str = Field(max_length=40)
    data: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)


class ProjectScreenshot(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    image_url: str = Field(max_length=500)
    alt_text: str = Field(default="", max_length=200)
    position: int = Field(default=0)
