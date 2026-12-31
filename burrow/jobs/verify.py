"""Checks that what lies in Drive is whole. None of them downloads the files."""

import hashlib
import json
import re
import secrets
import tempfile
import time
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ..file_tree import FileState
from ..messages import BurrowError, DamagedError, Message, MissingError, message
from ..paths import name_of, to_windows
from ..vault.packs import PackRecord
from ..vault.storage import StoredObject
from ..worker import Job, Work
from .refresh import scan_disks

_FIRST_LEVEL = ("config", "keys", "index", "snapshots")
_PACKS_PER_QUESTION = 300
_CHANGED_IN_CLOUD = "its piece in Drive is damaged"
_CHANGED_HERE = "the file here is not the one in the vault"


@dataclass
class CheckResult:
    good: list[str] = field(default_factory=list)
    # The reason by path.
    bad: dict[str, str] = field(default_factory=dict)

    def describe_first(self) -> dict[str, str]:
        path, reason = next(iter(self.bad.items()))
        return {"name": name_of(path), "reason": reason}


@dataclass(frozen=True)
class Check(Job):
    name: ClassVar[str] = "check"
    paths: tuple[str, ...] = ()

    def run(self, work: Work) -> Message:
        latest = work.vault.catalog.latest
        result = check_files(work, [path for path in self.paths if path in latest])
        scan_disks(work)
        if result.bad:
            raise BurrowError(
                "{good:file is|files are} fine,"
                " {bad:file is|files are} NOT: {name} ({reason:text})",
                good=len(result.good),
                bad=len(result.bad),
                **result.describe_first(),
            )
        return message(
            "{count:file|files} checked. All pieces in Drive have the right hash.",
            count=len(result.good),
        )


def check_files(work: Work, paths: Sequence[str]) -> CheckResult:
    """The full check, before anything is called safe or deleted here.

    1. Every piece in Drive still has its hash.
    2. ``restic check``: nothing is missing in the catalog.
    3. restic reads the files that are also here and finds every byte of them in the vault. Of a
       video that was made smaller, the small file is compared with the hash it had then.
    4. One small part is opened with both keys.
    """
    if not paths:
        return CheckResult()
    vault, state = work.vault, work.vault.state
    work.step("Preparing the vault")
    work.engine.remove_stale_locks()
    damaged_packs = sorted({*compare_packs(work), *_check_structure(work)})
    bad: dict[str, str] = {}
    if damaged_packs:
        bad = dict.fromkeys(note_affected_files(work, damaged_packs), _CHANGED_IN_CLOUD)
    else:  # Everything is whole again.
        state.damaged_files = frozenset()
        state.damaged_packs = ()
    states = {path: vault.catalog.state_now(path) for path in paths if path not in bad}
    here = [path for path, state in states.items() if state == FileState.BOTH]
    smaller = [path for path, state in states.items() if state == FileState.SMALLER]
    different = {*_compare_with_files_here(work, here), *_compare_small_copies(work, smaller)}
    bad |= dict.fromkeys(different, _CHANGED_HERE)
    open_random_part(work, skipped_packs=damaged_packs)
    if not damaged_packs:
        today = time.strftime("%Y-%m-%d")
        originals = (snapshot.original for snapshot in vault.catalog.snapshots.values())
        state.verified = state.verified | dict.fromkeys(originals, today)
    vault.save()
    return CheckResult(
        [path for path in paths if path not in bad],
        {path: bad[path] for path in paths if path in bad},
    )


# ---------------------------------------------------------------- the pieces in Drive


def list_repository(
    work: Work,
) -> tuple[dict[str, list[StoredObject]], dict[str, StoredObject]]:
    """Every pack, which can be there twice, and every other object; asked for afresh."""
    repository = work.vault.repository
    crypt = repository.crypt
    data_folder = crypt.lock_name("data")
    # Opening a name takes long enough to matter with a hundred thousand packs.
    known = {record.object_id: pack for pack, record in repository.packs.snapshot().items()}
    packs: dict[str, list[StoredObject]] = {}
    others: dict[str, StoredObject] = {}
    top = repository.lock_path(work.vault.state.location.repository)
    for path, item in repository.storage.walk(top, work.progress):
        if path[0] == data_folder:
            pack = known.get(item.id) or crypt.open_name(path[-1])
            if pack:
                packs.setdefault(pack, []).append(item)
        elif crypt.open_name(path[0]) in _FIRST_LEVEL:
            others["/".join(crypt.open_name(name) or name for name in path)] = item
    work.check_cancelled()
    return packs, others


