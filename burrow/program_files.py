"""Places where programs keep what they can make or download again. Burrow only measures them."""

import os
import string
from collections.abc import Callable, Iterator
from enum import StrEnum
from typing import NamedTuple

from . import windows

RECYCLE_BIN = "shell:RecycleBinFolder"
_WORTH_SHOWING = 200 * 10**6
_INSTALLERS = (".exe", ".msi", ".msix", ".iso")


class ProgramFiles(StrEnum):
    """The page has a name for each of them."""

    RECYCLE_BIN = "recycle-bin"
    TEMPORARY = "temporary"
    INSTALLERS = "installers"
    PACKAGES = "packages"
    BROWSER = "browser"
    GRAPHICS = "graphics"
    ENGINE = "engine"
    UPDATES = "updates"
    CRASHES = "crashes"
    MODELS = "models"


_PLACES = (
    (ProgramFiles.TEMPORARY, "$TEMP"),
    (ProgramFiles.TEMPORARY, r"$WINDIR\Temp"),
    (ProgramFiles.PACKAGES, r"$LOCALAPPDATA\pip\cache"),
    (ProgramFiles.PACKAGES, r"$LOCALAPPDATA\uv\cache"),
    (ProgramFiles.PACKAGES, r"$LOCALAPPDATA\npm-cache"),
    (ProgramFiles.PACKAGES, r"$LOCALAPPDATA\Yarn\Cache"),
    (ProgramFiles.PACKAGES, r"$USERPROFILE\.nuget\packages"),
    (ProgramFiles.PACKAGES, r"$USERPROFILE\.gradle\caches"),
    (ProgramFiles.PACKAGES, r"$USERPROFILE\.cargo\registry"),
    (ProgramFiles.BROWSER, r"$LOCALAPPDATA\Google\Chrome\User Data\Default\Cache"),
    (ProgramFiles.BROWSER, r"$LOCALAPPDATA\Microsoft\Edge\User Data\Default\Cache"),
    (ProgramFiles.BROWSER, r"$LOCALAPPDATA\Mozilla\Firefox\Profiles"),
    (ProgramFiles.GRAPHICS, r"$LOCALAPPDATA\NVIDIA\DXCache"),
    (ProgramFiles.GRAPHICS, r"$LOCALAPPDATA\AMD\DxCache"),
    (ProgramFiles.GRAPHICS, r"$LOCALAPPDATA\D3DSCache"),
    (ProgramFiles.ENGINE, r"$LOCALAPPDATA\UnrealEngine\Common\DerivedDataCache"),
    (ProgramFiles.ENGINE, r"$LOCALAPPDATA\Unity\cache"),
    (ProgramFiles.UPDATES, r"$WINDIR\SoftwareDistribution\Download"),
    (ProgramFiles.CRASHES, r"$LOCALAPPDATA\CrashDumps"),
    (ProgramFiles.MODELS, r"$USERPROFILE\.cache\huggingface"),
    (ProgramFiles.MODELS, r"$USERPROFILE\.ollama\models"),
)


class Place(NamedTuple):
    kind: ProgramFiles
    folder: str
    size: int


def find_program_files(letter: str, should_stop: Callable[[], bool]) -> Iterator[Place]:
    """The places on this disk that hold enough to be worth a look."""
    found = [Place(ProgramFiles.RECYCLE_BIN, RECYCLE_BIN, windows.recycle_bin_size(letter))]
    downloads = _expand(r"$USERPROFILE\Downloads")
    if downloads[:1].upper() == letter:
        size = _size_below(downloads, should_stop, _INSTALLERS)
        found.append(Place(ProgramFiles.INSTALLERS, downloads, size))
    for kind, template in _PLACES:
        folder = _expand(template)
        if folder[:1].upper() == letter:
            found.append(Place(kind, folder, _size_below(folder, should_stop)))
    return (place for place in found if place.size >= _WORTH_SHOWING)


def _expand(template: str) -> str:
    """Empty if Windows does not know the folder."""
    try:
        return os.path.realpath(string.Template(template).substitute(os.environ))
    except KeyError:
        return ""


def _size_below(
    folder: str, should_stop: Callable[[], bool], endings: tuple[str, ...] = ("",)
) -> int:
    size = 0
    waiting = [folder]
    while waiting and not should_stop():
        try:
            with os.scandir(waiting.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if not entry.is_junction():
                            waiting.append(entry.path)
                    elif entry.name.lower().endswith(endings):
                        size += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue  # What cannot be read cannot be shown either.
    return size
