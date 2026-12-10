"""The Windows sandbox for the agent process: an AppContainer with no capabilities, inside a Job Object.

AppContainer is the sandbox Windows itself uses for Store apps and browser tabs. A process started in one:
    - has no network at all unless it is given a network capability (we give it none);
    - cannot open the user's files, the registry hives of the user or other processes; it can read only what has
      been explicitly opened to it. We open, read-only, the Python runtime and the app's own code. Nothing else:
      not the data folder, not the database, not the keychain.
The Job Object ends the process (and anything it started) when the app closes or the run is stopped, and caps its
memory. Both are built into Windows 8 and newer; nothing has to be installed.

Everything here is plain Win32 through ctypes. It is only imported on Windows.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
from ctypes import wintypes as wt
from pathlib import Path

from . import config

PROFILE = "EmailAssistant.AgentSandbox"
MEMORY_LIMIT = 2 * 1024 ** 3

PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
EXTENDED_STARTUPINFO_PRESENT, CREATE_SUSPENDED = 0x00080000, 0x00000004
CREATE_NO_WINDOW, CREATE_UNICODE_ENVIRONMENT = 0x08000000, 0x00000400
STARTF_USESTDHANDLES, HANDLE_FLAG_INHERIT = 0x00000100, 0x00000001
JOB_KILL_ON_CLOSE, JOB_PROCESS_MEMORY, JOB_DIE_ON_ERROR = 0x00002000, 0x00000100, 0x00000400
JobObjectBasicUIRestrictions, JobObjectExtendedLimitInformation = 4, 9
ALREADY_EXISTS = 0x800700B7


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", wt.LPVOID), ("bInheritHandle", wt.BOOL)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
                ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
                ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE),
                ("hStdError", wt.HANDLE)]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD),
                ("dwThreadId", wt.DWORD)]


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [("AppContainerSid", ctypes.c_void_p), ("Capabilities", ctypes.c_void_p),
                ("CapabilityCount", wt.DWORD), ("Reserved", wt.DWORD)]


class BASIC_LIMITS(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in ("r_ops", "w_ops", "o_ops", "r_bytes", "w_bytes", "o_bytes")]


class EXTENDED_LIMITS(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", BASIC_LIMITS), ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


def _dlls():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    a = ctypes.WinDLL("advapi32", use_last_error=True)
    u = ctypes.WinDLL("userenv", use_last_error=True)
    P, H, D, B = ctypes.c_void_p, wt.HANDLE, wt.DWORD, wt.BOOL
    for fn, res, args in [
        (k.CreatePipe, B, [ctypes.POINTER(H), ctypes.POINTER(H), ctypes.POINTER(SECURITY_ATTRIBUTES), D]),
        (k.SetHandleInformation, B, [H, D, D]),
        (k.CloseHandle, B, [H]),
        (k.InitializeProcThreadAttributeList, B, [P, D, D, ctypes.POINTER(ctypes.c_size_t)]),
        (k.UpdateProcThreadAttribute, B, [P, D, ctypes.c_size_t, P, ctypes.c_size_t, P, P]),
        (k.DeleteProcThreadAttributeList, None, [P]),
        (k.CreateProcessW, B, [wt.LPCWSTR, wt.LPWSTR, P, P, B, D, P, wt.LPCWSTR, P, ctypes.POINTER(PROCESS_INFORMATION)]),
        (k.CreateJobObjectW, H, [P, wt.LPCWSTR]),
        (k.SetInformationJobObject, B, [H, ctypes.c_int, P, D]),
        (k.AssignProcessToJobObject, B, [H, H]),
        (k.TerminateJobObject, B, [H, wt.UINT]),
        (k.TerminateProcess, B, [H, wt.UINT]),
        (k.ResumeThread, D, [H]),
        (k.WaitForSingleObject, D, [H, D]),
        (k.GetExitCodeProcess, B, [H, ctypes.POINTER(D)]),
        (k.LocalFree, P, [P]),
        (a.ConvertSidToStringSidW, B, [P, ctypes.POINTER(wt.LPWSTR)]),
        (a.FreeSid, P, [P]),
        (u.CreateAppContainerProfile, ctypes.c_long, [wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, P, D, ctypes.POINTER(P)]),
        (u.DeriveAppContainerSidFromAppContainerName, ctypes.c_long, [wt.LPCWSTR, ctypes.POINTER(P)]),
    ]:
        fn.restype, fn.argtypes = res, args
    return k, a, u


def _fail(what: str) -> OSError:
    return OSError(f"{what} failed (Windows error {ctypes.get_last_error()})")


_ready_lock = threading.Lock()
_ready: tuple[int, str] | None = None      # the container's identity, set up once per run of the app


def container_sid() -> tuple[int, str]:
    """The AppContainer's identity: (pointer for the Windows calls, text form for the access lists)."""
    k, a, u = _dlls()
    sid = ctypes.c_void_p()
    hr = u.CreateAppContainerProfile(PROFILE, "Email Assistant agent sandbox",
                                     "Runs the email agent with no network and no access to files.", None, 0,
                                     ctypes.byref(sid))
    if hr != 0:                                  # it already exists (the usual case after the first start)
        created = hr & 0xFFFFFFFF
        hr = u.DeriveAppContainerSidFromAppContainerName(PROFILE, ctypes.byref(sid))
        if hr != 0 or created != ALREADY_EXISTS and not sid.value:
            raise OSError(f"Windows could not create the AppContainer (error {created:#x})")
    text = wt.LPWSTR()
    if not a.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise _fail("ConvertSidToStringSid")
    value = text.value
    k.LocalFree(text)
    return sid.value, value