def compare_packs(work: Work) -> list[str]:
    """Compares size and MD5 of every piece with what was noted right after its upload."""
    registry = work.vault.repository.packs
    work.step("Comparing the hashes of the pieces in Drive", total=len(registry) + 4, unit="pieces")
    packs, others = list_repository(work)
    missing: list[str] = []
    changed: list[str] = []
    for attempt in range(3):  # A listing can lag a few seconds behind an upload.
        if attempt:
            time.sleep(4 if missing else 1)
            packs, others = list_repository(work)
        missing = [pack for pack in registry.snapshot() if pack not in packs]
        changed = [pack for pack, items in packs.items() if not _note_intact(work, pack, items)]
        if not (missing or changed) or (attempt and not missing):
            break  # Only what is missing can still turn up.
    damaged = [*missing, *changed]
    if damaged:
        work.vault.note(f"hashes: {len(damaged)} pieces differ or are gone, {damaged[0][:12]}")
    _restore_repository_files(work, others)
    _compare_small_files(work, others)
    registry.save()
    return damaged


def _note_intact(work: Work, pack: str, items: list[StoredObject]) -> bool:
    registry = work.vault.repository.packs
    noted = registry.get(pack)
    intact = next((item for item in items if not noted or (item.size, item.md5) == noted[:2]), None)
    if not intact or not intact.md5:
        return False
    if not noted or noted.object_id != intact.id:
        registry.set(pack, PackRecord(intact.size, intact.md5, intact.id))
    return True


def _restore_repository_files(work: Work, others: dict[str, StoredObject]) -> None:
    """Without its config and key file the vault could never be opened, so copies are kept here."""
    vault = work.vault
    for name, content in vault.repository.repository_files().items():
        stored = others.get(name)
        expected = vault.state.repository_hashes.get(name, stored.md5 if stored else "")
        if stored and stored.md5 == expected:
            _note_hash(work, name, expected)
            continue
        if stored:
            vault.repository.storage.delete(stored.id)
        written = vault.repository.put(vault.repository.path_of(name), content)
        _note_hash(work, name, written.md5)
        vault.note("a key file was written again")


def _note_hash(work: Work, name: str, md5: str) -> None:
    state = work.vault.state
    state.repository_hashes = state.repository_hashes | {name: md5}


def _compare_small_files(work: Work, others: dict[str, StoredObject]) -> None:
    """If an index or snapshot changed in Drive, restic must not rely on its copy here."""
    state = work.vault.state
    listed = {n: o.md5 for n, o in others.items() if n.startswith(("index/", "snapshots/"))}
    noted = state.repository_hashes
    work.engine.cache_is_stale = any(noted.get(name, md5) != md5 for name, md5 in listed.items())
    kept = {
        name: md5
        for name, md5 in noted.items()
        if name in listed or not name.startswith(("index/", "snapshots/"))
    }
    state.repository_hashes = {**listed, **kept}


def forget_deleted_packs(work: Work) -> None:
    """After a clean-up, so that pieces deleted on purpose are not reported as lost."""
    repository = work.vault.repository
    packs, _ = list_repository(work)
    repository.packs.forget([pack for pack in repository.packs.snapshot() if pack not in packs])
    repository.packs.save()
    repository.forget_indexes()


def _check_structure(work: Work) -> set[str]:
    """Runs ``restic check``, which reads no file contents, and returns the packs it names."""
    work.step("Checking that the vault's catalog is complete", unit="records")
    cache = () if work.engine.cache_is_stale else ("--with-cache",)
    result = work.engine.follow("check", "--retry-lock", "20s", *cache, on_progress=work.progress)
    work.check_cancelled()
    if result.ok:
        return set()
    text = (result.output + result.errors).decode("utf-8", "replace")
    packs = set(re.findall(r"pack ([0-9a-f]{64})", text))
    lines = re.findall(r"(?m)^(?:pack|error|Fatal).*", text)
    work.vault.note(f"check {result.code}: {' '.join(lines)[:400]}")
    if not packs:
        raise BurrowError(
            "The check could not be completed: {detail} No file was touched.",
            detail=result.summary,
        )
    return packs


def note_affected_files(work: Work, packs: Sequence[str]) -> list[str]:
    """Which files need these pieces: asked from the catalog, nothing is downloaded."""
    work.step("Finding out which files the damaged pieces belong to")
    vault, state = work.vault, work.vault.state
    affected: set[str] = set()
    for start in range(0, len(packs), _PACKS_PER_QUESTION):
        group = packs[start : start + _PACKS_PER_QUESTION]
        result = work.engine.run("find", "--json", "--no-lock", "--pack", *group)
        try:
            affected |= {m["path"] for m in json.loads(result.output or b"[]") if m.get("path")}
        except ValueError:
            vault.note(f"find: {result.code}")
            affected = {"/"}  # Better to doubt every file than to miss one.
            break
    latest = vault.catalog.latest
    folders = tuple(f"{path.rstrip('/')}/" for path in affected - latest.keys())
    files = [path for path in latest if path in affected or path.startswith(folders)]
    state.damaged_files |= set(files)
    state.damaged_packs = tuple(sorted({*state.damaged_packs, *packs}))
    vault.save()
    return files


