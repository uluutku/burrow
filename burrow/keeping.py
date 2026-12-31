"""Decides when the kept folders are backed up, and says how that is going."""

import time
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .backup_health import BackupHealth, HealthState, Run, assess
from .jobs.keep import KeepFolders
from .messages import Message, message
from .paths import as_folder
from .settings import KeepSchedule
from .vault.state import KeptFolder

if TYPE_CHECKING:
    from .application import Application
    from .open_vault import OpenVault

_TRY_AGAIN_AFTER = 600
_CHANGEABLE = ("start", "end", "limit", "stays_unlocked", "is_paused")


class Keeping:
    def __init__(self, app: "Application") -> None:
        self._app = app
        self._next_try = 0.0
        self._is_asked = False

    @property
    def schedule(self) -> KeepSchedule:
        return self._app.settings.keeping

    def change(self, **changes: Any) -> None:
        schedule = replace(self.schedule, **changes)
        self._app.change_settings(keeping=schedule)

    def change_by_user(self, changes: dict[str, Any]) -> None:
        self.change(**{name: value for name, value in changes.items() if name in _CHANGEABLE})
        self._next_try = 0
        vault = self._app.vault
        if vault and self.schedule.is_paused and isinstance(vault.worker.current, KeepFolders):
            vault.worker.interrupt()

    # ---------------------------------------------------------------- the folders

    def keep(self, vault: "OpenVault", folders: list[str]) -> None:
        """Begins in the next window, or right away if that is now."""
        state = vault.state
        inside = tuple(map(as_folder, folders))
        # What was taken off the list earlier is wanted again.
        state.excluded = tuple(
            p for p in state.excluded if not f"{p.rstrip('/')}/".startswith(inside)
        )
        state.sources = tuple(sorted({*state.sources, *folders}))
        state.kept = {**{folder: KeptFolder() for folder in folders}, **state.kept}
        vault.save()
        last_window = self.schedule.last_start(time.time())
        self.change(is_on=True, used_window=last_window, closed_window=0)

    def stop_keeping(self, vault: "OpenVault", folder: str) -> None:
        """Nothing is deleted, here or in Drive."""
        vault.state.kept = {f: known for f, known in vault.state.kept.items() if f != folder}
        vault.save()

    def check_now(self) -> None:
        self._is_asked, self._next_try = True, 0

    # ---------------------------------------------------------------- once a second

    def look_at_the_clock(self, vault: "OpenVault") -> None:
        now, schedule, job = time.time(), self.schedule, vault.worker.current
        if isinstance(job, KeepFolders):
            if job.until and now >= job.until:
                vault.worker.interrupt()
            return
        folders = vault.state.kept.keys()
        if schedule.is_on != bool(folders):
            self.change(is_on=bool(folders))
        if not folders or vault.worker.is_busy or not vault.catalog.is_loaded:
            return
        is_wanted = self._is_asked or (schedule.is_due(now) and not schedule.is_paused)
        if not is_wanted or now < self._next_try:
            return
        window = schedule.last_start(now)
        is_in_window = now < schedule.end_of(window)
        if is_in_window and not self._is_asked and schedule.used_window != window:
            self.change(used_window=window)

        def on_end(needs_another_try: bool) -> None:
            self._is_asked = False
            self._next_try = time.time() + _TRY_AGAIN_AFTER
            # A folder that was added meanwhile still has its turn.
            if not needs_another_try and vault.state.kept.keys() <= folders:
                self.change(closed_window=window)

        # Also after an end that nobody could foresee.
        self._next_try = now + _TRY_AGAIN_AFTER
        until = schedule.end_of(window) if is_in_window and not self._is_asked else 0
        vault.worker.add(KeepFolders(schedule.limit, until, self._is_asked, on_end))

    def holds_vault_open(self, last_used: float) -> bool:
        """Only if the user chose that. Otherwise the backup waits until the vault is opened."""
        schedule, now = self.schedule, time.time()
        if not schedule.stays_unlocked or not schedule.is_on or schedule.is_paused:
            return False
        window = schedule.last_start(now)
        end = schedule.end_of(window)
        return schedule.closed_window < window if now < end else last_used > end

    @property
    def waits_for_password(self) -> bool:
        schedule = self.schedule
        return schedule.is_on and not schedule.is_paused and schedule.is_due(time.time())

    # ---------------------------------------------------------------- what the page shows

    def to_json(self, vault: "OpenVault") -> dict[str, Any] | None:
        folders = vault.state.kept
        if not folders:
            return None
        waiting = sum(vault.catalog.tree.count_waiting(as_folder(f)) for f in folders)
        health = self._assess(vault)
        return {"folders": len(folders), "waiting": waiting, "health": health.to_json()}

    def _assess(self, vault: "OpenVault") -> BackupHealth:
        if self.schedule.is_paused:
            text = message("Paused. Nothing goes up by itself.")
            return BackupHealth(HealthState.WARNING, (text,))
        runs = [Run(datetime.fromisoformat(when), ok) for when, ok in vault.state.keep_runs]
        if not runs:
            first = datetime.fromtimestamp(self.schedule.next_start(time.time()))
            text = message("First backup {time:when}", time=first.isoformat())
            return BackupHealth(HealthState.GOOD, (text,))
        health = assess(runs, datetime.now())
        failure = vault.state.keep_failure
        if not failure:
            return health
        reason = Message(failure["text"], failure["params"])
        return BackupHealth(HealthState.PROBLEM, (health.lines[0], reason))

    @staticmethod
    def folders(vault: "OpenVault") -> list[dict[str, Any]]:
        tree = vault.catalog.tree
        return [
            {
                "folder": folder,
                "checked": known.checked,
                "problem": known.problem,
                "waiting": tree.count_waiting(as_folder(folder)),
            }
            for folder, known in vault.state.kept.items()
        ]

    def describe(self, vault: "OpenVault") -> dict[str, Any]:
        """For the dialog in which it is set up."""
        schedule = {name: getattr(self.schedule, name) for name in _CHANGEABLE}
        return {"folders": self.folders(vault), **schedule}
