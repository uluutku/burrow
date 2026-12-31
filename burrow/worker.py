"""Runs one job after the other in the background and says how far it is."""

import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, ClassVar

from .messages import BurrowError, DamagedError, Message, MissingError, message

if TYPE_CHECKING:
    from .open_vault import OpenVault


class CancelledError(Exception):
    """The user cancelled the job, or the vault is being locked."""


class NothingToReport(Exception):  # noqa: N818 - not an error
    """Ends a job early without a message."""


@dataclass(frozen=True)
class Step:
    """What a job is doing. Every step that can take long shows how far it is and since when."""

    text: Message
    total: int = 0
    unit: str = ""
    done: int = 0
    started: float = field(default_factory=time.time)

    def to_json(self) -> dict[str, Any]:
        return {
            "text": self.text.to_json(),
            "total": self.total,
            "unit": self.unit,
            "done": self.done,
            "seconds": time.time() - self.started,
        }


class Job(ABC):
    name: ClassVar[str]
    needs_engine: ClassVar[bool] = True
    keeps_awake: ClassVar[bool] = True
    # Nothing is lost when such a job stops because the vault is locked.
    can_be_dropped: ClassVar[bool] = False
    # Whether files here or in the vault may be different afterwards.
    changes_files: ClassVar[bool] = True
    # False for work that happens by itself, which must not keep the vault open.
    counts_as_use: ClassVar[bool] = True
    # Stops when the user starts something else, because it goes on by itself later.
    gives_way: ClassVar[bool] = False

    def prepare(self, vault: "OpenVault") -> None:  # noqa: B027
        """Called before the job can be cancelled."""

    @abstractmethod
    def run(self, work: "Work") -> Message | None:
        """Returns what the user should know at the end."""

    def on_cancel(self, vault: "OpenVault") -> None:  # noqa: B027
        """Called at once, before the programs are stopped, so that it survives a crash."""


class Work:
    """What a running job can see and do."""

    def __init__(self, vault: "OpenVault", worker: "Worker", job: Job) -> None:
        self.vault = vault
        self.engine = vault.engine
        self.job = job
        self._worker = worker

    @property
    def is_cancelled(self) -> bool:
        return self._worker.is_cancelled

    def check_cancelled(self) -> None:
        if self._worker.is_cancelled:
            raise CancelledError

    def step(self, text: str, *, total: int = 0, unit: str = "", **params: Any) -> None:
        self.check_cancelled()
        self._worker.step = Step(message(text, **params), total, unit)

    def hide_step(self) -> None:
        self._worker.step = None

    def show_step(self, step: Step | None) -> None:
        self._worker.step = step

    @property
    def current_step(self) -> Step | None:
        return self._worker.step

    def progress(self, done: int, total: int | None = None) -> None:
        step = self._worker.step
        if step:
            total = step.total if total is None else total
            self._worker.step = replace(step, done=done, total=total)


