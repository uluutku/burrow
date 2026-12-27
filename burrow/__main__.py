"""Opens the window."""

import contextlib
import ctypes
import os

import webview

from . import legacy
from .api import Api
from .application import Application
from .folders import Folders

_UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")


def create_window(api: Api, *, hidden: bool = False) -> webview.Window:
    window = webview.create_window(
        "Burrow",
        os.path.join(_UI, "index.html"),
        js_api=api,
        width=1180,
        height=800,
        min_size=(860, 600),
        background_color="#0b1416",
        hidden=hidden,
    )
    assert window  # noqa: S101
    api._window = window
    return window


def main() -> None:
    # Its own place in the task bar instead of Python's.
    with contextlib.suppress(OSError, AttributeError):
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("burrow.app")
    application = Application(Folders.default(), legacy_key_file=legacy.key_file_path())
    window = create_window(Api(application))
    window.events.closing += application.close
    webview.start(private_mode=True, icon=os.path.join(_UI, "burrow.ico"))


if __name__ == "__main__":
    main()
