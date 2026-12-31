"""Runs restic against the vault, through rclone and the verifying proxy."""

import contextlib
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import urllib.request
from base64 import b64encode
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import psutil

from ..files import remove_if_there
from ..messages import DamagedError, MissingError
from ..vault.repository import Repository
from ..vault.state import VaultState
from ..vault.storage import DriveError
from ..windows import start_process
from .traffic_meter import TrafficMeter
from .verifying_proxy import UploadStats, VerifyingProxy

type OnLine = Callable[[bytes], None]
type OnProgress = Callable[[int, int], None]

# A piece answers only after it was checked. restic's default of 5 minutes would send it twice on
# a slow line.
_RESTIC_OPTIONS = ("-o", "rest.connections=3", "--stuck-request-timeout", "24h")
_PROGRESS = re.compile(rb"(\d+) / (\d+) \w+")
_LOCK_ID = re.compile(r"^[0-9a-f]{64}", re.MULTILINE)
_LONGEST_ARGUMENT_LIST = 24_000
_ENOUGH_FREE_BYTES = 100 * 10**6
_SLOWEST_LIMIT_KB = 50


@dataclass(frozen=True)
class EngineFolders:
    programs: str
    cache: str
    temporary: str


@dataclass(frozen=True)
class Result:
    code: int
    output: bytes
    errors: bytes

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def summary(self) -> str:
        """The end of what the program said, on one line."""
        text = (self.errors or self.output).decode("utf-8", "replace")
        return " ".join(text.split())[-220:]


