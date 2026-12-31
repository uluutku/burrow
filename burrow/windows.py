"""The few things that only Windows itself can do or tell."""

import contextlib
import ctypes
import msvcrt
import re
import shutil
import struct
import subprocess
import winreg
from collections.abc import Iterable
from ctypes import wintypes
from typing import IO, Any, NamedTuple, cast

NO_WINDOW = subprocess.CREATE_NO_WINDOW
# For work that takes hours and must not slow down whoever uses the computer meanwhile.
IN_BACKGROUND = NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_INVALID_HANDLE = wintypes.HANDLE(-1).value


class _BasicLimits(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    )


class _ExtendedLimits(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class _RecycleBinInfo(ctypes.Structure):
    _fields_ = (("size", wintypes.DWORD), ("bytes", ctypes.c_int64), ("items", ctypes.c_int64))


class _FileIdDescriptor(ctypes.Structure):
    _fields_ = (
        ("size", wintypes.DWORD),
        ("type", ctypes.c_int),
        ("id", ctypes.c_ulonglong),
        ("extended_id", ctypes.c_ulonglong),
    )


def _declare(name: str, result: Any, *arguments: Any) -> Any:
    function = getattr(_kernel32, name)
    function.restype = result
    function.argtypes = arguments
    return function


_HANDLE, _DWORD, _POINTER = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
_create_job = _declare("CreateJobObjectW", _HANDLE, _POINTER, wintypes.LPCWSTR)
_set_job_limits = _declare(
    "SetInformationJobObject", wintypes.BOOL, _HANDLE, ctypes.c_int, _POINTER, _DWORD
)
_assign_to_job = _declare("AssignProcessToJobObject", wintypes.BOOL, _HANDLE, _HANDLE)
_create_file = _declare(
    *("CreateFileW", _HANDLE, wintypes.LPCWSTR, _DWORD, _DWORD, _POINTER, _DWORD, _DWORD, _HANDLE)
)
_open_file_by_id = _declare(
    *("OpenFileById", _HANDLE, _HANDLE, _POINTER, _DWORD, _DWORD, _POINTER, _DWORD)
)
_final_path = _declare(
    "GetFinalPathNameByHandleW", _DWORD, _HANDLE, wintypes.LPWSTR, _DWORD, _DWORD
)
_close_handle = _declare("CloseHandle", wintypes.BOOL, _HANDLE)
_device_io_control = _declare(
    *("DeviceIoControl", wintypes.BOOL, _HANDLE, _DWORD, _POINTER, _DWORD, _POINTER, _DWORD),
    *(_POINTER, _POINTER),
)


# ---------------------------------------------------------------- processes and power


def _create_kill_on_close_job() -> int:
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = _create_job(None, None)
    extended_limit_information = 9
    size = ctypes.sizeof(limits)
    _set_job_limits(job, extended_limit_information, ctypes.byref(limits), size)
    return job


_job = _create_kill_on_close_job()


def start_process(arguments: list[str], **options: Any) -> subprocess.Popen[bytes]:
    """Starts a hidden program that ends together with Burrow, even if Burrow is killed."""
    options = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "creationflags": NO_WINDOW,
        **options,
    }
    process = cast(subprocess.Popen[bytes], subprocess.Popen(arguments, **options))
    _assign_to_job(_job, int(process._handle))  # type: ignore[attr-defined]
    return process


def keep_awake(on: bool) -> None:
    """The computer stays awake; the screen may still go dark. Counts for the calling thread."""
    continuous, system_required = 0x80000000, 0x00000001
    _kernel32.SetThreadExecutionState(continuous | (system_required if on else 0))


# ---------------------------------------------------------------- disks

_REMOVABLE, _FIXED, _REMOTE = 2, 3, 4


def is_network_drive(path: str) -> bool:
    return _kernel32.GetDriveTypeW(path[:3]) == _REMOTE


def is_fixed_drive(path: str) -> bool:
    return _kernel32.GetDriveTypeW(path[:3]) == _FIXED


class Disk(NamedTuple):
    letter: str
    label: str
    total: int
    free: int


def fixed_disks() -> list[Disk]:
    """The disks inside this computer, with their room."""
    disks = []
    label = ctypes.create_unicode_buffer(261)
    for letter in local_disks():
        root = f"{letter}:\\"
        if not is_fixed_drive(root):
            continue
        label.value = ""
        _kernel32.GetVolumeInformationW(root, label, len(label), None, None, None, None, 0)
        with contextlib.suppress(OSError):
            usage = shutil.disk_usage(root)
            disks.append(Disk(letter, label.value, usage.total, usage.free))
    return disks


