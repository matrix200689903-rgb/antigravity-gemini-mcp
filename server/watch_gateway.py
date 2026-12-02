"""
Antigravity Gemini MCP Gateway Watchdog (Win32 Zero-Console Edition, v2.0.0):
- Since v2.0 uses the official headless `agy` CLI, the desktop Antigravity IDE no longer needs to stay open.
- By default (`follow_desktop_ide: false`), ensures `gateway.py` stays listening on the configured loopback port whenever `config.json` exists.
- If `follow_desktop_ide: true` is set in `config.json`, starts/stops `gateway.py` alongside `Antigravity.exe`, verifying PID executable name before termination to prevent recycled-PID kills.
"""
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import socket
import subprocess
import sys

GATEWAY_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(GATEWAY_DIR)
GATEWAY_PY = os.path.join(GATEWAY_DIR, "gateway.py")
CONFIG_PATH = os.path.join(GATEWAY_DIR, "config.json")

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_TERMINATE = 0x0001


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def get_process_map() -> dict[int, str]:
    procs: dict[int, str] = {}
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return procs
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            return procs
        while True:
            procs[int(pe.th32ProcessID)] = pe.szExeFile.lower()
            if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                break
    finally:
        kernel32.CloseHandle(snap)
    return procs


def is_gateway_listening(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", port))
        s.close()
        return True
    except Exception:
        return False


def resolve_pythonw_exe() -> str:
    venv_pyw = os.path.join(REPO_ROOT, ".venv", "Scripts", "pythonw.exe")
    if os.path.exists(venv_pyw):
        return venv_pyw
    venv_py = os.path.join(REPO_ROOT, ".venv", "Scripts", "python.exe")
    if os.path.exists(venv_py):
        return venv_py
    sys_pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return sys_pyw if os.path.exists(sys_pyw) else sys.executable


def terminate_gateway_safely(proc_map: dict[int, str]) -> bool:
    pid_file = os.path.join(GATEWAY_DIR, "gateway.pid")
    if not os.path.exists(pid_file):
        return False
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
    except Exception:
        return False

    exe_name = proc_map.get(pid, "")
    if exe_name not in ("python.exe", "pythonw.exe"):
        return False

    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        ctypes.windll.kernel32.TerminateProcess(handle, 0)
        return True
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def main():
    if not os.path.exists(CONFIG_PATH):
        return

    cfg = load_config()
    port = int(cfg.get("port", 18900))
    follow_ide = bool(cfg.get("follow_desktop_ide", False))

    proc_map = get_process_map()
    ide_running = "antigravity.exe" in proc_map.values()
    should_run = ide_running if follow_ide else True
    gw_on = is_gateway_listening(port)

    if should_run and not gw_on:
        exe = resolve_pythonw_exe()
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        subprocess.Popen(
            [exe, GATEWAY_PY],
            cwd=GATEWAY_DIR,
            startupinfo=si,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            close_fds=True,
        )
    elif (not should_run) and gw_on:
        terminate_gateway_safely(proc_map)


if __name__ == "__main__":
    main()
