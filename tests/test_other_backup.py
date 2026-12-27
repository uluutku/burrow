"""The read-only view of a backup that another computer makes."""

import json
import os
import sys
from dataclasses import replace

from burrow.settings import OtherBackup

from .lab import KB, Lab, write


def _set(lab: Lab, script: str) -> None:
    command = (sys.executable, "-c", script)
    backup = OtherBackup("Home server", command, "/srv/photos", lab.path("photos"))
    lab.app.settings = replace(lab.app.settings, other_backup=backup)


def test_list_is_compared_with_the_folder_here(lab: Lab) -> None:
    write(lab.path("photos", "a", "same.jpg"), 3 * KB)
    write(lab.path("photos", "a", "changed.jpg"), 5 * KB)
    write(lab.path("photos", "a", "caf\u00e9.jpg"), KB)

    def match(name: str, size: int) -> dict[str, object]:
        path = f"/srv/photos/a/{name}"
        return {"path": path, "type": "file", "size": size, "mtime": "2026-01-01T10:00:00Z"}

    folder = {"path": "/srv/photos/a", "type": "dir", "mtime": "2026-01-01T10:00:00Z"}
    old = {"matches": [match("same.jpg", 7)]}
    # Macs write an accent as a character of its own.
    names = {"same.jpg": 3 * KB, "changed.jpg": 9, "gone.jpg": 10, "cafe\u0301.jpg": KB}
    new = {"matches": [folder, *(match(name, size) for name, size in names.items())]}
    _set(lab, f"print({json.dumps(json.dumps([old, new]))})")

    assert lab.api.get_state()["other_backup"] == "Home server"
    lab.call(lab.api.load_other_backup())
    listed = lab.api.list_other_backup("/a/", "", "")
    states = {os.path.basename(file["path"]): file["state"] for file in listed["files"]}
    assert states == {
        "same.jpg": "both",
        "changed.jpg": "changed",
        "gone.jpg": "cloud",
        "caf\u00e9.jpg": "both",
    }


def test_unreachable_computer_is_explained(lab: Lab) -> None:
    _set(lab, "import sys; sys.exit('no route to host')")
    error = lab.api.load_other_backup()["error"]
    assert "no route to host" in error["params"]["detail"]
