from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .config import ALLOWED_VOICES


class ChatRequest(BaseModel):
    text: str = Field(default="", max_length=2000)

    @field_validator("text", mode="before")
    @classmethod
    def coerce_text(cls, v):
        if v is None:
            return ""
        return str(v).strip()


class SettingsUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=60)
    prompt: Optional[str] = Field(default=None, max_length=4000)
    voice: Optional[str] = None
    model: Optional[str] = Field(default=None, max_length=120)
    volume: Optional[str] = None
    city: Optional[str] = Field(default=None, max_length=80)

    @field_validator("voice")
    @classmethod
    def validate_voice(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if v not in ALLOWED_VOICES:
            raise ValueError(f"Unsupported voice '{v}'. Allowed: {sorted(ALLOWED_VOICES)}")
        return v

    @field_validator("volume", mode="before")
    @classmethod
    def validate_volume(cls, v) -> Optional[str]:
        if v is None:
            return None
        try:
            lvl = int(float(str(v).strip()))
        except (TypeError, ValueError):
            raise ValueError("Volume must be a number between 0 and 100.")
        lvl = max(0, min(100, lvl))
        return str(lvl)

    @field_validator("name", "prompt", "model", "city", mode="before")
    @classmethod
    def strip_strings(cls, v):
        if v is None:
            return None
        return str(v).strip()


class MemoryCreate(BaseModel):
    fact: str = Field(default="", max_length=500)

    @field_validator("fact", mode="before")
    @classmethod
    def coerce_fact(cls, v):
        if v is None:
            return ""
        return str(v).strip()


class MusicPlayRequest(BaseModel):
    query: str = Field(default="", max_length=300)
    kind: Literal["auto", "song", "radio"] = "auto"

    @field_validator("query", mode="before")
    @classmethod
    def coerce_query(cls, v):
        if v is None:
            return ""
        return str(v).strip()
