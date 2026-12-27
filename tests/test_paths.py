"""Rules about paths that need no vault."""

import os
import time

from burrow.file_tree import FileRecord, FileState, FileTree
from burrow.finder import Search, group_moves, is_same_time, shared_ending
from burrow.jobs.remove import patterns_for
from burrow.paths import smallest_cover, to_vault, to_windows

from .lab import write


def test_paths_there_and_back() -> None:
    assert to_vault(r"d:\films\a b.mp4") == "/D/films/a b.mp4"
    assert to_windows("/D/films/a b.mp4") == r"D:\films\a b.mp4"
    assert to_windows("/D/") == "D:\\"


def test_whole_folders_stand_for_their_files() -> None:
    files = ["/D/v/a", "/D/v/k/b", "/D/v/k/c"]
    assert smallest_cover(files, files) == ["/D/v"]
    assert smallest_cover(files[1:], files) == ["/D/v/k"]
    assert smallest_cover(files[:2], files) == files[:2]


def test_restoring_never_touches_folders_above_the_chosen_files() -> None:
    """restic would also write back the permissions of such a folder."""
    files = ["/C/Users/u/v/a", "/C/Users/u/v/k/b", "/C/Users/u/v/k/c"]
    assert smallest_cover(files, files, for_restore=True) == ["/C/Users/u/v/a", "/C/Users/u/v/k"]
    files = ["/C/Users/x/a", "/D/v/b"]
    assert smallest_cover(files, files, for_restore=True) == ["/C/Users/x/a", "/D/v"]


def test_patterns_never_hit_a_similar_name() -> None:
    files = ["/D/v/a[1].mp4", "/D/v/a(1).mp4", "/D/v/b.mp4"]
    patterns, similar = patterns_for({files[0]}, files)
    assert patterns == ["/D/v/a?1?.mp4"]
    assert similar == files[1]
    assert patterns_for({files[0]}, [files[0], files[2]]) == (patterns, None)


def test_times_are_compared_like_fat_stores_them() -> None:
    now = time.time()
    noted = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
    assert is_same_time(noted, now + 1)
    assert not is_same_time(noted, now + 60)
    assert not is_same_time("nonsense", now)


def test_shared_ending() -> None:
    assert shared_ending("/C/a/film/x.mp4", "/D/b/Film/X.mp4") == 2


def test_files_that_moved_together_are_one_question() -> None:
    found = {
        "/C/old/bench/a.bin": r"D:\new\bench\a.bin",
        "/C/old/bench/sub/b.bin": r"D:\new\bench\sub\b.bin",
        "/C/other/c.bin": r"D:\elsewhere\renamed.bin",
    }
    first, second = group_moves(found)
    assert (first.old_folder, first.new_folder) == ("/C/old/bench", "/D/new/bench")
    assert len(first.files) == 2
    assert (second.old_folder, second.new_folder) == ("/C/other", "/D/elsewhere")


def test_search_needs_more_than_name_and_size(tmp_path: object) -> None:
    root = os.path.realpath(str(tmp_path))
    file = write(os.path.join(root, "here", "x.bin"), 100)
    here = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(os.path.getmtime(file)))

    def find(old: str, modified: str, size_is_enough: bool = False) -> dict[str, str]:
        search = Search({old: (100, modified)})
        search.look_through([root], lambda: False, size_is_enough=size_is_enough)
        return search.found

    long_ago = "2001-01-01T00:00:00"
    assert find("/Q/gone/x.bin", here) == {"/Q/gone/x.bin": file}
    assert find("/Q/other/here/x.bin", long_ago) == {"/Q/other/here/x.bin": file}
    assert find("/Q/gone/x.bin", long_ago) == {}
    assert find("/Q/gone/x.bin", long_ago, size_is_enough=True) == {"/Q/gone/x.bin": file}


def test_tree_adds_up() -> None:
    def record(size: int, state: FileState, verified: bool = True) -> FileRecord:
        return FileRecord(size, "2026-01-01T00:00:00", state, verified)

    tree = FileTree(
        {
            "/D/a/1.bin": record(10, FileState.BOTH),
            "/D/a/b/2.bin": record(20, FileState.CLOUD, verified=False),
            "/E/3.bin": record(40, FileState.LOCAL, verified=False),
        }
    )
    root = tree.list_folder("/", "", "")
    assert root["totals"]["in_cloud"] == {"size": 30, "count": 2}
    assert root["unverified"] == 1
    assert [folder["name"] for folder in root["folders"]] in (["D", "E"], ["E", "D"])
    assert [f["name"] for f in tree.list_folder("/", "cloud", "")["folders"]] == ["D"]
    inside = tree.list_folder("/D/a/", "", "")
    assert [file["path"] for file in inside["files"]] == ["/D/a/1.bin"]
    assert [f["path"] for f in tree.list_folder("/", "", "2.B")["files"]] == ["/D/a/b/2.bin"]
    assert tree.select(["/D/a/"]) == ["/D/a/1.bin", "/D/a/b/2.bin"]
    assert tree.select(["/D/a/"], "cloud") == ["/D/a/b/2.bin"]
    assert tree.select(["/"], "other") == ["/E/3.bin"]
