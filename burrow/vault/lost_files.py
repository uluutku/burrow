"""Finds files whose content is still in the vault though no snapshot leads to it any more."""

import hashlib
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..messages import DamagedError, MissingError
from .repository import FileNode, Repository, file_node
from .storage import Progress, ignore_progress, never

type Nodes = list[dict[str, Any]]


class LostFileSearch:
    def __init__(
        self,
        repository: Repository,
        progress: Progress = ignore_progress,
        stop: Callable[[], bool] = never,
    ) -> None:
        self._repository = repository
        self._progress = progress
        self._stop = stop
        self._read_count = 0

    def run(self, ignored_snapshots: Collection[str] = ()) -> list[FileNode]:
        """``ignored_snapshots`` are treated as if they were not there."""
        all_folders = self._repository.read_all_indexes()
        with ThreadPoolExecutor(8) as pool:
            known_content: set[bytes] = set()
            roots = {
                self._repository.read_file("snapshots", snapshot)["tree"]
                for snapshot in self._repository.snapshot_ids()
                if snapshot not in ignored_snapshots
            }
            seen = set(roots)
            for nodes in self._read_folders(pool, roots, seen).values():
                known_content.update(
                    _fingerprint(node["content"])
                    for node in nodes
                    if node["type"] == "file" and node.get("content")
                )
            orphans = [tree_id for tree_id in all_folders if tree_id not in seen]
            seen.update(orphans)
            lost_folders = self._read_folders(pool, orphans, seen)
        return self._collect(lost_folders, known_content)

    def _read_folders(
        self, pool: ThreadPoolExecutor, start: Collection[str], seen: set[str]
    ) -> dict[str, Nodes]:
        """Reads these folders and all below them, several at a time."""
        found: dict[str, Nodes] = {}
        level = list(start)
        while level and not self._stop():
            below: dict[str, None] = {}
            for position in range(0, len(level), 256):
                if self._stop():
                    return found
                group = level[position : position + 256]
                for tree_id, nodes in zip(group, pool.map(self._read, group), strict=True):
                    found[tree_id] = nodes
                    below.update((n["subtree"], None) for n in nodes if n["type"] == "dir")
                self._read_count += len(group)
                self._progress(self._read_count)
            level = [tree_id for tree_id in below if tree_id not in seen]
            seen.update(level)
        return found

    def _read(self, tree_id: str) -> Nodes:
        try:
            return self._repository.read_folder(tree_id)
        except (OSError, MissingError, DamagedError, ValueError):
            return []

    def _collect(
        self, folders: dict[str, Nodes], known_content: Collection[bytes]
    ) -> list[FileNode]:
        """Walks down from the folders that are in no other folder."""
        children = {
            node["subtree"] for nodes in folders.values() for node in nodes if node["type"] == "dir"
        }
        waiting = [
            ("" if _looks_like_a_root(nodes) else f"/{tree_id[:8]}", tree_id)
            for tree_id, nodes in folders.items()
            if tree_id not in children
        ]
        queued = set(waiting)
        lost: dict[tuple[str, bytes], FileNode] = {}
        while waiting and not self._stop():
            folder, tree_id = waiting.pop()
            for node in folders.get(tree_id, ()):
                path = f"{folder}/{node['name']}"
                if node["type"] == "dir":
                    following = (path, node["subtree"])
                    if following not in queued:
                        queued.add(following)
                        waiting.append(following)
                elif node["type"] == "file" and node.get("content"):
                    fingerprint = _fingerprint(node["content"])
                    if fingerprint not in known_content:
                        lost[path, fingerprint] = file_node(path, node)
        return list(lost.values())


def _looks_like_a_root(nodes: Nodes) -> bool:
    """The top folder of a snapshot holds nothing but drive letters."""
    return bool(nodes) and all(n["type"] == "dir" and len(n["name"]) == 1 for n in nodes)


def _fingerprint(part_ids: Sequence[str]) -> bytes:
    """Lists of parts can be long and are only compared, so a hash of each is enough."""
    return hashlib.sha256("".join(part_ids).encode()).digest()[:16]