def recycle_bin_size(letter: str) -> int:
    """How much lies in the recycle bin of a disk."""
    info = _RecycleBinInfo(ctypes.sizeof(_RecycleBinInfo))
    failed = ctypes.windll.shell32.SHQueryRecycleBinW(f"{letter}:\\", ctypes.byref(info))
    return 0 if failed else info.bytes


def disk_serial(letter: str) -> int | None:
    """The number of the disk behind a drive letter, None when there is none."""
    serial = wintypes.DWORD()
    root = f"{letter}:\\"
    found = _kernel32.GetVolumeInformationW(
        root, None, 0, ctypes.byref(serial), None, None, None, 0
    )
    return serial.value if found else None


def local_disks() -> list[str]:
    letters = [chr(ord("A") + bit) for bit in range(26) if _kernel32.GetLogicalDrives() >> bit & 1]
    return [
        letter
        for letter in letters
        if _kernel32.GetDriveTypeW(f"{letter}:\\") in (_REMOVABLE, _FIXED)
        and disk_serial(letter) is not None
    ]


def paths_by_file_id(letter: str, file_ids: Iterable[int]) -> dict[int, str]:
    """Where the files with these NTFS numbers are now. The recycle bin does not count."""
    found: dict[int, str] = {}
    share_all, open_existing, backup_semantics = 7, 3, 0x02000000
    volume = _create_file(f"{letter}:\\", 0, share_all, None, open_existing, backup_semantics, None)
    if volume == _INVALID_HANDLE:
        return found
    try:
        buffer = ctypes.create_unicode_buffer(4096)
        for file_id in file_ids:
            if not 0 < file_id < 1 << 63:
                continue
            wanted = _FileIdDescriptor(ctypes.sizeof(_FileIdDescriptor), 0, file_id, 0)
            handle = _open_file_by_id(volume, ctypes.byref(wanted), 0, share_all, None, 0)
            if handle == _INVALID_HANDLE:
                continue
            try:
                length = _final_path(handle, buffer, len(buffer), 0)
            finally:
                _close_handle(handle)
            path = buffer.value.removeprefix("\\\\?\\") if 0 < length < len(buffer) else ""
            if path[1:3] == ":\\" and "\\$recycle.bin\\" not in path.lower():
                found[file_id] = path
    finally:
        _close_handle(volume)
    return found


def recycle_bin_capacity(letter: str) -> int:
    """How much the recycle bin of a disk holds. Windows deletes bigger files for good."""
    root = f"{letter}:\\"
    if _kernel32.GetDriveTypeW(root) != _FIXED:
        return 0
    configured = _configured_bin_capacity(root)
    if configured is not None:
        return configured
    # Windows' own rule for a bin whose size was never set: 10% of the first 40 GB, 5% of the rest.
    total = shutil.disk_usage(root).total
    first = 40 << 30
    return int(min(total, first) * 0.1 + max(0, total - first) * 0.05)


def _configured_bin_capacity(root: str) -> int | None:
    name = ctypes.create_unicode_buffer(60)
    if not _kernel32.GetVolumeNameForVolumeMountPointW(root, name, len(name)):
        return None
    volume = re.search(r"\{.*\}", name.value)
    if not volume:
        return None
    settings = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{settings}\{volume[0]}") as key:
            if winreg.QueryValueEx(key, "NukeOnDelete")[0]:
                return 0
            return winreg.QueryValueEx(key, "MaxCapacity")[0] << 20
    except (OSError, TypeError):
        return None


# ---------------------------------------------------------------- sparse files


def make_sparse(file: IO[bytes]) -> None:
    """Only the parts that are written take room on the disk."""
    set_sparse = 0x900C4
    _control_file(file, set_sparse)


def release_range(file: IO[bytes], start: int, end: int) -> None:
    """Gives the room of a part of a sparse file back to the disk."""
    set_zero_data = 0x980C8
    _control_file(file, set_zero_data, struct.pack("<qq", start, end))


def _control_file(file: IO[bytes], code: int, data: bytes = b"") -> None:
    handle = msvcrt.get_osfhandle(file.fileno())
    written = wintypes.DWORD()
    _device_io_control(handle, code, data, len(data), None, 0, ctypes.byref(written), None)
