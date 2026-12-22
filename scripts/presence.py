"""Discord Rich Presence for the whole Claude Code app.

Every session runs a copy of this script; a file lock lets one copy own the
Discord connection while the others wait to take over. The owner reads the
small heartbeat files the sessions write, shows the most recently active chat,
and totals today's tokens and app time. Standard library only.
"""

import ctypes
import glob
import json
import os
import socket
import struct
import sys
import time
import uuid
from datetime import datetime

OP_HANDSHAKE, OP_FRAME, OP_CLOSE = 0, 1, 2
POLL_SECONDS = 2
MIN_SEND_GAP = 4  # Discord allows 5 activity updates per 20 seconds.
RETRY_SECONDS = 15
STALE_SECONDS = 150
TOKENS_EVERY = 30
SAVE_EVERY = 15
MAX_TICK = 30  # A longer gap between two polls means the computer slept.
EXIT_AFTER = 180

STATES = {
    "thinking": "Thinking",
    "tools": "Running tools",
    "waiting": "Waiting for you",
    "idle": "Idle",
}


def log(msg):
    print(msg, flush=True)


# --- single owner ----------------------------------------------------------

def try_lock(path):
    f = open(path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


# --- Discord IPC -----------------------------------------------------------

class Pipe:
    def __init__(self):
        self.f = None
        self.sock = None

    def open(self):
        if sys.platform == "win32":
            for i in range(10):
                try:
                    self.f = open(rf"\\.\pipe\discord-ipc-{i}", "r+b", buffering=0)
                    return
                except OSError:
                    continue
        else:
            bases = [os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP")] + ["/tmp"]
            for base in filter(None, bases):
                for sub in ("", "app/com.discordapp.Discord", "snap.discord"):
                    for i in range(10):
                        path = os.path.join(base, sub, f"discord-ipc-{i}")
                        if not os.path.exists(path):
                            continue
                        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        try:
                            s.connect(path)
                            self.sock = s
                            return
                        except OSError:
                            s.close()
        raise OSError("Discord is not running")

    def write(self, data):
        if self.f:
            self.f.write(data)
            self.f.flush()
        else:
            self.sock.sendall(data)

    def read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.f.read(n - len(buf)) if self.f else self.sock.recv(n - len(buf))
            if not chunk:
                raise OSError("pipe closed")
            buf += chunk
        return buf

    def close(self):
        for h in (self.f, self.sock):
            try:
                if h:
                    h.close()
            except OSError:
                pass
        self.f = self.sock = None


def send(pipe, op, payload):
    body = json.dumps(payload).encode()
    pipe.write(struct.pack("<II", op, len(body)) + body)
    reply_op, length = struct.unpack("<II", pipe.read(8))
    reply = json.loads(pipe.read(length))
    if reply_op == OP_CLOSE:
        raise RuntimeError(reply.get("message", "Discord closed the connection"))
    if reply.get("evt") == "ERROR":
        raise RuntimeError(reply.get("data", {}).get("message", "Discord returned an error"))
    return reply


def set_activity(pipe, activity):
    send(pipe, OP_FRAME, {
        "cmd": "SET_ACTIVITY",
        "args": {"pid": os.getpid(), "activity": activity},
        "nonce": str(uuid.uuid4()),
    })


# --- sessions --------------------------------------------------------------

def number(value):
    return float(value) if isinstance(value, (int, float)) else 0.0


class Sessions:
    """The chats that are open now, read from their heartbeat files."""

    def __init__(self, run_dir):
        self.run_dir = run_dir
        self.last_good = {}
        self.last_poll = self.last_seen = time.time()
        self.trust_until = 0.0

    def poll(self):
        now = time.time()
        # After sleep every heartbeat looks old, so give the chats time to write a new one.
        if now - self.last_poll > MAX_TICK:
            self.trust_until = now + STALE_SECONDS
            self.last_seen = now
        self.last_poll = now

        good = {}
        for path in glob.glob(os.path.join(self.run_dir, "*.json")):
            try:
                with open(path, encoding="utf-8") as f:
                    s = json.load(f)
            except (OSError, ValueError):
                s = self.last_good.get(path)  # caught in the middle of a write
            if not isinstance(s, dict):
                continue
            is_stale = now - number(s.get("heartbeat")) / 1000 > STALE_SECONDS
            if s.get("closed") or (is_stale and now >= self.trust_until):
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            good[path] = s
        self.last_good = good
        if good:
            self.last_seen = now
        return list(good.values())

    def are_gone(self):
        return time.time() - self.last_seen > EXIT_AFTER


def is_private(run_dir, session_id):
    try:
        with open(os.path.join(run_dir, "private", str(session_id)), encoding="utf-8") as f:
            return f.read().strip() != "off"
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True  # When in doubt, do not show the title.


class Titles:
    def __init__(self, projects_dir):
        self.projects_dir = projects_dir
        self.cache = {}

    def get(self, session_id):
        if not isinstance(session_id, str) or not session_id.replace("-", "").isalnum():
            return None
        paths = glob.glob(os.path.join(self.projects_dir, "*", f"{session_id}.jsonl"))
        if not paths:
            return None
        path = paths[0]
        offset, custom, ai = self.cache.get(path, (0, None, None))
        try:
            size = os.path.getsize(path)
            if size < offset:
                offset, custom, ai = 0, None, None
            if size > offset:
                with open(path, "rb") as f:
                    f.seek(offset)
                    for line in f:
                        if not line.endswith(b"\n"):
                            break
                        offset += len(line)
                        if b'"custom-title"' not in line and b'"ai-title"' not in line:
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(row, dict):
                            continue
                        if row.get("type") == "custom-title" and isinstance(row.get("customTitle"), str):
                            custom = row["customTitle"]
                        elif row.get("type") == "ai-title" and isinstance(row.get("aiTitle"), str):
                            ai = row["aiTitle"]
        except OSError:
            pass
        self.cache[path] = (offset, custom, ai)
        return custom or ai


# --- time today ------------------------------------------------------------

def awake_clock():
    """Seconds since boot without the time the computer slept."""
    if sys.platform == "win32":
        ticks = ctypes.c_ulonglong()
        ctypes.windll.kernel32.QueryUnbiasedInterruptTime(ctypes.byref(ticks))
        return ticks.value / 1e7
    return time.clock_gettime(getattr(time, "CLOCK_UPTIME_RAW", time.CLOCK_MONOTONIC))


def app_started_at():
    """When the Claude app that runs this helper opened, or None if unknown."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD), ("heap", ctypes.c_size_t),
                    ("module", w.DWORD), ("threads", w.DWORD), ("parent", w.DWORD), ("priority", w.LONG),
                    ("flags", w.DWORD), ("exe", w.WCHAR * 260)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = k.OpenProcess.restype = w.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
    k.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
    k.CloseHandle.argtypes = [w.HANDLE]

    def created(pid):
        handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        times = [w.FILETIME() for _ in range(4)]
        ok = k.GetProcessTimes(handle, *map(ctypes.byref, times))
        k.CloseHandle(handle)
        return ((times[0].dwHighDateTime << 32) + times[0].dwLowDateTime) / 1e7 - 11644473600 if ok else None

    procs = {}
    snapshot = k.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    entry = Entry(size=ctypes.sizeof(Entry))
    more = k.Process32FirstW(snapshot, ctypes.byref(entry))
    while more:
        procs[entry.pid] = (entry.parent, entry.exe.lower())
        more = k.Process32NextW(snapshot, ctypes.byref(entry))
    k.CloseHandle(snapshot)

    pid, found, child_time = os.getpid(), None, time.time()
    while pid in procs:
        parent, exe = procs[pid]
        at = created(pid)
        if at is None or at > child_time:  # a reused process ID, not the real parent
            break
        if exe == "claude.exe":
            found = at
        elif found is not None:
            break
        pid, child_time = parent, at
    return found


class TodayTime:
    """How long Claude was open today, over all chats and all restarts of the app."""

    def __init__(self, path, app_start):
        self.path = path
        self.app_start = app_start
        self.anchor = None
        self.next_save = 0.0
        self.wall, self.awake = time.time(), awake_clock()
        self.day, self.total = self.today(), 0.0
        self.resume()

    def today(self):
        return datetime.fromtimestamp(self.wall).date().isoformat()

    def midnight(self):
        return datetime.combine(datetime.fromtimestamp(self.wall).date(), datetime.min.time()).timestamp()

    def resume(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        if saved.get("day") == self.day:
            self.total = number(saved.get("total"))
        if self.app_start is None:
            return
        # The app can be open while no chat runs a helper. Count that time too,
        # but only from this start of the app and only while the computer was awake.
        gap = self.wall - max(number(saved.get("wall")), self.app_start, self.midnight())
        awake = self.awake - number(saved.get("awake"))
        self.total += max(0.0, min(gap, awake if awake >= 0 else self.awake))

    def tick(self, is_open):
        wall, awake = time.time(), awake_clock()
        passed = awake - self.awake
        self.wall, self.awake = wall, awake
        if self.today() != self.day:
            self.day, self.total, self.anchor = self.today(), 0.0, None
            passed = min(passed, wall - self.midnight())
        if is_open and 0 < passed <= MAX_TICK:
            self.total += passed
        if time.monotonic() >= self.next_save:
            self.save()
            self.next_save = time.monotonic() + SAVE_EVERY

    def save(self):
        temp = f"{self.path}.tmp"
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump({"day": self.day, "total": self.total, "wall": self.wall, "awake": self.awake}, f)
            os.replace(temp, self.path)
        except OSError as err:
            log(f"time today: {err}")

    def start(self):
        """The start time that makes Discord's timer read today's total."""
        start = int(self.wall - self.total)
        if self.anchor is None or abs(start - self.anchor) > 2:
            self.anchor = start
        return self.anchor


# --- tokens today ----------------------------------------------------------

class TodayTokens:
    """Totals every response since local midnight, reading each transcript once."""

    # Cache reads are left out: each request reads the full chat again, which hides the real use.
    FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens")

    def __init__(self, projects_dir):
        self.projects_dir = projects_dir
        self.day = None
        self.offsets = {}
        self.seen = set()
        self.total = 0

    def update(self):
        today = datetime.now().date()
        if today != self.day:
            self.day, self.offsets, self.seen, self.total = today, {}, set(), 0
        midnight = datetime.combine(today, datetime.min.time()).timestamp()
        for path in glob.glob(os.path.join(self.projects_dir, "**", "*.jsonl"), recursive=True):
            try:
                if os.path.getmtime(path) < midnight:
                    continue
                size = os.path.getsize(path)
            except OSError:
                continue
            start = self.offsets.get(path, 0)
            if size < start:
                start = 0
            if size == start:
                continue
            with open(path, "rb") as f:
                f.seek(start)
                data = f.read()
            end = data.rfind(b"\n") + 1
            self.offsets[path] = start + end
            for raw in data[:end].splitlines():
                if b'"usage"' not in raw or b'"assistant"' not in raw:
                    continue
                self.add(raw, midnight)
        return self.total

    def add(self, raw, midnight):
        try:
            row = json.loads(raw)
        except ValueError:
            return
        if not isinstance(row, dict):
            return
        m = row.get("message")
        if not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
            return
        stamp = row.get("timestamp")
        try:
            at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return
        if at < midnight:
            return
        key = m.get("id") or row.get("requestId")
        if key:
            if key in self.seen:
                return
            self.seen.add(key)
        u = m["usage"]
        self.total += sum(u.get(k) for k in self.FIELDS if isinstance(u.get(k), (int, float)))


def compact(n):
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}K"
    return str(int(n))


# --- main ------------------------------------------------------------------

def build_activity(session, title, tokens, image_base, started, hide_title=False):
    name = session.get("state") if session.get("state") in STATES else "idle"
    details = (title or "Untitled chat")[:128]
    if len(details) < 2:
        details = f"{details}  "
    activity = {
        "details": details,
        "state": f"{compact(tokens)} tokens today · {STATES[name]}"[:128],
        "timestamps": {"start": started},
        "assets": {
            "large_image": f"{image_base}/large.png",
            "large_text": "Claude Code",
            "small_image": f"{image_base}/{name}.png",
            "small_text": STATES[name],
        },
    }
    if hide_title:
        del activity["details"]
    return activity


def own(client_id, run_dir, projects_dir, image_base, chats):
    pipe = Pipe()
    today = TodayTime(os.path.join(run_dir, "time-today"), app_started_at())
    titles = Titles(projects_dir)
    tokens = TodayTokens(projects_dir)
    connected = False
    sent = "unset"
    last_send = 0.0
    next_try = 0.0
    next_tokens = 0.0
    total = 0

    while True:
        if time.monotonic() >= next_tokens:
            try:
                total = tokens.update()
            except OSError as err:
                log(f"token scan: {err}")
            next_tokens = time.monotonic() + TOKENS_EVERY

        sessions = chats.poll()
        today.tick(is_open=bool(sessions))
        if chats.are_gone():
            pipe.close()
            log("no live sessions")
            return

        if not connected and time.monotonic() >= next_try:
            try:
                pipe.open()
                send(pipe, OP_HANDSHAKE, {"v": 1, "client_id": client_id})
                connected, sent = True, "unset"
                log("connected")
            except (OSError, RuntimeError, ValueError, struct.error) as err:
                pipe.close()
                next_try = time.monotonic() + RETRY_SECONDS
                log(f"waiting: {err}")

        if connected:
            activity = None
            if sessions:
                viewed = [s for s in sessions if s.get("isViewed")]
                active = max(viewed or sessions, key=lambda s: number(s.get("lastActive")))
                chat = active.get("sessionId")
                hide = is_private(run_dir, chat)
                title = None if hide else titles.get(chat)
                activity = build_activity(active, title, total, image_base, today.start(), hide)
            if activity != sent and time.monotonic() - last_send >= MIN_SEND_GAP:
                try:
                    set_activity(pipe, activity)
                    sent, last_send = activity, time.monotonic()
                except (OSError, RuntimeError, ValueError, struct.error) as err:
                    pipe.close()
                    connected = False
                    next_try = time.monotonic() + RETRY_SECONDS
                    log(f"lost: {err}")

        time.sleep(POLL_SECONDS)


def main():
    client_id, run_dir, projects_dir, image_base = sys.argv[1:5]
    image_base = image_base.rstrip("/")
    os.makedirs(run_dir, exist_ok=True)
    chats = Sessions(run_dir)
    while True:
        lock = try_lock(os.path.join(run_dir, "helper.lock"))
        if lock:
            log("owner")
            try:
                own(client_id, run_dir, projects_dir, image_base, chats)
            finally:
                lock.close()
            return
        chats.poll()
        if chats.are_gone():
            return
        time.sleep(5)


if __name__ == "__main__":
    main()
