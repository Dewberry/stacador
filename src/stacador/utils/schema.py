"""Shared pieces for checking parsed JSON documents and YAML configs."""

import json
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError


def json_object(content: bytes | str, source: object) -> dict[str, Any]:
    """Parse a JSON object, or raise a ValueError that names its source."""
    try:
        document = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Invalid JSON in {source}: {error}") from error
    if not isinstance(document, dict):
        raise ValueError(f"{source} must hold a JSON object")
    return document


class StrictModel(BaseModel):
    """A config model that refuses unknown keys and never converts types, so `1` is not `"1"` and `"false"` is not False."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


NonBlank = Annotated[str, AfterValidator(_nonblank)]


def validated[M: BaseModel](model: type[M], document: object, source: object) -> M:
    """Return the document as `model`, or raise one ValueError that lists every problem by key path."""
    try:
        return model.model_validate(document)
    except ValidationError as error:
        problems = [
            f"  {'.'.join(str(part) for part in problem['loc']) or '(top level)'}: {problem['msg']}"
            for problem in error.errors(include_url=False)
        ]
        raise ValueError(f"Invalid configuration in {source}:\n" + "\n".join(problems)) from None
