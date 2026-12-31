r"""Paths in the vault look like restic writes them: ``D:\films\a.mp4`` is ``/D/films/a.mp4``."""

import os
import re
from collections import Counter
from collections.abc import Collection, Iterable

VIDEO_EXTENSIONS = (
    *(".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".wmv", ".ts", ".m2ts", ".mts"),
    *(".mpg", ".mpeg", ".flv", ".3gp", ".vob"),
)
IGNORED_NAMES = ("Thumbs.db", "desktop.ini", ".DS_Store")
# Ends the name of a copy that Burrow has not finished yet.
UNFINISHED = ".burrow-new"

_FROM_WINDOWS = re.compile(r"/[A-Z]/")
_SYSTEM_FOLDER = re.compile(
    r"/./(Users(/[^/]+)?|Windows|Program Files[^/]*|ProgramData)$", re.IGNORECASE
)
_SHORTEST_FOLDER = len("/D")


def to_windows(vault_path: str) -> str:
    return f"{vault_path[1]}:\\" + vault_path[3:].replace("/", "\\")


def to_vault(path: str) -> str:
    path = os.path.abspath(path)
    return f"/{path[0].upper()}/" + path[3:].replace("\\", "/")


def as_folder(path: str) -> str:
    """The vault path of a Windows folder with a slash at the end, also for a whole disk."""
    return f"{to_vault(path).rstrip('/')}/"


def disk_root(vault_path: str) -> str:
    return f"{vault_path[1]}:\\"


def is_disk_connected(vault_path: str) -> bool:
    return os.path.exists(disk_root(vault_path))


def was_backed_up_here(vault_path: str) -> bool:
    """False for paths that another program or another system put into the repository."""
    return _FROM_WINDOWS.match(vault_path) is not None


def name_of(vault_path: str) -> str:
    return vault_path.rsplit("/", 1)[1]


def folder_of(vault_path: str) -> str:
    return vault_path.rsplit("/", 1)[0]


def is_video(path: str) -> bool:
    return path.lower().endswith(VIDEO_EXTENSIONS)


def files_below(paths: Iterable[str]) -> Iterable[str]:
    """Every file in these Windows files and folders, without the ones Windows or Burrow made."""
    for path in paths:
        if os.path.isfile(path):
            candidates: Iterable[str] = [path]
        else:
            candidates = (
                os.path.join(folder, name) for folder, _, names in os.walk(path) for name in names
            )
        for candidate in candidates:
            name = os.path.basename(candidate)
            if name not in IGNORED_NAMES and not name.endswith(UNFINISHED):
                yield os.path.abspath(candidate)


def as_pattern(vault_path: str) -> str:
    """A restic pattern for one path. Its wildcards cannot be escaped on Windows."""
    return re.sub(r"[\[\]*\\]", "?", vault_path)


def smallest_cover(
    chosen: Collection[str], everything: Iterable[str], *, for_restore: bool = False
) -> list[str]:
    """The fewest folders and files that cover exactly the chosen files.

    A folder stands for its files only if every one of them is chosen. Restoring a folder also
    writes back its permissions, so ``for_restore`` keeps to folders below the one that all chosen
    files share, and never uses a system folder.
    """
    chosen = set(chosen)
    shared_length = _length_of_shared_folder(chosen) if for_restore else 0
    all_counts, chosen_counts = _files_per_folder(everything), _files_per_folder(chosen)

    def may_stand_for_its_files(folder: str) -> bool:
        complete = chosen_counts[folder] == all_counts[folder]
        return complete and not (for_restore and _SYSTEM_FOLDER.match(folder))

    cover = set()
    for path in chosen:
        best, end = path, path.rfind("/")
        while end > max(_SHORTEST_FOLDER, shared_length) and may_stand_for_its_files(path[:end]):
            best = path[:end]
            end = path.rfind("/", 0, end)
        cover.add(best)
    return sorted(cover)


def _length_of_shared_folder(paths: Collection[str]) -> int:
    folders = [f"{folder_of(path)}/" for path in paths]
    if not folders:
        return 0
    shared = os.path.commonprefix([min(folders), max(folders)])  # noqa: RUF071 - cut below
    return len(shared.rsplit("/", 1)[0])


def _files_per_folder(paths: Iterable[str]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for path in paths:
        end = path.rfind("/")
        while end > _SHORTEST_FOLDER:
            counts[path[:end]] += 1
            end = path.rfind("/", 0, end)
    return counts
