"""
Cloudflare Tunnel Self-Healing Watchdog for Windows (Zero-Console Win32 API)
- Forces HTTP/2 (TCP) to avoid UDP/QUIC throttling or drops on restricted networks
- Probes http://127.0.0.1:20241/ready to detect zombie processes (alive PID with 0 readyConnections)
- Automatically terminates zombie tunnels and rotates across 20 official Cloudflare Tunnel edge IPs
  (10 dual-region active pairs + 1 auto-discovery slot), bypassing local Fake-IP DNS hijacking
- Configure via env vars CLOUDFLARED_EXE / CLOUDFLARED_TUNNEL or edit defaults below
"""
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import shutil
import subprocess
import time
import urllib.request


def _resolve_cf_exe() -> str:
    env_val = os.environ.get("CLOUDFLARED_EXE", "").strip()
    if env_val:
        return env_val
    which_hit = shutil.which("cloudflared") or shutil.which("cloudflared.exe")
    if which_hit:
        return which_hit
    local_bin = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser(r"~\AppData\Local")), "cloudflared", "cloudflared.exe")
    if os.path.exists(local_bin):
        return local_bin
    return "cloudflared"


CF_EXE = _resolve_cf_exe()
TUNNEL_NAME = os.environ.get("CLOUDFLARED_TUNNEL", "agy-remote")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "cloudflared_state.json")
LOG_FILE = os.path.join(BASE_DIR, "cloudflared_watch.log")
METRICS_ADDR = "127.0.0.1:20241"
READY_URL = f"http://{METRICS_ADDR}/ready"
GRACE_SECONDS = 30  # Grace period after launch before judging unhealthy

# Official Cloudflare Tunnel edge IP pool (region1.v2.argotunnel.com + region2.v2.argotunnel.com)
REGION1_IPS = [
    "198.41.192.57", "198.41.192.47", "198.41.192.77", "198.41.192.27", "198.41.192.167",
    "198.41.192.227", "198.41.192.67", "198.41.192.107", "198.41.192.37", "198.41.192.7",
]
REGION2_IPS = [
    "198.41.200.33", "198.41.200.43", "198.41.200.63", "198.41.200.13", "198.41.200.113",
    "198.41.200.193", "198.41.200.233", "198.41.200.73", "198.41.200.53", "198.41.200.23",
]
# Slot 0 = auto discovery; Slots 1..10 = dual-region direct edge IP pairs (port 7844 TCP)
EDGE_SLOTS = [None] + [(REGION1_IPS[i], REGION2_IPS[i]) for i in range(min(len(REGION1_IPS), len(REGION2_IPS)))]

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


def log(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}\n"
    try:
        lines = []
        if os.path.exists(LOG_FILE):
            with open(LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()[-199:]
        lines.append(line)
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except Exception:
        pass


def load_state() -> dict:
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {"slot": 1, "last_start": 0.0, "fail_streak": 0}


def save_state(state: dict):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def get_cloudflared_pids() -> list[int]:
    pids = []
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return pids
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            return pids
        while True:
            if pe.szExeFile.lower() == "cloudflared.exe":
                pids.append(pe.th32ProcessID)
            if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                break
    finally:
        kernel32.CloseHandle(snap)
    return pids


def kill_pids(pids: list[int]):
    kernel32 = ctypes.windll.kernel32
    for pid in pids:
        h = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if h:
            try:
                kernel32.TerminateProcess(h, 1)
            finally:
                kernel32.CloseHandle(h)


def check_ready() -> tuple[bool, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(READY_URL, timeout=4) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(body)
            ready_conns = int(data.get("readyConnections", 0))
            if resp.status == 200 and ready_conns > 0:
                return True, f"readyConnections={ready_conns}"
            return False, f"status={resp.status} readyConnections={ready_conns}"
    except Exception as e:
        return False, str(e)


def launch_tunnel(slot_idx: int):
    slot_idx = slot_idx % len(EDGE_SLOTS)
    pair = EDGE_SLOTS[slot_idx]
    cmd = [
        CF_EXE,
        "tunnel",
        "--protocol", "http2",
        "--edge-ip-version", "4",
        "--metrics", METRICS_ADDR,
    ]
    if pair is not None:
        cmd.extend(["--edge", f"{pair[0]}:7844", "--edge", f"{pair[1]}:7844"])
        label = f"slot#{slot_idx} ({pair[0]}, {pair[1]})"
    else:
        label = "slot#0 (auto)"
    cmd.extend(["run", TUNNEL_NAME])

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    subprocess.Popen(
        cmd,
        startupinfo=si,
        creationflags=subprocess.CREATE_NO_WINDOW,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        close_fds=True,
    )
    log(f"Launched cloudflared with {label}")


def main():
    state = load_state()
    pids = get_cloudflared_pids()
    now = time.time()

    if not pids:
        slot = int(state.get("slot", 1)) % len(EDGE_SLOTS)
        launch_tunnel(slot)
        state["slot"] = slot
        state["last_start"] = now
        state["fail_streak"] = 0
        save_state(state)
        return

    ok, detail = check_ready()
    if ok:
        if state.get("fail_streak", 0) > 0:
            log(f"Recovered healthy: {detail}")
            state["fail_streak"] = 0
            save_state(state)
        return

    last_start = float(state.get("last_start", 0.0))
    if now - last_start < GRACE_SECONDS:
        return

    fail_streak = int(state.get("fail_streak", 0)) + 1
    state["fail_streak"] = fail_streak
    log(f"Unhealthy (streak={fail_streak}, pids={pids}): {detail}")

    kill_pids(pids)
    time.sleep(1.0)
    next_slot = (int(state.get("slot", 1)) + 1) % len(EDGE_SLOTS)
    launch_tunnel(next_slot)
    state["slot"] = next_slot
    state["last_start"] = time.time()
    save_state(state)


if __name__ == "__main__":
    main()