class Worker:
    def __init__(self, vault: "OpenVault", note: Callable[[str], None]) -> None:
        self._vault = vault
        self._note = note
        self._waiting: deque[Job] = deque()
        self._changed = threading.Condition(threading.RLock())
        self._stopped = False
        self.current: Job | None = None
        self.is_cancelled = False
        self._is_interrupted = False
        self.is_paused = False
        self.step: Step | None = None
        # The latest result, with the time so that the page shows it once.
        self.result: dict[str, Any] | None = None
        self.last_used = time.time()

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True).start()

    def add(self, job: Job, *, unless_waiting: bool = False) -> None:
        with self._changed:
            if not (unless_waiting and job in self._waiting):
                self._waiting.append(job)
                self._changed.notify_all()
            if self.current and self.current.gives_way and job.counts_as_use:
                self.interrupt()

    @property
    def is_busy(self) -> bool:
        return self.current is not None or bool(self._waiting)

    def waiting(self) -> list[Job]:
        with self._changed:
            return list(self._waiting)

    def is_waiting_or_running(self, job_type: type[Job]) -> bool:
        current = self.current
        return any(isinstance(job, job_type) for job in (*self.waiting(), current))

    def cancel(self) -> None:
        job = self.current
        if job:
            self.is_cancelled = True
            job.on_cancel(self._vault)
            self._vault.engine.kill()

    def interrupt(self) -> None:
        """Like a cancel, but nobody decided against the job, so nothing is taken back."""
        with self._changed:
            if self.current:
                self._is_interrupted = self.is_cancelled = True
                self._vault.engine.kill()

    def pause(self, on: bool) -> None:
        self._vault.engine.pause(on)
        self.is_paused = on

    def stop(self) -> None:
        with self._changed:
            self._stopped = True
            self._waiting.clear()
            self._changed.notify_all()

    def stop_unless_needed(self) -> bool:
        """Stops for good, unless something would be lost. True if it stopped."""
        with self._changed:
            jobs = (*self._waiting, *((self.current,) if self.current else ()))
            if not all(job.can_be_dropped for job in jobs):
                return False
            self.stop()
            return True

    # ---------------------------------------------------------------- the loop

    def _loop(self) -> None:
        while True:
            with self._changed:
                while not self._waiting and not self._stopped:
                    self._changed.wait()
                if self._stopped:
                    return
                self.is_cancelled = self._is_interrupted = False
                job = self._waiting.popleft()
                job.prepare(self._vault)
                self.current = job
            self._run_with_follow_up(job)

    def _run_with_follow_up(self, job: Job) -> None:
        result = self._execute(job)
        if self.is_cancelled and self._vault.state.cleanup_pending:
            from .jobs.upload import UndoUpload

            self.is_cancelled = False
            result = self._execute(UndoUpload())
        if not self.is_cancelled and job.changes_files:
            try:
                self._vault.changes.after_job(job)
            except Exception as error:  # noqa: BLE001 - only questions are missing then
                self._note(f"after {job.name}: {type(error).__name__} {str(error)[:80]}")
        if job.counts_as_use:
            self.last_used = time.time()
        with self._changed:
            self.current = None
        if result:
            self.result = {**result, "time": time.time()}

    def _execute(self, job: Job) -> dict[str, Any] | None:
        self.current = job
        self.is_paused = False
        self._vault.upload_progress.reset()
        work = Work(self._vault, self, job)
        problem: Message | None = None
        report: Message | None = None
        try:
            work.step("Connecting to Drive")
            if job.needs_engine:
                self._vault.engine.open()
            report = job.run(work)
        except (CancelledError, NothingToReport):
            pass
        except BurrowError as error:
            self._note(f"{job.name}: {error.message.text}")  # Without the names of files.
            problem = error.message
        except (OSError, MissingError) as error:
            self._note(f"{job.name}: {type(error).__name__} {str(error)[:80]}")
            if job.counts_as_use:
                problem = describe(error)
        except DamagedError as error:
            self._note(f"{job.name}: damaged {error}")
            problem = describe(error)
        except Exception as error:  # noqa: BLE001 - the next job must still be able to run
            self._note(f"{job.name}: {type(error).__name__} {str(error)[:200]}")
            problem = message(
                "Unexpected error: {detail}", detail=f"{type(error).__name__} {str(error)[:120]}"
            )
        finally:
            self.step = None
        if self.is_cancelled:
            self._vault.engine.close()
            if self._is_interrupted:
                return None
            return {"kind": "done", **message("Cancelled.").to_json()}
        self._vault.engine.close_if_broken()
        if problem:
            return {"kind": "problem", **problem.to_json()}
        return {"kind": "done", **report.to_json()} if report else None


def describe(error: OSError | MissingError | DamagedError) -> Message:
    """What such an error means for the user."""
    if isinstance(error, DamagedError):
        return message('A record in Drive looks damaged. Select a file and choose "Check".')
    file = getattr(error, "filename", None)
    if isinstance(file, str):  # Only errors about files on this computer name one.
        return message(
            "This file could not be opened or changed, perhaps because another program is using"
            " it: {name}",
            name=file,
        )
    return message("Drive could not be reached. Check your internet connection and try again.")