def repair_index(work: Work) -> None:
    """Takes damaged pieces out of the index, so that the next upload really sends them again."""
    work.step("Taking damaged pieces off the list")
    vault = work.vault
    packs = vault.state.damaged_packs
    work.engine.expect_damaged(packs)
    work.engine.follow("repair", "index")
    with tempfile.TemporaryDirectory() as folder:  # restic saves copies of the packs there.
        work.engine.follow("repair", "packs", *packs, folder=folder)
    vault.repository.packs.forget(packs)
    vault.state.damaged_packs = ()
    vault.save()


# ---------------------------------------------------------------- contents


def _compare_with_files_here(work: Work, paths: Sequence[str]) -> Iterable[str]:
    """restic reads the files here and says which of them hold something the vault does not."""
    if not paths:
        return ()
    latest = work.vault.catalog.latest
    total = sum(latest[path].size for path in paths)
    work.step("Comparing the files here with the vault", total=total, unit="bytes")
    different: list[str] = []
    summary: dict[str, Any] = {}

    def read_line(line: bytes) -> None:
        try:
            said = json.loads(line)
        except ValueError:
            return
        kind = said.get("message_type")
        if kind == "status":
            work.progress(said.get("bytes_done", 0))
        elif kind == "summary":
            summary.update(said)
        elif (
            kind == "verbose_status"
            and said.get("data_size")
            and said.get("action") in ("new", "modified")
        ):
            different.append(said["item"])

    result = work.engine.follow(
        *("backup", "--dry-run", "--force", "--json", "--verbose=2"),
        *("--files-from-verbatim", "-"),
        stdin="".join(f"{to_windows(path)}\n" for path in paths).encode(),
        on_line=read_line,
    )
    work.check_cancelled()
    is_complete = (
        result.code in (0, 3)
        and summary.get("total_files_processed") == len(paths)
        and bool(summary["data_blobs"]) == bool(different)
    )
    if not is_complete:
        work.vault.note(f"dry run {result.code}")
        raise BurrowError(
            "Not all files here could be read, so the check was not completed. No file was touched."
        )
    return different


def _compare_small_copies(work: Work, paths: Sequence[str]) -> Iterable[str]:
    """Videos that were made smaller here and are no longer the file that was made then."""
    if not paths:
        return ()
    catalog = work.vault.catalog
    total = sum(catalog.size_here(path) for path in paths)
    work.step("Comparing the smaller videos with what was noted", total=total, unit="bytes")
    done = 0

    def on_read(size: int) -> None:
        nonlocal done
        done += size
        work.check_cancelled()
        work.progress(done)

    return [path for path in paths if not catalog.holds_small_copy(path, on_read)]


def open_random_part(
    work: Work, *, of_latest_upload: bool = False, skipped_packs: Collection[str] = ()
) -> None:
    """Opens one part of about 1 MB from Drive with both keys, however big the files are."""
    work.step("Opening a small sample (about 1 MB) with both keys")
    repository = work.vault.repository
    for _ in range(3):
        work.check_cancelled()
        try:
            index_ids = repository.index_ids()
            if not index_ids:
                return
            index_id = index_ids[0] if of_latest_upload else secrets.choice(index_ids)
            parts = [
                (part_id, place)
                for part_id, place in repository.read_index(index_id)
                if place.pack not in skipped_packs
            ]
            if parts:
                part_id, place = secrets.choice(parts)
                locked = repository.read_range(
                    place.pack, place.offset, place.offset + place.length
                )
                repository.open_part(locked, bytes.fromhex(part_id), place.plain_length)
            return
        except (OSError, MissingError, DamagedError) as error:
            work.vault.note(f"sample: {type(error).__name__} {str(error)[:60]}")
            time.sleep(3)
    raise BurrowError(
        "The small sample from Drive could not be opened. The files do not count as verified,"
        " so do not delete the ones here."
    )


def has_same_content(
    work: Work,
    file: str,
    part_ids: Sequence[str],
    plain_lengths: Sequence[int],
    *,
    completely: bool,
    on_read: Any = lambda _: None,
) -> bool | None:
    """Compares a file here part by part with the hashes in the vault. None if it cannot be read.

    Without ``completely``, only its beginning, its end and a few parts between are compared.
    """
    parts, position = [], 0
    for part_id, length in zip(part_ids, plain_lengths, strict=True):
        parts.append((position, length, part_id))
        position += length
    if not completely and len(parts) > 6:
        parts = [parts[0], *(secrets.choice(parts) for _ in range(4)), parts[-1]]
    try:
        with open(file, "rb") as source:
            if source.seek(0, 2) != position:
                return False
            for start, length, part_id in parts:
                work.check_cancelled()
                source.seek(start)
                if hashlib.sha256(source.read(length)).hexdigest() != part_id:
                    return False
                on_read(length)
        return True
    except OSError:
        return None
