"""Validation of the names sent to the rename endpoints (as the official app)."""

from __future__ import annotations

from typing import Final

MAX_NAME_LENGTH: Final = 50
"""Longest name the official app accepts (it checks this for zones)."""


class InvalidNameError(ValueError):
    """A name that must not be sent; ``code`` is the translation key."""

    def __init__(self, code: str) -> None:
        """Store the translation key of the problem."""
        super().__init__(code)
        self.code = code


def clean_name(value: object) -> str:
    """Return the trimmed name, or raise ``InvalidNameError``.

    The name must be text, not empty after trimming and at most
    :data:`MAX_NAME_LENGTH` characters long.
    """
    if not isinstance(value, str):
        raise InvalidNameError("rename_name_empty")
    name = value.strip()
    if not name:
        raise InvalidNameError("rename_name_empty")
    if len(name) > MAX_NAME_LENGTH:
        raise InvalidNameError("rename_name_too_long")
    return name
