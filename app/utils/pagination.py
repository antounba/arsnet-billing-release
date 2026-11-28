"""Pagination helper."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Generic, TypeVar

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

T = TypeVar("T")


@dataclass
class Page(Generic[T]):
    items: list[T]
    total: int
    page: int
    per_page: int

    @property
    def pages(self) -> int:
        return max(1, math.ceil(self.total / self.per_page)) if self.per_page else 1

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.pages

    @property
    def start(self) -> int:
        return 0 if self.total == 0 else (self.page - 1) * self.per_page + 1

    @property
    def end(self) -> int:
        return min(self.page * self.per_page, self.total)

    def page_range(self, window: int = 2) -> list[int | None]:
        """Page numbers with None as ellipsis."""
        pages = self.pages
        out: list[int | None] = []
        for p in range(1, pages + 1):
            if p in (1, pages) or abs(p - self.page) <= window:
                out.append(p)
            elif out and out[-1] is not None:
                out.append(None)
        return out


def paginate(db: Session, stmt: Select, page: int, per_page: int) -> Page:
    page = max(1, page)
    per_page = min(max(5, per_page), 100)
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    pages = max(1, math.ceil(total / per_page))
    page = min(page, pages)
    items = list(db.scalars(stmt.limit(per_page).offset((page - 1) * per_page)).unique())
    return Page(items=items, total=total, page=page, per_page=per_page)
