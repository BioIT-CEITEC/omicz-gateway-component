from datetime import datetime
from typing import Literal
from uuid import UUID
import re
from pydantic import BaseModel, Field, model_validator

def generate_slug(name: str) -> str:
    slug = name.lower().strip()
    slug = re.sub(r'[^\w\s-]', '', slug)
    slug = re.sub(r'[\s_]+', '-', slug)
    slug = re.sub(r'-+', '-', slug)
    return slug


# The slug is the instrument's folder in S3: <prefix><slug>/<run>/... Case is kept (AVITI stays AVITI).
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def check_slug(slug: str | None) -> str | None:
    if slug is None:
        return None
    slug = slug.strip()
    if not slug:
        return None
    if len(slug) > 100 or not _SLUG_RE.match(slug):
        raise ValueError("S3 folder: use letters, digits, - and _ only (no spaces or /)")
    return slug


class SequencerCreate(BaseModel):
    name: str = Field(..., min_length=3, max_length=100, examples=["My Sequencer"])
    slug: str | None = Field(default=None, examples=["my-sequencer"])
    location: str = Field(..., examples=["Studio A"])
    author_id:  int | None  = None
    type_uuid:  UUID | None = None
    status: str = Field(default="active", examples=["active"])
    sent_to_tre: Literal["auto", "manual"] = "manual"
    exclusions: list[str] = []
    run_depth: Literal[1, 2] = 1

    @model_validator(mode="after")
    def set_slug(self) -> "SequencerCreate":
        self.slug = check_slug(self.slug) or generate_slug(self.name)
        return self


class SequencerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=3, max_length=100, examples=["My Sequencer"])
    slug: str | None = Field(default=None, examples=["my-sequencer"])
    location: str | None = Field(default=None, examples=["Studio A"])
    author_id:  int | None  = None
    type_uuid:  UUID | None = None
    status: str | None = Field(default=None, examples=["active"])
    sent_to_tre: Literal["auto", "manual"] | None = None
    exclusions: list[str] | None = None
    run_depth: Literal[1, 2] | None = None

    @model_validator(mode="after")
    def clean_slug(self) -> "SequencerUpdate":
        # A rename keeps the S3 folder: only an explicit slug changes it.
        self.slug = check_slug(self.slug)
        return self


class ShowSequencer(BaseModel):
    id: int
    uuid: UUID
    name: str
    slug: str
    location: str
    author_id:  int | None
    type_uuid:  UUID | None
    status: str
    sent_to_tre: str
    exclusions: list[str] | None = None
    run_depth: int = 1
    has_runs: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True
