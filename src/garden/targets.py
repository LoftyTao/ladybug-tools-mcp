"""Shared validation for building model and object references."""

from __future__ import annotations

from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, model_validator

Identifier = Annotated[StrictStr, Field(min_length=1, pattern=r"\S")]


class _Target(BaseModel):
    model_config = ConfigDict(extra="allow")

    @classmethod
    def matches(cls, value: Any) -> bool:
        try:
            cls.model_validate(value)
        except ValidationError:
            return False
        return isinstance(value, dict)

    @classmethod
    def parse(cls, value: Any, message: str) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError(message)
        try:
            return cls.model_validate(value).model_dump()
        except ValidationError as exc:
            raise ValueError(f"{message} {exc.errors(include_input=False)[0]['msg']}") from exc

    @model_validator(mode="after")
    def _check_metadata(self) -> Self:
        for key in ("garden_id", "path"):
            if key in self.model_fields_set:
                value = getattr(self, key)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{key} must be a non-empty string.")
        return self


class ModelTarget(_Target):
    """A domain-specific model ID. Optional aliases must agree with its identity."""

    target_type: str
    id: Identifier

    @model_validator(mode="after")
    def _check_aliases(self) -> Self:
        domain = self.target_type.removesuffix("_model")
        if getattr(self, "domain", domain) != domain or getattr(self, "model_identifier", self.id) != self.id:
            raise ValueError("Model domain or model_identifier conflicts with target_type or id.")
        return self

    @classmethod
    def normalize(cls, value: Any, domain: str) -> dict[str, Any]:
        target = cls.parse(value, f"{domain.title()} model target requires target_type '{domain}_model' and an id.")
        return {**target, "domain": domain, "model_identifier": target["id"]}


class ObjectTarget(_Target):
    """An object is identified within a specific building model."""

    model_identifier: Identifier
    object_type: Identifier
    object_identifier: Identifier

    @model_validator(mode="after")
    def _check_aliases(self) -> Self:
        if getattr(self, "identifier", self.object_identifier) != self.object_identifier:
            raise ValueError("identifier conflicts with object_identifier.")
        if not isinstance(getattr(self, "parent", {}), dict):
            raise ValueError("parent must be a dictionary.")
        return self


def object_summary(target: dict[str, Any], object_dict: dict[str, Any]) -> dict[str, Any]:
    """Report the object's native type, identity and reusable reference."""
    return {
        "target": target,
        "identifier": object_dict.get("identifier"),
        "display_name": object_dict.get("display_name"),
        "type": object_dict.get("type"),
    }