def prepare() -> tuple[int, str]:
    """Creates the container and opens the code folders to it, once. Many agent runs start at the same time, and
    Windows does not like the container being created from several threads at once, so this is done under a lock
    and the result is kept."""
    global _ready
    with _ready_lock:
        if _ready is None:
            sid, sid_text = container_sid()
            grant_read(sid_text)
            _ready = (sid, sid_text)
        return _ready


def code_paths() -> list[Path]:
    """What the sandboxed process must be able to read: the Python runtime, its libraries and the app's code."""
    if config.frozen():                        # the one-file build: the program file and its unpacked code only
        return [Path(sys.executable).resolve(), config.app_dir().resolve()]
    wanted = [Path(sys.base_prefix), Path(sys.prefix), config.app_dir(), Path(_python()).parent]
    wanted += [Path(p) for p in sys.path if p and os.path.isdir(p)]
    data = config.data_dir().resolve()
    out: list[Path] = []
    for p in sorted({w.resolve() for w in wanted if w.exists()}, key=lambda x: len(str(x))):
        if p == data or p in data.parents or data in p.parents:    # never the data folder (the saved spaCy model is in it)
            continue
        if not any(str(p).lower().startswith(str(o).lower() + os.sep) or p == o for o in out):
            out.append(p)
    return out


