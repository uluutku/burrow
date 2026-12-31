"""The real window, hidden, with the real page and the real engine behind it."""

import json
import os
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import webview

from burrow import room
from burrow.__main__ import create_window
from burrow.jobs import shrink
from burrow.room import DiskContent, RoomSearch

from .clips import make_clip
from .lab import MB, PASSWORD, Lab, digest, eventually, write


class Page:
    def __init__(self, window: webview.Window) -> None:
        self.window = window

    def evaluate(self, script: str) -> Any:
        return self.window.evaluate_js(script)

    def wait_for(self, condition: str, seconds: float = 20) -> None:
        until = time.time() + seconds
        while not self.evaluate(f"Boolean({condition})"):
            if time.time() > until:
                raise AssertionError(f"never true: {condition}\n{self.text('body')}")
            time.sleep(0.1)

    def text(self, selector: str) -> str:
        return self.evaluate(f"document.querySelector({json.dumps(selector)}).innerText")

    def click(self, text: str) -> None:
        """Clicks the last visible button with this text: dialogs come last in the page."""
        find = (
            "[...document.querySelectorAll('button')].filter("
            f"b => b.offsetParent && b.innerText.trim() === {json.dumps(text)}).at(-1)"
        )
        self.wait_for(find)
        self.evaluate(f"{find}.click()")

    def fill(self, selector: str, value: str) -> None:
        self.evaluate(f"document.querySelector({json.dumps(selector)}).value = {json.dumps(value)}")


@pytest.fixture
def window(lab_without_vault: Lab) -> Iterator[webview.Window]:
    lab = lab_without_vault
    lab.api.set_language("en")
    window = create_window(lab.api, hidden=True)
    yield window


def _run(window: webview.Window, use: Any) -> None:
    """pywebview needs the main thread, so the test itself runs in another one."""
    problems: list[BaseException] = []

    def work() -> None:
        try:
            use(Page(window))
        except BaseException as error:  # noqa: BLE001
            problems.append(error)
        finally:
            window.destroy()

    threading.Timer(120, window.destroy).start()
    webview.start(work, private_mode=True)
    if problems:
        raise problems[0]


