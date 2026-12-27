"""Text for the user. The page translates it, so numbers and names travel separately.

A placeholder can say how its value is shown: ``{free:size}`` is a number of bytes and
``{count:file|files}`` is a number followed by the fitting word.
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Message:
    text: str
    params: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"text": self.text, "params": self.params}


def message(text: str, **params: Any) -> Message:
    return Message(text, params)


class BurrowError(Exception):
    """Something the user has to know about, in words meant for them."""

    def __init__(self, text: str, **params: Any) -> None:
        super().__init__(text)
        self.message = Message(text, params)


class MissingError(Exception):
    """The object is not in the cloud."""


class DamagedError(Exception):
    """The object is there, but its content is not what it must be."""
