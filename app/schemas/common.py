"""Shared schema primitives."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ORMModel(BaseModel):
    """Base for response models that map from ORM objects."""

    model_config = ConfigDict(from_attributes=True)


class BulkDeleteResult(BaseModel):
    """Outcome of a filtered bulk delete (or its preview).

    ``matched``       — primary rows (persons or faces) the filter selects.
    ``deleted``       — primary rows actually removed (0 on a preview / dry run).
    ``faces_affected``— faces removed, or to be removed: equals ``matched`` for a
                        face delete, and the number of cascaded faces for a
                        person delete (``None`` when not computed).
    ``dry_run``       — True when this was a preview that changed nothing.
    """

    matched: int
    deleted: int
    faces_affected: int | None = None
    dry_run: bool


class BoundingBox(BaseModel):
    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1