def test_from_the_first_start_to_a_deleted_file(
    lab_without_vault: Lab, window: webview.Window, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = lab_without_vault
    film = write(lab.path("films", "a film.bin"), 5 * MB)
    monkeypatch.setattr(window, "create_file_dialog", lambda *_, **__: (lab.path("films"),))

    def use(page: Page) -> None:
        page.wait_for("document.querySelector('#lock-submit')?.innerText === 'Set up the vault'")
        page.fill("#password", PASSWORD)
        page.fill("#password-again", "something else")
        page.click("Set up the vault")
        page.wait_for("document.querySelector('#lock-warning').innerText.includes('not the same')")
        page.fill("#password-again", PASSWORD)
        page.click("Set up the vault")
        # A new vault begins with its recovery sheet.
        page.wait_for("document.querySelector('dialog[open] input[type=password]')", 60)
        page.fill("dialog input", PASSWORD)
        page.click("Show")
        page.wait_for("document.querySelector('dialog pre')")
        assert "rclone:vault:" in page.text("dialog pre")
        page.click("Close")

        page.click("Upload folder")
        page.wait_for(
            "document.querySelector('#notice span').innerText.includes('1 file uploaded')", 60
        )
        assert lab.is_safe(film)
        assert page.text("#total") == "5 MB"
        page.evaluate("document.querySelector('main input[type=checkbox]').click()")
        page.click("Delete here")
        page.click("Check and delete")
        page.wait_for(
            "document.querySelector('#notice span').innerText.includes('recycle bin')", 60
        )
        assert not os.path.exists(film)
        page.wait_for(
            "document.querySelectorAll('#filters b')[1].innerText === '5 MB'"
        )  # only in Drive

        page.wait_for("document.querySelector('#job').hidden")
        page.click("Lock")
        page.wait_for("!document.querySelector('#lock-screen').hidden")
        assert page.text("#files") == ""

    _run(window, use)


def test_room_from_the_sidebar(
    lab: Lab, window: webview.Window, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(room, "_SMALLEST_ITEM", 1)
    monkeypatch.setattr(room, "find_program_files", lambda *_: iter(()))
    monkeypatch.setattr(
        RoomSearch, "_look_through_disk", lambda _: DiskContent(lab.path("nothing"), lambda _: None)
    )
    saved = write(lab.path("saved", "a.bin"), 3 * MB)
    lab.upload(lab.path("saved"))
    lab.refresh()

    def use(page: Page) -> None:
        letter = saved[0].upper()
        page.wait_for("document.querySelector('#disks button')")
        page.evaluate(f"document.querySelector('#disks button[title*=\"{letter}:\"]').click()")
        page.wait_for("document.querySelector('.room-row')")
        assert "3 MB" in page.text(".room-sum b")
        page.click("Go on")
        page.wait_for("document.querySelector('dialog ol')")
        assert os.path.exists(saved)
        page.click("Start")
        page.wait_for(
            "document.querySelector('#notice span').innerText.includes('recycle bin')", 60
        )
        assert not os.path.exists(saved)

    _run(window, use)


def test_kept_folder_from_the_settings(
    lab: Lab, window: webview.Window, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = write(lab.path("documents", "a.bin"), MB)
    os.utime(file, (1.7e9, 1.7e9))
    monkeypatch.setattr(window, "create_file_dialog", lambda *_, **__: (lab.path("documents"),))
    # Not in the hours that are set, whenever the tests run.
    hour = (time.localtime().tm_hour + 12) % 24
    lab.app.keeping.change(start=f"{hour:02}:00", end=f"{(hour + 1) % 24:02}:00")

    def use(page: Page) -> None:
        page.click("Settings")
        page.click("Open")
        page.click("Add a folder")
        page.wait_for("document.querySelector('.kept')")
        assert "not checked yet" in page.text(".kept")
        page.click("Close")
        page.wait_for("document.querySelector('#backup-health').innerText.includes('First backup')")
        page.click("1 kept folder")
        page.click("Back up now")
        page.wait_for(
            "document.querySelector('#notice span').innerText.includes('1 file uploaded')", 60
        )
        page.wait_for("document.querySelector('#backup-health').innerText.includes('Last backup')")
        assert lab.is_safe(file)

    _run(window, use)


def test_small_video_and_earlier_version(
    lab: Lab, window: webview.Window, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shrink, "temporary_folder", lab.temporary_folder)
    folder = lab.path("films")
    film, notes = make_clip(rf"{folder}\a film.mp4"), write(rf"{folder}\notes.txt", 2 * MB)
    os.utime(film, (1.7e9, 1.7e9))
    original = digest(notes)
    lab.app.keeping.keep(lab.vault, [folder])
    for time_of_change in (1.7e9, 1.75e9):
        if time_of_change != 1.7e9:
            write(notes, 3 * MB)
        os.utime(notes, (time_of_change, time_of_change))
        lab.vault.worker.result = None
        lab.api.check_kept_folders()
        assert eventually(lambda: lab.vault.worker.result is not None, 60)
        lab.wait()

    def choose(page: Page, name: str) -> None:
        page.evaluate(
            "[...document.querySelectorAll('.card')]"
            f".find(c => c.innerText.includes('{name}')).querySelector('input').click()"
        )

    def use(page: Page) -> None:
        page.wait_for("document.querySelector('#search')")
        page.fill("#search", "films")
        page.evaluate("document.querySelector('#search').dispatchEvent(new Event('input'))")
        page.wait_for("document.querySelectorAll('.card').length === 2")
        assert "for earlier versions" in page.text("#subtitle")
        choose(page, "notes")
        page.click("Earlier versions")
        page.wait_for("document.querySelector('dialog .kept')")
        assert "stays until" in page.text("dialog .kept")
        page.click("Download beside it")
        page.wait_for("document.querySelector('#notice span').innerText.includes('notes (')", 60)

        choose(page, "a film")
        page.click("Make smaller")
        page.wait_for(
            "document.querySelector('dialog').innerText.includes('1 of them is in Drive')"
        )
        page.click("Make smaller")
        page.wait_for("document.querySelector('#files').innerText.includes('Small one here')", 60)

    _run(window, use)
    (copy,) = [name for name in os.listdir(folder) if name.startswith("notes (")]
    assert digest(rf"{folder}\{copy}") == original
    assert lab.state(film) == "smaller"
