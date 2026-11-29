"""Validation schemas for MikroTik routers."""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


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

    @model_validator(mode="after")
    def _split_host_port(self):
        h = (self.host or "").strip()
        # Automatically split "id20.tunnel.my.id:14068" into host + api_port
        if h and not h.startswith("sim://") and ":" in h and h.count(":") == 1:
            part_host, part_port = h.rsplit(":", 1)
            if part_host and part_port.isdigit():
                p = int(part_port)
                if 1 <= p <= 65535:
                    self.host = part_host.strip()
                    self.api_port = p
        else:
            self.host = h
        return self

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