def grant_read(sid_text: str) -> None:
    """Lets the AppContainer read (never write) the code folders. Done once per folder; remembered in the data folder."""
    marker = config.data_dir() / "appcontainer_grants.json"
    try:
        done = json.loads(marker.read_text("utf-8"))
    except (OSError, ValueError):
        done = {}
    changed = False
    for path in code_paths():
        key = str(path).lower()
        if done.get(key) == sid_text:
            continue
        rights = "(OI)(CI)(RX)" if path.is_dir() else "(RX)"        # folders pass the right on to what is inside
        r = subprocess.run(["icacls", str(path), "/grant", f"*{sid_text}:{rights}", "/C", "/Q"],
                           capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            raise OSError(f"could not open {path} to the sandbox for reading: {(r.stderr or r.stdout).strip()[-200:]}")
        done[key] = sid_text
        changed = True
    if changed:
        marker.write_text(json.dumps(done), "utf-8")


def _python() -> str:
    """The real interpreter. Inside a virtual environment sys.executable is a small launcher that starts another
    process; the base interpreter is started directly instead and told where the libraries are."""
    return sys.executable if config.frozen() else getattr(sys, "_base_executable", None) or sys.executable


def _environment(extra: dict) -> str:
    # Only harmless system values are passed on: never API keys or tokens. Windows itself rewrites TEMP, TMP and
    # LOCALAPPDATA to the container's own folders when the process starts, and refuses to start it if they are
    # missing (error 203).
    env = {k: os.environ[k] for k in ("SystemRoot", "windir", "SystemDrive", "ComSpec", "NUMBER_OF_PROCESSORS",
                                      "PROCESSOR_ARCHITECTURE", "OS", "PATHEXT", "TEMP", "TMP", "LOCALAPPDATA",
                                      "APPDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "ProgramData",
                                      "ALLUSERSPROFILE", "PUBLIC", "USERNAME", "USERDOMAIN", "COMPUTERNAME")
           if k in os.environ}
    env["PATH"] = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    env.update(extra)
    if not config.frozen():
        env["PYTHONPATH"] = os.pathsep.join([str(config.app_dir())] + [p for p in sys.path if p and os.path.isdir(p)])
    env["PYTHONNOUSERSITE"] = "1"
    return "".join(f"{k}={v}\0" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0"


class WinProcess:
    """A process running in the AppContainer. Same shape as sandbox.Process."""

    def __init__(self, job, process, stdin, stdout, errors) -> None:
        self.job, self.process, self.stdin, self.stdout, self.errors = job, process, stdin, stdout, errors
        self.k = _dlls()[0]

    def kill(self) -> None:
        if self.job:
            self.k.TerminateJobObject(self.job, 1)

    def wait(self, timeout: float = 10) -> int:
        if self.k.WaitForSingleObject(self.process, int(timeout * 1000)) != 0:
            self.kill()
            self.k.WaitForSingleObject(self.process, 5000)
        code = wt.DWORD()
        self.k.GetExitCodeProcess(self.process, ctypes.byref(code))
        return code.value

    def error_text(self) -> str:
        try:
            self.errors.seek(0)
            return self.errors.read().decode("utf-8", "replace")[-2000:]
        except Exception:
            return ""

    def close(self) -> None:
        for stream in (self.stdin, self.stdout, self.errors):
            try:
                stream.close()
            except Exception:
                pass
        for handle in (self.process, self.job):
            if handle:
                self.k.CloseHandle(handle)
        self.process = self.job = None


def start(inner: list[str], extra_env: dict) -> WinProcess:
    """Starts `inner` (a Python command line) in the AppContainer, with pipes for stdin and stdout."""
    import msvcrt
    k, _a, _u = _dlls()
    sid, _sid_text = prepare()
    if not config.frozen():
        inner = [_python(), *inner[1:]]

    inherit = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
    child_in, parent_out, parent_in, child_out = wt.HANDLE(), wt.HANDLE(), wt.HANDLE(), wt.HANDLE()
    if not k.CreatePipe(ctypes.byref(child_in), ctypes.byref(parent_out), ctypes.byref(inherit), 0):
        raise _fail("CreatePipe")
    if not k.CreatePipe(ctypes.byref(parent_in), ctypes.byref(child_out), ctypes.byref(inherit), 0):
        raise _fail("CreatePipe")
    k.SetHandleInformation(parent_out, HANDLE_FLAG_INHERIT, 0)      # our own ends stay with us
    k.SetHandleInformation(parent_in, HANDLE_FLAG_INHERIT, 0)
    errors = tempfile.TemporaryFile()
    child_err = wt.HANDLE(msvcrt.get_osfhandle(errors.fileno()))
    k.SetHandleInformation(child_err, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)

    caps = SECURITY_CAPABILITIES(sid, None, 0, 0)                    # no capabilities: no network, no libraries
    handles = (wt.HANDLE * 3)(child_in, child_out, child_err)        # the ONLY handles the child receives
    size = ctypes.c_size_t(0)
    k.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    if not k.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)):
        raise _fail("InitializeProcThreadAttributeList")
    job = None
    info = PROCESS_INFORMATION()
    try:
        if not k.UpdateProcThreadAttribute(attributes, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                                           ctypes.byref(caps), ctypes.sizeof(caps), None, None):
            raise _fail("UpdateProcThreadAttribute (AppContainer)")
        if not k.UpdateProcThreadAttribute(attributes, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles,
                                           ctypes.sizeof(handles), None, None):
            raise _fail("UpdateProcThreadAttribute (handles)")
        startup = STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput = child_in, child_out
        startup.StartupInfo.hStdError = child_err
        startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline(inner))
        block = _environment(extra_env)
        environment = (ctypes.c_wchar * len(block))(*block)          # name=value pairs, each ended by a zero
        flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
        if not k.CreateProcessW(None, command, None, None, True, flags, environment, str(config.app_dir()),
                                ctypes.byref(startup), ctypes.byref(info)):
            raise _fail("CreateProcess in the AppContainer")
        job = k.CreateJobObjectW(None, None)
        limits = EXTENDED_LIMITS()
        limits.BasicLimitInformation.LimitFlags = JOB_KILL_ON_CLOSE | JOB_PROCESS_MEMORY | JOB_DIE_ON_ERROR
        limits.ProcessMemoryLimit = MEMORY_LIMIT
        k.SetInformationJobObject(job, JobObjectExtendedLimitInformation, ctypes.byref(limits), ctypes.sizeof(limits))
        ui = wt.DWORD(0xFF)                                          # no clipboard, no desktop, no other windows
        k.SetInformationJobObject(job, JobObjectBasicUIRestrictions, ctypes.byref(ui), ctypes.sizeof(ui))
        if not k.AssignProcessToJobObject(job, info.hProcess):
            k.TerminateProcess(info.hProcess, 1)
            raise _fail("AssignProcessToJobObject")
        k.ResumeThread(info.hThread)
        k.CloseHandle(info.hThread)
    except Exception:
        for handle in (parent_out, parent_in, job, info.hProcess):
            if handle:
                k.CloseHandle(handle)
        errors.close()
        raise
    finally:
        k.DeleteProcThreadAttributeList(attributes)
        k.CloseHandle(child_in)
        k.CloseHandle(child_out)
    stdin = os.fdopen(msvcrt.open_osfhandle(parent_out.value, 0), "w", encoding="utf-8", newline="\n", buffering=1)
    stdout = os.fdopen(msvcrt.open_osfhandle(parent_in.value, os.O_RDONLY), "r", encoding="utf-8", newline="\n")
    return WinProcess(job, info.hProcess, stdin, stdout, errors)


