"""Own subprocesses and their descendants for the lifetime of a run."""
import asyncio
from contextlib import asynccontextmanager, suppress
import os
import signal
import subprocess


def windows_job(pid):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    process = kernel.OpenProcess(0x0101, False, pid)  # SET_QUOTA | TERMINATE
    try:
        if job and process and kernel.AssignProcessToJobObject(job, process):
            return kernel, job
        if job:
            kernel.CloseHandle(job)
    finally:
        if process:
            kernel.CloseHandle(process)
    return None


@asynccontextmanager
async def owned_process(args, **kwargs):
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
               if os.name == "nt" else {"start_new_session": True})
    launch = asyncio.create_task(asyncio.create_subprocess_exec(*args, **options, **kwargs))
    proc = None
    job = None
    try:
        proc = await asyncio.shield(launch)
        if os.name == "nt":
            job = windows_job(proc.pid)
        yield proc
    finally:
        if proc is None:
            proc = await launch
        if job:
            kernel, handle = job
            kernel.TerminateJobObject(handle, 1)
            kernel.CloseHandle(handle)
        elif os.name != "nt":
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
        elif proc.returncode is None:
            # Some restricted parent jobs disallow nested assignment.
            killer = await asyncio.create_subprocess_exec("taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(killer.wait(), 1)
            except asyncio.TimeoutError:
                killer.kill()
                await killer.wait()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 1)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    if os.name == "nt":
                        proc.kill()
                    else:
                        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