class _RcloneServer:
    """``rclone serve restic`` on this computer only, with a password of its own."""

    USER = "burrow"

    def __init__(self, program: str, remote: str, environment: dict[str, str]) -> None:
        self.password = secrets.token_urlsafe(24)
        self.port = _free_port()
        self.process = start_process(
            [
                *(program, "serve", "restic", remote, "--addr", f"127.0.0.1:{self.port}"),
                *("--drive-use-trash=false", "--drive-chunk-size", "16M"),
                *("--cache-objects=false", "--fast-list"),
            ],
            env={**environment, "RCLONE_USER": self.USER, "RCLONE_PASS": self.password},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._wait_until_ready()

    def _wait_until_ready(self) -> None:
        for _ in range(300):
            if self.process.poll() is not None:
                raise OSError("rclone stopped")
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            time.sleep(0.1)
        self.process.kill()
        raise OSError("rclone did not start")


@dataclass
class _Session:
    server: _RcloneServer
    proxy: VerifyingProxy
    meter: TrafficMeter
    control_port: int
    control_password: str
    environment: dict[str, str]

    def is_running(self) -> bool:
        return self.server.process.poll() is None

    def close(self) -> None:
        self.server.process.kill()
        self.proxy.close()
        self.meter.close()


class Engine:
    def __init__(
        self,
        state: VaultState,
        repository: Repository,
        folders: EngineFolders,
        *,
        local_remote: str = "",
        note: Callable[[str], None] = lambda _: None,
    ) -> None:
        """``local_remote`` is a folder that takes the place of Google Drive in the tests."""
        self._state = state
        self._repository = repository
        self._folders = folders
        self._local_remote = local_remote
        self._note = note
        self._session: _Session | None = None
        self._restic: subprocess.Popen[bytes] | None = None
        self._obscured_keys: tuple[str, str] | None = None
        self._was_killed = False
        # True after the catalog in Drive changed: restic must not rely on its copy here.
        self.cache_is_stale = False
        # A film that is being watched needs the line more than an upload does.
        self.share_the_line = False
        # Some jobs have a limit that is not the one the user set for uploads.
        self._own_limit: float | None = None

    # ---------------------------------------------------------------- session

    def open(self) -> None:
        if self._session and self._session.is_running():
            self._session.proxy.reset()
            self._session.meter.sent = 0
            return
        self.close()
        control_port, control_password = _free_port(), secrets.token_hex(12)
        environment = self._build_environment(control_port, control_password)
        meter = TrafficMeter()
        try:
            server = _RcloneServer(
                self._program("rclone"),
                f"vault:{self._state.location.repository}",
                {**environment, "HTTPS_PROXY": meter.url},
            )
        except OSError:
            meter.close()
            raise
        proxy = VerifyingProxy(
            *(server.port, server.USER, server.password),
            confirm=self._repository.confirm_upload,
            find_obstacle=self._find_obstacle,
            log=self._note,
        )
        if "config" in self._state.repository_files:
            files = self._repository.repository_files()
            proxy.constant_files = {f"/{name}": content for name, content in files.items()}
        environment["RESTIC_REPOSITORY"] = proxy.url
        self._session = _Session(
            *(server, proxy, meter, control_port, control_password, environment)
        )

    def close(self) -> None:
        session, self._session = self._session, None
        if session:
            session.close()

    def close_if_broken(self) -> None:
        if self._session and not self._session.is_running():
            self.close()

    @property
    def _open_session(self) -> _Session:
        if not self._session:
            raise RuntimeError("the engine is not open")
        return self._session

    @property
    def stats(self) -> UploadStats:
        return self._session.proxy.stats if self._session else UploadStats()

    @property
    def obstacle(self) -> str:
        return self._session.proxy.obstacle if self._session else ""

    def transferred(self) -> tuple[int, int]:
        """Bytes that really left for the internet, and bytes whose hash was confirmed."""
        if not self._session:
            return 0, 0
        stats = self.stats
        # Pieces that had to be sent again are not counted twice.
        left = min(stats.sent, self._session.meter.sent) - stats.wasted
        return max(stats.verified_bytes, left), stats.verified_bytes

    def expect_damaged(self, packs: Sequence[str]) -> None:
        self._open_session.proxy.expect_damaged(packs)

    def _program(self, name: str) -> str:
        return os.path.join(self._folders.programs, f"{name}.exe")

    def _build_environment(self, control_port: int, control_password: str) -> dict[str, str]:
        """Keys reach the programs only this way, never through a file or a command line."""
        state = self._state
        if not self._obscured_keys:
            keys = state.keys
            self._obscured_keys = (
                self._obscure(keys.crypt_password),
                self._obscure(keys.crypt_salt),
            )
        password, salt = self._obscured_keys
        environment = {
            **os.environ,
            "RESTIC_PASSWORD": state.keys.restic,
            "RESTIC_PROGRESS_FPS": "1",
            "RESTIC_CACHE_DIR": self._folders.cache,
            "RCLONE_CONFIG": "/notfound",
            "RCLONE_CONFIG_CLOUD_TYPE": "drive",
            "RCLONE_CONFIG_VAULT_TYPE": "crypt",
            "RCLONE_CONFIG_VAULT_REMOTE": self._local_remote or f"cloud:{state.location.folder}",
            "RCLONE_CONFIG_VAULT_PASSWORD": password,
            "RCLONE_CONFIG_VAULT_PASSWORD2": salt,
            "RCLONE_RC": "true",
            "RCLONE_RC_ADDR": f"127.0.0.1:{control_port}",
            "RCLONE_RC_USER": _RcloneServer.USER,
            "RCLONE_RC_PASS": control_password,
            "RCLONE_BWLIMIT": self._bandwidth_limit(),
        }
        for name, value in state.drive.items():
            environment[f"RCLONE_CONFIG_CLOUD_{name.upper()}"] = value
        return environment

    def _obscure(self, secret: str) -> str:
        """rclone wants passwords in its own reversible notation."""
        process = start_process([self._program("rclone"), "obscure", "-"], stdin=subprocess.PIPE)
        return process.communicate(secret.encode())[0].decode().strip()

    # ---------------------------------------------------------------- limits and obstacles

    def _bandwidth_limit(self) -> str:
        limit = self._state.upload_limit if self._own_limit is None else self._own_limit
        if self.share_the_line:
            limit = min(limit or 0.5, 0.5)
        if not limit:
            return "off"
        # upload:download. Reading back is never slowed.
        return f"{max(_SLOWEST_LIMIT_KB, int(limit * 10**6 / 1024))}K:off"

    def use_own_limit(self, limit: float | None) -> None:
        self._own_limit = limit
        self.apply_upload_limit()

    def apply_upload_limit(self) -> None:
        session = self._session
        if not session:
            return
        credentials = f"{_RcloneServer.USER}:{session.control_password}".encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{session.control_port}/core/bwlimit",
            json.dumps({"rate": self._bandwidth_limit()}).encode(),
            {
                "Content-Type": "application/json",
                "Authorization": f"Basic {b64encode(credentials).decode()}",
            },
        )
        # The limit also applies from the next start on, so a failure here can wait.
        with contextlib.suppress(OSError), urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310
            answer.read()

    def _find_obstacle(self) -> str:
        """Asked by the proxy when an upload keeps failing: what is Drive waiting for?"""
        storage = self._repository.storage
        try:
            free = storage.free_bytes()
            if free is not None and free < _ENOUGH_FREE_BYTES:
                return "full"
            probe = self._repository.lock_path(f"extras/probe-{secrets.token_hex(4)}")
            storage.delete(storage.write(probe, secrets.token_bytes(1000)).id)
            return ""
        except DriveError as error:
            return "limit" if error.is_limit else "offline"
        except OSError:
            return "offline"
        except (MissingError, DamagedError, ValueError) as error:
            self._note(f"obstacle: {type(error).__name__}")
            return ""

    # ---------------------------------------------------------------- running restic

    def start(self, *arguments: str, **options: object) -> subprocess.Popen[bytes]:
        command = [self._program("restic"), *_RESTIC_OPTIONS, *arguments]
        environment = self._open_session.environment
        self._restic = start_process(command, env=environment, **options)
        return self._restic

    def run(self, *arguments: str, timeout: float | None = None) -> Result:
        process = self.start(*arguments)
        try:
            output, errors = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            output, errors = process.communicate()
        finally:
            self._restic = None
        return Result(process.returncode, output, errors)

    def follow(
        self,
        *arguments: str,
        stdin: bytes | None = None,
        on_line: OnLine | None = None,
        on_progress: OnProgress | None = None,
        folder: str | None = None,
    ) -> Result:
        """Runs restic and passes on every line, or the numbers in lines like "3 / 25 packs"."""
        options = {"stdin": subprocess.PIPE} if stdin is not None else {}
        process = self.start(*arguments, cwd=folder, **options)
        errors: list[bytes] = []
        stdout, stderr = process.stdout, process.stderr
        assert stdout and stderr  # noqa: S101 - always pipes
        # Read at the same time, or a full pipe would stop restic.
        error_reader = threading.Thread(target=lambda: errors.append(stderr.read()))
        error_reader.start()
        if process.stdin and stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.write(stdin)
                process.stdin.close()
        kept: list[bytes] = []
        for line in stdout:
            if on_line:
                on_line(line)
            elif progress := _PROGRESS.search(line):
                if on_progress:
                    on_progress(int(progress[1]), int(progress[2]))
            else:
                kept.append(line)
        process.wait()
        error_reader.join()
        self._restic = None
        return Result(process.returncode, b"".join(kept[-400:]), errors[0])

    @contextlib.contextmanager
    def pattern_arguments(self, option: str, patterns: Sequence[str]):
        """Patterns as arguments. A list too long for a command line goes through a file."""
        if sum(len(pattern) + len(option) + 4 for pattern in patterns) < _LONGEST_ARGUMENT_LIST:
            yield [part for pattern in patterns for part in (option, pattern)]
            return
        # The names are readable in this file, so it exists only while restic runs.
        path = os.path.join(self._folders.temporary, f"{secrets.token_hex(8)}.tmp")
        with open(path, "w", encoding="utf-8") as file:
            file.writelines(pattern.replace("$", "$$") + "\n" for pattern in patterns)
        try:
            yield [f"{option}-file", path]
        finally:
            remove_if_there(path)

    # ---------------------------------------------------------------- stopping

    def _processes(self) -> list[psutil.Process]:
        found: list[psutil.Process] = []
        for process in (self._restic, self._session and self._session.server.process):
            if process:
                with contextlib.suppress(psutil.Error):
                    parent = psutil.Process(process.pid)
                    found += [parent, *parent.children(recursive=True)]
        return found

    def pause(self, on: bool) -> None:
        for process in self._processes():
            with contextlib.suppress(psutil.Error):
                if on:
                    process.suspend()
                else:
                    process.resume()

    def kill(self) -> None:
        processes = self._processes()
        self._was_killed = True
        for process in processes:
            with contextlib.suppress(psutil.Error):
                process.resume()
                process.kill()
        psutil.wait_procs(processes, 5)

    def remove_stale_locks(self) -> None:
        """Removes locks that a killed restic left behind.

        ``restic unlock`` alone sometimes takes a process that just died for a living one, and every
        later step would then wait for that lock. Locks of other computers and of running programs
        stay.
        """
        locks_folder = self._repository.path_of("locks")
        if not self._was_killed and not self._repository.list_folder(locks_folder):
            return
        self.run("unlock")
        self._was_killed = False
        listed = self.run("list", "locks", "--no-lock").output.decode()
        locks = _LOCK_ID.findall(listed)
        if any(self._is_in_use(lock) for lock in locks):
            self._note("locks: another program uses the vault")
        elif locks:
            self.run("unlock", "--remove-all")

    def _is_in_use(self, lock: str) -> bool:
        try:
            owner = json.loads(self.run("cat", "lock", lock, "--no-lock").output)
            if owner["hostname"].lower() != socket.gethostname().lower():
                return True
            process = psutil.Process(owner["pid"])
            return (
                process.name().lower() == "restic.exe"
                and process.is_running()
                and process.status() != psutil.STATUS_ZOMBIE
            )
        except (ValueError, KeyError, psutil.Error):
            return False  # The lock is gone meanwhile, or its process has ended.


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        return listener.getsockname()[1]