def run_capture(inner: list[str], extra_env: dict, timeout: float = 60) -> str:
    """Runs a short command in the AppContainer and returns what it printed."""
    proc = start(inner, extra_env)
    timer = threading.Timer(timeout, proc.kill)        # a stuck process must not hang the app
    timer.daemon = True
    timer.start()
    try:
        proc.stdin.close()
        out = proc.stdout.read()
        proc.wait(5)
        return out if out.strip() else proc.error_text()
    finally:
        timer.cancel()
        proc.kill()
        proc.close()


def level(probe_command: list[str], judge, extra_env: dict | None = None) -> dict:
    """Health check: really starts a process in the AppContainer and looks at what it could reach."""
    version = sys.getwindowsversion()
    if (version.major, version.minor) < (6, 2):
        return {"state": "fail", "name": "none", "detail": "This Windows version has no AppContainer (Windows 8 or "
                                                           "newer is needed)."}
    try:
        # the same environment an agent run gets, so the one-file build reuses its unpacked code here as well
        ok, why = judge(run_capture(probe_command, extra_env or {}, timeout=60))
    except Exception as exc:
        return {"state": "fail", "name": "none", "detail": f"The AppContainer sandbox could not start: {exc}"}
    if not ok:
        return {"state": "fail", "name": "none", "detail": f"The AppContainer started but is not tight: {why}"}
    return {"state": "ok", "name": "AppContainer + Job Object",
            "detail": f"AppContainer with no capabilities, inside a Job Object: on. Checked just now: {why}. "
                      "The agent runs inside it."}
