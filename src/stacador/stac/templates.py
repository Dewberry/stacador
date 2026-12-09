"""Text with placeholders, used for the descriptions and titles that collection.csv rows and Item paths describe."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from string import Formatter
from typing import Any


@dataclass(frozen=True)
class Template:
    """A description, title, or path with placeholders.

    `{name}` and `{parent}` are filled from a source path (see `expand`). Any other `{field}` names a property of a
    GeoJSON or vector record, optionally qualified by its layer (see `format`).

    Attributes:
        text: The text as written, placeholders included.

    Raises:
        TypeError: `text` is not a string.
    """

    text: str

    def __post_init__(self) -> None:
        """Require the text to be a string."""
        if not isinstance(self.text, str):
            raise TypeError("Template text must be a string")

    @property
    def fields(self) -> Sequence[str]:
        """Return the names of the placeholders, including `name` and `parent`."""
        try:
            return tuple(field_name for _, field_name, _, _ in Formatter().parse(self.text) if field_name is not None)
        except ValueError as error:
            raise ValueError(f"Invalid feature template {self.text!r}") from error

    def expand(self, source_path: str) -> str:
        """Fill `{name}` (the file name without its extension) and `{parent}` (the folder name) from a source path."""
        source = PurePosixPath(source_path.rstrip("/"))
        name = source.name.rsplit(".", 1)[0] if "." in source.name else source.name
        replacements = {"name": name, "parent": source.parent.name}
        return re.sub(r"\{(name|parent)\}", lambda match: replacements[match.group(1)], self.text)

    def format(self, properties: Mapping[str, Any], *, layer: str | None = None) -> str | None:
        """Fill every field from a record's properties, or return None when a field is empty.

        Raises:
            ValueError: A field is missing from the record, or is qualified by a layer other than `layer`.
        """
        formatter = Formatter()
        output = []
        for literal, field_name, format_spec, conversion in formatter.parse(self.text):
            output.append(literal)
            if field_name is None:
                continue
            if "." in field_name:
                qualifier, field_name = field_name.split(".", 1)
                if layer is None or qualifier != layer:
                    raise ValueError(f"Feature template layer {qualifier!r} does not match {layer!r}")
            if field_name not in properties:
                raise ValueError(f"Feature template references missing field {field_name!r}")
            value = properties[field_name]
            if value is None or value == "":
                return None
            output.append(formatter.format_field(formatter.convert_field(value, conversion), format_spec or ""))
        return "".join(output)
