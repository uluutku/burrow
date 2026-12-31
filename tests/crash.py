"""Runs in a process of its own: Burrow makes a video smaller and dies at a chosen moment.

A crash that is only acted out would still clean up behind itself.
"""

import os
import sys
from collections.abc import Callable
from typing import Any

from burrow.jobs import shrink, upload
from burrow.shrink_plan import fingerprint

from .lab import PASSWORD, Lab

CRASHED = 77


def die(*_: Any, **__: Any) -> Any:
    os._exit(CRASHED)


def _after(function: Callable[..., Any]) -> Callable[..., Any]:
    return lambda *arguments, **options: die(function(*arguments, **options))


def _die_while_encoding(lab: Lab) -> None:
    def encode(_: str, target: str, on_progress: Any) -> bool:  # noqa: ARG001
        with open(target, "wb") as file:
            file.write(b"half")
        return die()

    lab.vault.encoder.make_smaller = encode  # type: ignore[method-assign]


def _die_in_the_middle_of_the_copy(_: Lab) -> None:
    shrink.os = _Patched(os, fsync=die)  # type: ignore[assignment]


def _die_before_the_replacement(_: Lab) -> None:
    shrink.os = _Patched(os, replace=die)  # type: ignore[assignment]


def _die_after_the_replacement(_: Lab) -> None:
    shrink.os = _Patched(os, replace=_after(os.replace))  # type: ignore[assignment]


def _die_before_the_new_version_counts(_: Lab) -> None:
    upload.Uploader._confirm_group = die  # type: ignore[method-assign]


class _Patched:
    """A module with some of its functions replaced, for one other module only."""

    def __init__(self, module: Any, **replaced: Any) -> None:
        self.__dict__.update(module.__dict__, **replaced)


MOMENTS = {
    "encoding": _die_while_encoding,
    "copying": _die_in_the_middle_of_the_copy,
    "before replacing": _die_before_the_replacement,
    "after replacing": _die_after_the_replacement,
}
MOMENTS_OF_THE_UPLOAD = {"uploading": _die_before_the_new_version_counts}


def main(root: str, other_disk: str, moment: str, file: str, *options: str) -> None:
    lab = Lab(root, other_disk)
    shrink.temporary_folder = lab.temporary_folder
    lab.app.unlock(PASSWORD)
    lab.wait()
    (MOMENTS | MOMENTS_OF_THE_UPLOAD)[moment](lab)
    lab.vault.make_smaller({file: fingerprint(file)}, originals_first="originals first" in options)
    lab.wait()


if __name__ == "__main__":
    main(*sys.argv[1:])
