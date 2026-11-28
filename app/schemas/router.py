"""Validation schemas for MikroTik routers."""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class RouterForm(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    host: str = Field(min_length=2, max_length=120)
    api_port: int = Field(default=8728, ge=1, le=65535)
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(default="", max_length=256)
    use_ssl: bool = False
    location: str | None = Field(default=None, max_length=200)
    is_active: bool = True
    is_default: bool = False

    @field_validator("use_ssl", "is_active", "is_default", mode="before")
    @classmethod
    def _parse_bool(cls, v):
        if isinstance(v, bool):
            return v
        return str(v or "").strip().lower() in {"1", "true", "yes", "on"}

    @field_validator("location", mode="before")
    @classmethod
    def _empty_none(cls, v):
        return None if v in ("", None) else str(v).strip()
