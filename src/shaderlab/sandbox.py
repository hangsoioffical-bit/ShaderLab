"""Bounded worker processes.

Every external tool (DXC, the D3D12 runner) runs in its own process inside a
Windows Job Object that enforces:

* a wall-clock timeout (the whole job is terminated on expiry),
* a per-process committed-memory limit,
* a limit of one active process (workers cannot spawn children),
* kill-on-close, so nothing outlives the orchestrator,
* a minimal environment block (no user secrets are inherited).

The process is created suspended and only resumed after it has been assigned
to the job, so there is no window in which it runs unconstrained.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes as wt
from dataclasses import dataclass
from pathlib import Path

if sys.platform != "win32":  # pragma: no cover - ShaderLab v0.1 is Windows-only
    raise ImportError("shaderlab.sandbox requires Windows")

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
TIMEOUT_EXIT_CODE = 0x5E0A  # arbitrary, recognisable exit code for killed jobs


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_ulonglong)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", wt.DWORD),
        ("TotalProcesses", wt.DWORD),
        ("ActiveProcesses", wt.DWORD),
        ("TotalTerminatedProcesses", wt.DWORD),
    ]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
_k32.CreateJobObjectW.restype = wt.HANDLE
_k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
_k32.SetInformationJobObject.restype = wt.BOOL
_k32.QueryInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p]
_k32.QueryInformationJobObject.restype = wt.BOOL
_k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
_k32.AssignProcessToJobObject.restype = wt.BOOL
_k32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
_k32.TerminateJobObject.restype = wt.BOOL
_k32.CloseHandle.argtypes = [wt.HANDLE]
_k32.CloseHandle.restype = wt.BOOL
_ntdll.NtResumeProcess.argtypes = [wt.HANDLE]
_ntdll.NtResumeProcess.restype = ctypes.c_long


@dataclass
class ProcResult:
    argv: list[str]
    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    wall_ms: float
    peak_memory_bytes: int | None
    cpu_user_ms: float | None
    cpu_kernel_ms: float | None
    memory_limit_bytes: int

    @property
    def memory_limit_suspected(self) -> bool:
        """Heuristic: peak commit reached the limit and the process failed."""
        if self.returncode in (0, None) or self.peak_memory_bytes is None:
            return False
        return self.peak_memory_bytes >= int(self.memory_limit_bytes * 0.97)


def minimal_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """A small environment block: enough for Windows DLL loading, nothing else."""
    keep = ("SystemRoot", "windir", "SystemDrive", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
            # NVML (nvidia-smi) fails to initialise without ProgramFiles; these are not secrets.
            "ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    system_root = env.get("SystemRoot", r"C:\Windows")
    env["PATH"] = os.pathsep.join([str(Path(system_root) / "System32"), system_root])
    tmp = os.environ.get("TEMP") or os.environ.get("TMP")
    if tmp:
        env["TEMP"] = env["TMP"] = tmp
    if extra:
        env.update(extra)
    return env


def run_bounded(
    argv: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    memory_bytes: int,
    env: dict[str, str] | None = None,
) -> ProcResult:
    """Run ``argv`` under a Job Object with time and memory limits."""
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    try:
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
            | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        )
        info.BasicLimitInformation.ActiveProcessLimit = 1
        info.ProcessMemoryLimit = memory_bytes
        if not _k32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")

        start = time.perf_counter()
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env if env is not None else minimal_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW,
        )
        handle = wt.HANDLE(int(proc._handle))  # noqa: SLF001 - documented CPython attribute on Windows
        if not _k32.AssignProcessToJobObject(job, handle):
            err = ctypes.get_last_error()
            proc.kill()
            proc.communicate()
            raise OSError(err, "AssignProcessToJobObject failed")
        status = _ntdll.NtResumeProcess(handle)
        if status != 0:
            proc.kill()
            proc.communicate()
            raise OSError(status, "NtResumeProcess failed")

        timed_out = False
        try:
            out, err = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _k32.TerminateJobObject(job, TIMEOUT_EXIT_CODE)
            out, err = proc.communicate()
        wall_ms = (time.perf_counter() - start) * 1000.0

        peak = None
        q = _ExtendedLimit()
        if _k32.QueryInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(q), ctypes.sizeof(q), None):
            peak = int(q.PeakProcessMemoryUsed)
        user_ms = kernel_ms = None
        acct = _Accounting()
        if _k32.QueryInformationJobObject(job, JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION, ctypes.byref(acct), ctypes.sizeof(acct), None):
            user_ms = acct.TotalUserTime / 10_000.0  # 100 ns units
            kernel_ms = acct.TotalKernelTime / 10_000.0
        return ProcResult(
            argv=list(argv),
            returncode=None if timed_out else proc.returncode,
            stdout=out or b"",
            stderr=err or b"",
            timed_out=timed_out,
            wall_ms=wall_ms,
            peak_memory_bytes=peak,
            cpu_user_ms=user_ms,
            cpu_kernel_ms=kernel_ms,
            memory_limit_bytes=memory_bytes,
        )
    finally:
        _k32.CloseHandle(job)
