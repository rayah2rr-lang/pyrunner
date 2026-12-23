#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
مشغّل بايثون — a Telegram bot that runs Python code and reports the result.

Design goals, in order:
  1. Every run is isolated: its own directory, its own scrubbed environment,
     hard rlimits, a hard wall-clock limit, and the whole process group killed
     on timeout. It never sees the bot token, the vault or any other bot's data.
  2. The answer is complete: stdout, stderr, exit code, duration, and any file
     the script produced, plus the full log as a downloadable file when the
     output is longer than a message.
  3. Nothing is faked: if a model is unavailable the bot says so and /run still
     works without one.

Stdlib only, so it runs on a bare python:3.x image.
"""

import difflib
import html
import json
import os
import re
import resource
import shutil
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

try:                       # durable state lives in store.py; the bot runs without it
    import store
except Exception:          # noqa: BLE001
    store = None

# --------------------------------------------------------------------------- #
# Configuration (all through the environment; nothing secret lives in the code)
# --------------------------------------------------------------------------- #

def _env(name, default=None):
    v = os.environ.get(name)
    return default if v is None or v == "" else v


def _env_int(name, default):
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


TOKEN = _env("PYRUN_BOT_TOKEN", "")
OWNER_ID = _env_int("PYRUN_OWNER_ID", 0)
PUBLIC = _env("PYRUN_PUBLIC", "0") == "1"

DATA_DIR = _env("PYRUN_DATA", os.path.join(tempfile.gettempdir(), "pyrunner"))
TIME_LIMIT = _env_int("PYRUN_TIME_LIMIT", 60)          # seconds, wall clock
CPU_LIMIT = _env_int("PYRUN_CPU_LIMIT", 60)            # seconds of CPU
MEM_MB = _env_int("PYRUN_MEM_MB", 512)                 # address space per run
FILE_MB = _env_int("PYRUN_FILE_MB", 10)                # max size of one file
MAX_OUTPUT = _env_int("PYRUN_MAX_OUTPUT", 3200)        # chars kept in a message
MAX_RUN_FILES = _env_int("PYRUN_MAX_RUN_FILES", 3)     # files sent back per run
UPLOAD_MAX_MB = _env_int("PYRUN_UPLOAD_MB", 20)
QUOTA_PER_HOUR = _env_int("PYRUN_QUOTA_HOUR", 60)      # runs per user per hour
MAX_CONCURRENT_PER_USER = 1
PIP_TIMEOUT = _env_int("PYRUN_PIP_TIMEOUT", 240)
SANDBOX = _env("PYRUN_SANDBOX", "auto")                # auto | bwrap | rlimit
RUN_UID = _env_int("PYRUN_UID", 0)                     # drop to this uid if root
ALLOW_NET = _env("PYRUN_ALLOW_NET", "1") == "1"
BOT_USERNAME = _env("PYRUN_BOT_USERNAME", "")
WEB_URL = _env("PYRUN_WEB_URL", "")
WEB_PORT = _env_int("PYRUN_WEB_PORT", 0)
PUBLIC_URL = _env("PYRUN_PUBLIC_URL", "") or _env("RENDER_EXTERNAL_URL", "")
KEEPALIVE_SECONDS = _env_int("PYRUN_KEEPALIVE_SECONDS", 600)
ALLOW_APT = _env("PYRUN_ALLOW_APT", "1") == "1"
APT_ALLOWED = {"ffmpeg", "imagemagick", "poppler-utils", "jq", "curl", "wget",
               "tesseract-ocr", "graphviz", "antiword", "catdoc", "p7zip-full",
               "libreoffice-writer", "fonts-dejavu-core", "unzip", "zlib1g-dev"}

LLM_ORDER = [p.strip() for p in _env("PYRUN_LLM_ORDER", "openrouter,cloudflare,huggingface,gemini,groq,pollinations").split(",") if p.strip()]
POLLINATIONS_MODEL = _env("PYRUN_POLLINATIONS_MODEL", "openai")
OPENROUTER_KEY = _env("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = _env("PYRUN_OPENROUTER_MODEL", "deepseek/deepseek-chat-v3-0324:free")
CF_ACCOUNT = _env("CF_ACCOUNT_ID", "")
CF_TOKEN = _env("CF_API_TOKEN", "")
CF_MODEL = _env("PYRUN_CF_MODEL", "@cf/meta/llama-3.1-8b-instruct")
HF_TOKEN = _env("HF_TOKEN", "")
HF_MODEL = _env("PYRUN_HF_MODEL", "Qwen/Qwen2.5-Coder-32B-Instruct")
GEMINI_KEY = _env("GEMINI_API_KEY", "")
GEMINI_MODEL = _env("PYRUN_GEMINI_MODEL", "gemini-2.0-flash")
GROQ_KEY = _env("GROQ_API_KEY", "")
GROQ_MODEL = _env("PYRUN_GROQ_MODEL", "llama-3.3-70b-versatile")

START_TS = time.time()

# --------------------------------------------------------------------------- #
# Telegram API
# --------------------------------------------------------------------------- #

def tg(method, **params):
    """Call a Telegram Bot API method. Returns the parsed result."""
    url = "https://api.telegram.org/bot%s/%s" % (TOKEN, method)
    data = None
    if params:
        data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                payload = json.loads(r.read().decode("utf-8"))
            if not payload.get("ok"):
                raise RuntimeError(payload.get("description", "telegram error"))
            return payload.get("result")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            if attempt == 2:
                log("tg %s failed: %s %s" % (method, e, body))
                return None
            time.sleep(1.0)
        except (urllib.error.URLError, socket.timeout, RuntimeError) as e:
            if attempt == 2:
                log("tg %s failed: %s" % (method, e))
                return None
            time.sleep(1.5 * (attempt + 1))


def tg_send_file(method, chat_id, path, caption="", reply_to=None, field="document"):
    """Multipart upload of one file (sendDocument)."""
    boundary = "----pyrun" + uuid.uuid4().hex
    parts = []

    def add(name, value):
        parts.append(
            ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value)).encode("utf-8")
        )

    add("chat_id", str(chat_id))
    if caption:
        add("caption", caption)
    if reply_to:
        add("reply_to_message_id", str(reply_to))
    filename = os.path.basename(path)
    with open(path, "rb") as fh:
        blob = fh.read()
    parts.append(
        ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
         "Content-Type: application/octet-stream\r\n\r\n" % (boundary, field, filename)).encode("utf-8")
    )
    parts.append(blob)
    parts.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/%s" % (TOKEN, method),
        data=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary},
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read().decode("utf-8")).get("result")
    except Exception as e:  # noqa: BLE001 - a failed upload must not kill the reply
        log("upload failed: %s" % e)
        return None


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


# --------------------------------------------------------------------------- #
# Telegram account toolkit (telegram_toolkit.py) — runs as a child process
# --------------------------------------------------------------------------- #

TOOLKIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telegram_toolkit.py")
TG_DIR = os.path.join(DATA_DIR, "tg")
TG_TIMEOUT = _env_int("PYRUN_TG_TIMEOUT", 180)

TG_HELP = ("<b>أوامر تيليجرام</b> (بحسابك إنت، مش البوت)\n"
           "<code>/tg me</code> — معلومات حسابك\n"
           "<code>/tg chats --limit 20</code> — قائمة الشاتات\n"
           "<code>/tg last @user --limit 10</code> — آخر رسائل\n"
           "<code>/tg send @user النص</code> — تبعت رسالة\n"
           "<code>/tg search-username name</code> — بحث بيوزر\n"
           "<code>/tg search-phone +2010...</code> — بحث برقم\n"
           "<code>/tg export @user --limit 200</code> — تصدير محادثة\n"
           "<code>/tg media @user --limit 5</code> — تنزيل وسائط\n"
           "<code>/tg members @group</code> — أعضاء جروب\n"
           "<code>/tg join https://t.me/+abc</code> — انضمام\n"
           "أول مرة: <code>/tg login-start --phone +2010...</code> وبعدها "
           "<code>/tg login-finish --code 12345</code>")


def tg_session_path(uid):
    os.makedirs(TG_DIR, exist_ok=True)
    return os.path.join(TG_DIR, "%d.session" % int(uid))


def tg_restore(uid):
    """Put the stored, encrypted Telegram session back on disk after a restart."""
    if store is None or not store.enabled():
        return False
    path = tg_session_path(uid)
    if os.path.exists(path):
        return True
    try:
        blob = store.get_bytes("data/tg/%d.session.enc" % int(uid))
        if not blob:
            return False
        data = store.decrypt(blob)
        with open(path, "wb") as fh:
            fh.write(data)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        log("telegram session restored")
        return True
    except Exception as e:  # noqa: BLE001
        log("telegram session restore failed: %s" % e)
        return False


def tg_push(uid):
    """Store the session encrypted, so a restart does not cost a new login."""
    if store is None or not store.enabled():
        return False
    path = tg_session_path(uid)
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        if not data:
            return False
        store.queue("data/tg/%d.session.enc" % int(uid), store.encrypt(data))
        store.flush(timeout=10)
        return True
    except Exception as e:  # noqa: BLE001
        log("telegram session push failed: %s" % e)
        return False


def tg_run(uid, argv, timeout=None):
    """Run one toolkit command for this user. Returns (ok, text)."""
    if not os.path.isfile(TOOLKIT):
        return False, "أداة تيليجرام مش متسطّبة على السيرفر."
    if not (os.environ.get("API_ID") or os.environ.get("TELEGRAM_API_ID")):
        return False, ("محتاج API_ID و API_HASH الأول (من my.telegram.org/apps).\n"
                       "هاتهم وأنا أحطهم في إعدادات السيرفر، وبعدها الأوامر هتشتغل.")
    tg_restore(uid)
    os.makedirs(TG_DIR, exist_ok=True)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": TG_DIR,
           "TMPDIR": os.path.join(TG_DIR, "tmp"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
           "TG_SESSION": tg_session_path(uid),
           "TG_DOWNLOAD_DIR": os.path.join(TG_DIR, "downloads")}
    os.makedirs(env["TMPDIR"], exist_ok=True)
    for k in ("API_ID", "API_HASH", "TELEGRAM_API_ID", "TELEGRAM_API_HASH"):
        v = os.environ.get(k)
        if v:
            env[k] = v
    try:
        proc = subprocess.run([sys.executable, "-u", TOOLKIT, "--session", env["TG_SESSION"]] + list(argv),
                              cwd=TG_DIR, env=env, capture_output=True, text=True,
                              timeout=timeout or TG_TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        tg_push(uid)
        return False, "الأمر خد وقت أطول من %d ثانية واتوقف." % (timeout or TG_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        return False, "مقدرتش أشغّل الأداة: %s" % e
    tg_push(uid)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0, out or ("تم." if proc.returncode == 0 else "فشل بدون رسالة.")


# --------------------------------------------------------------------------- #
# Small persistence helpers (quota counters, poll offset, owner list)
# --------------------------------------------------------------------------- #

STATE_LOCK = threading.Lock()


def state_path():
    os.makedirs(DATA_DIR, exist_ok=True)
    return os.path.join(DATA_DIR, "state.json")


def note_fresh_start():
    """Say once, in the bot's own output, that a restart reset the local state."""
    marker = os.path.join(DATA_DIR, "boot.marker")
    fresh = not os.path.exists(marker)
    try:
        with open(marker, "w") as fh:
            fh.write(str(int(time.time())))
    except OSError:
        pass
    return fresh


def announce_restart(restored=True, note=""):
    """Tell the owner once per cold start, and only when state did NOT come back."""
    if not OWNER_ID or not note_fresh_start() or restored:
        return
    try:
        tg("sendMessage", chat_id=OWNER_ID, parse_mode="HTML",
           text=("<i>البوت قام من جديد، ومقدرتش أرجّع الحالة المحفوظة (%s): عدّاد التشغيل "
                 "وملفات التشغيل ممكن يكونوا اتصفّروا.</i>" % esc(note or "التخزين مش متاح")))
    except Exception as e:  # noqa: BLE001
        log("restart notice failed: %s" % e)


def load_state():
    try:
        with open(state_path(), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {"offset": 0, "runs": {}, "known_users": []}


def save_state(st):
    tmp = state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    os.replace(tmp, state_path())
    if store is not None:
        store.queue("data/state.json", json.dumps(st, ensure_ascii=False).encode("utf-8"))


# --------------------------------------------------------------------------- #
# Quota
# --------------------------------------------------------------------------- #

def quota_check_and_count(user_id):
    """Returns (allowed, used, limit). Counts the run when allowed."""
    with STATE_LOCK:
        st = load_state()
        now = time.time()
        runs = [t for t in st.get("runs", {}).get(str(user_id), []) if now - t < 3600]
        limit = QUOTA_PER_HOUR if user_id != OWNER_ID else max(QUOTA_PER_HOUR, 200)
        if len(runs) >= limit:
            st["runs"][str(user_id)] = runs
            save_state(st)
            return False, len(runs), limit
        runs.append(now)
        st.setdefault("runs", {})[str(user_id)] = runs
        save_state(st)
        return True, len(runs), limit


def quota_used(user_id):
    with STATE_LOCK:
        st = load_state()
        now = time.time()
        runs = [t for t in st.get("runs", {}).get(str(user_id), []) if now - t < 3600]
        limit = QUOTA_PER_HOUR if user_id != OWNER_ID else max(QUOTA_PER_HOUR, 200)
        return len(runs), limit


# --------------------------------------------------------------------------- #
# Paths per user
# --------------------------------------------------------------------------- #

def user_root(user_id):
    p = os.path.join(DATA_DIR, "users", str(user_id))
    os.makedirs(os.path.join(p, "files"), exist_ok=True)
    os.makedirs(os.path.join(p, "runs"), exist_ok=True)
    return p


def user_files_dir(user_id):
    return os.path.join(user_root(user_id), "files")


def safe_name(name):
    name = os.path.basename(name or "file")
    name = re.sub(r"[^A-Za-z0-9._\u0600-\u06FF-]", "_", name)
    return name[:80] or "file"


# --------------------------------------------------------------------------- #
# The runner
# --------------------------------------------------------------------------- #

class Job(object):
    def __init__(self, user_id, chat_id, run_dir, proc=None):
        self.user_id = user_id
        self.chat_id = chat_id
        self.run_dir = run_dir
        self.proc = proc
        self.cancelled = False
        self.started = time.time()


ACTIVE = {}
ACTIVE_LOCK = threading.Lock()


def _preexec(cpu_limit, mem_bytes, file_bytes):
    def fn():
        os.setsid()
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
            resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
            resource.setrlimit(resource.RLIMIT_FSIZE, (file_bytes, file_bytes))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
            try:
                resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
            except (ValueError, OSError):
                pass
        except Exception:
            pass
        if RUN_UID and os.geteuid() == 0:
            try:
                os.setgid(RUN_UID)
                os.setuid(RUN_UID)
            except Exception:
                pass
    return fn


def clean_env(run_dir, extra_pythonpath=None):
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": run_dir,
        "TMPDIR": os.path.join(run_dir, ".tmp"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_INPUT": "1",
    }
    if extra_pythonpath:
        env["PYTHONPATH"] = extra_pythonpath
    return env


def bwrap_available():
    if SANDBOX == "rlimit":
        return False
    if shutil.which("bwrap") is None:
        return False
    if SANDBOX == "bwrap":
        return True
    # auto: prove it works once before trusting it
    try:
        r = subprocess.run(
            ["bwrap", "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
             "--proc", "/proc", "--dev", "/dev", "--unshare-pid", "true"],
            capture_output=True, timeout=10,
        )
        return r.returncode == 0
    except Exception:
        return False


BWRAP_OK = None


def bwrap_active():
    global BWRAP_OK
    if BWRAP_OK is None:
        BWRAP_OK = bwrap_available()
        log("bwrap sandbox: %s" % ("on" if BWRAP_OK else "off"))
    return BWRAP_OK


def wrap_with_bwrap(cmd, run_dir):
    if not bwrap_active():
        return cmd
    args = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-uts"]
    if not ALLOW_NET:
        args.append("--unshare-net")
    for ro in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/ssl", "/etc/alternatives", "/etc/localtime"):
        if os.path.exists(ro):
            args += ["--ro-bind", ro, ro]
    args += ["--bind", run_dir, "/work", "--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev",
             "--chdir", "/work"]
    return args + cmd


def list_files(root, skip=()):
    out = {}
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".deps", "__pycache__", ".tmp", ".pip")]
        for f in files:
            p = os.path.join(base, f)
            rel = os.path.relpath(p, root)
            if rel in skip:
                continue
            try:
                out[rel] = os.path.getsize(p)
            except OSError:
                pass
    return out


def run_python(user_id, chat_id, code, extra_files_note=None):
    """Execute code in an isolated directory. Returns a result dict."""
    root = user_root(user_id)
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    run_dir = os.path.join(root, "runs", run_id)
    os.makedirs(os.path.join(run_dir, ".tmp"), exist_ok=True)

    # carry the user's uploaded files into the run directory
    fdir = user_files_dir(user_id)
    for name in os.listdir(fdir):
        src = os.path.join(fdir, name)
        if os.path.isfile(src):
            try:
                shutil.copy2(src, os.path.join(run_dir, name))
            except OSError:
                pass

    req_file = os.path.join(run_dir, "requirements.txt")
    if os.path.isfile(req_file):
        try:
            with open(req_file, encoding="utf-8", errors="replace") as fh:
                file_reqs = [l.strip() for l in fh if l.strip() and not l.startswith("#")]
        except OSError:
            file_reqs = []
    else:
        file_reqs = []

    script = os.path.join(run_dir, "main.py")
    with open(script, "w", encoding="utf-8") as fh:
        fh.write(code)

    before = list_files(run_dir, skip=("main.py",))
    job = Job(user_id, chat_id, run_dir)
    with ACTIVE_LOCK:
        ACTIVE[str(user_id)] = job

    out_path = os.path.join(run_dir, ".stdout")
    err_path = os.path.join(run_dir, ".stderr")
    started = time.time()
    timed_out = False
    pip_note = []

    def execute(with_deps=False):
        deps = os.path.join(run_dir, ".deps")
        py_path = ("/work/.deps" if bwrap_active() else deps) if with_deps else None
        env = clean_env(run_dir, py_path)
        cmd = [sys.executable, "-u", "-s", "main.py"]
        cmd = wrap_with_bwrap(cmd, run_dir)
        with open(out_path, "wb") as o, open(err_path, "wb") as e:
            proc = subprocess.Popen(
                cmd, cwd=run_dir, env=env, stdout=o, stderr=e, stdin=subprocess.DEVNULL,
                preexec_fn=_preexec(CPU_LIMIT, MEM_MB * 1024 * 1024, FILE_MB * 1024 * 1024),
            )
            job.proc = proc
            try:
                proc.wait(timeout=TIME_LIMIT)
            except subprocess.TimeoutExpired:
                kill_tree(proc)
                return None, True
        return proc.returncode, False

    rc, timed_out = execute(with_deps=bool(parse_requirements(code)))
    if job.cancelled:
        rc = rc if rc is not None else -9

    # pip: explicit directive first, then a single auto-install retry
    apt_note = apt_install(parse_apt(code))
    if apt_note:
        pip_note.extend(apt_note)

    reqs = parse_requirements(code) or file_reqs
    if reqs:
        installed = pip_install(reqs, run_dir)
        if installed:
            pip_note.extend(installed)
            if installed[0].startswith("installed"):
                rc, timed_out = execute(with_deps=True)
    if rc != 0 and not timed_out and not reqs:
        missing = parse_missing_module(read_text(err_path))
        if missing:
            installed = pip_install([missing], run_dir)
            if installed:
                pip_note.extend(installed)
                if installed[0].startswith("installed"):
                    rc, timed_out = execute(with_deps=True)

    duration = time.time() - started
    stdout = read_text(out_path)
    stderr = read_text(err_path)
    after = list_files(run_dir, skip=("main.py",))
    created = [k for k in after if k not in before and not k.startswith(".")]

    with ACTIVE_LOCK:
        ACTIVE.pop(str(user_id), None)

    return {
        "run_id": run_id,
        "run_dir": run_dir,
        "exit_code": rc,
        "timed_out": timed_out,
        "cancelled": job.cancelled,
        "duration": duration,
        "stdout": stdout,
        "stderr": stderr,
        "created": created,
        "pip": pip_note,
    }


def kill_tree(proc):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def stop_user(user_id):
    with ACTIVE_LOCK:
        job = ACTIVE.get(str(user_id))
    if not job or not job.proc:
        return False
    job.cancelled = True
    kill_tree(job.proc)
    return True


def read_text(path, limit=None):
    try:
        with open(path, "rb") as fh:
            raw = fh.read(4 * 1024 * 1024)
        return raw.decode("utf-8", "replace")
    except OSError:
        return ""


STDLIB = set(getattr(sys, "stdlib_module_names", ())) | {
    "random", "os", "json", "csv", "math", "time", "re", "sys", "datetime"}

REQ_RE = re.compile(r"^#\s*requires?\s*:\s*(.+)$", re.MULTILINE | re.IGNORECASE)


def parse_requirements(code):
    m = REQ_RE.search(code or "")
    if not m:
        return []
    names = [p.strip() for p in re.split(r"[,\s]+", m.group(1)) if p.strip()]
    return [n for n in names if n.split("[")[0].split("=")[0].lower() not in STDLIB]


MOD_RE = re.compile(r"ModuleNotFoundError: No module named '([^']+)'")


def parse_missing_module(stderr):
    m = MOD_RE.search(stderr or "")
    if not m:
        return None
    name = m.group(1).split(".")[0]
    mapping = {"cv2": "opencv-python-headless", "PIL": "pillow", "yaml": "pyyaml", "bs4": "beautifulsoup4",
               "sklearn": "scikit-learn", "dotenv": "python-dotenv", "telegram": "python-telegram-bot",
               "dateutil": "python-dateutil", "OpenSSL": "pyopenssl"}
    return mapping.get(name, name)


APT_RE = re.compile(r"^#\s*apt\s*:\s*(.+)$", re.MULTILINE | re.IGNORECASE)


def parse_apt(code):
    m = APT_RE.search(code or "")
    if not m:
        return []
    want = [p.strip() for p in re.split(r"[,\s]+", m.group(1)) if p.strip()]
    return [p for p in want if p in APT_ALLOWED]


def apt_install(packages):
    """System tools, from a small allowlist, only where we are root."""
    if not packages or not ALLOW_APT or os.geteuid() != 0 or shutil.which("apt-get") is None:
        return []
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
           "DEBIAN_FRONTEND": "noninteractive"}
    try:
        subprocess.run(["apt-get", "update", "-qq"], env=env, capture_output=True, timeout=120)
        r = subprocess.run(["apt-get", "install", "-y", "--no-install-recommends"] + packages,
                           env=env, capture_output=True, timeout=300)
    except subprocess.TimeoutExpired:
        return ["apt timed out"]
    if r.returncode != 0:
        tail = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-2:]
        return ["apt failed: " + " / ".join(tail)]
    return ["apt installed: " + ", ".join(packages)]


def pip_install(packages, run_dir):
    """Install into run_dir/.deps and report what actually landed."""
    if not packages:
        return []
    target = os.path.join(run_dir, ".deps")
    os.makedirs(target, exist_ok=True)
    env = clean_env(run_dir)
    env["PYTHONPATH"] = target
    cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--no-cache-dir",
           "--disable-pip-version-check", "--target", target] + packages
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, timeout=PIP_TIMEOUT)
    except subprocess.TimeoutExpired:
        return ["pip timed out after %ds" % PIP_TIMEOUT]
    if proc.returncode != 0:
        tail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
        return ["pip failed: " + " / ".join(tail)]
    return ["installed: " + ", ".join(packages)]


# --------------------------------------------------------------------------- #
# Model access (only for /ask: writing a script from a task description)
# --------------------------------------------------------------------------- #

class NoModel(Exception):
    pass


def _post_json(url, payload, headers, timeout=90):
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers=dict({"Content-Type": "application/json"}, **headers))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def llm(messages, max_tokens=1600):
    """Ask the first provider that works. Raises NoModel when none does."""
    errors = []
    for provider in LLM_ORDER:
        try:
            if provider == "openrouter" and OPENROUTER_KEY:
                d = _post_json("https://openrouter.ai/api/v1/chat/completions",
                               {"model": OPENROUTER_MODEL, "messages": messages, "max_tokens": max_tokens},
                               {"Authorization": "Bearer " + OPENROUTER_KEY})
                return d["choices"][0]["message"]["content"]
            if provider == "cloudflare" and CF_ACCOUNT and CF_TOKEN:
                d = _post_json(
                    "https://api.cloudflare.com/client/v4/accounts/%s/ai/run/%s" % (CF_ACCOUNT, CF_MODEL),
                    {"messages": messages, "max_tokens": max_tokens},
                    {"Authorization": "Bearer " + CF_TOKEN})
                return d["result"]["response"]
            if provider == "huggingface" and HF_TOKEN:
                d = _post_json("https://router.huggingface.co/v1/chat/completions",
                               {"model": HF_MODEL, "messages": messages, "max_tokens": max_tokens},
                               {"Authorization": "Bearer " + HF_TOKEN})
                return d["choices"][0]["message"]["content"]
            if provider == "gemini" and GEMINI_KEY:
                url = ("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
                       % (GEMINI_MODEL, GEMINI_KEY))
                d = _post_json(url, {"contents": [{"parts": [{"text": "\n\n".join(m["content"] for m in messages)}]}]},
                               {})
                return d["candidates"][0]["content"]["parts"][0]["text"]
            if provider == "pollinations":
                d = _post_json("https://text.pollinations.ai/openai",
                               {"model": POLLINATIONS_MODEL, "messages": messages,
                                "max_tokens": max_tokens}, {}, timeout=120)
                return d["choices"][0]["message"]["content"]
            if provider == "groq" and GROQ_KEY:
                d = _post_json("https://api.groq.com/openai/v1/chat/completions",
                               {"model": GROQ_MODEL, "messages": messages, "max_tokens": max_tokens},
                               {"Authorization": "Bearer " + GROQ_KEY})
                return d["choices"][0]["message"]["content"]
        except Exception as e:  # noqa: BLE001 - try the next provider
            errors.append("%s: %s" % (provider, str(e)[:120]))
            continue
    raise NoModel("; ".join(errors) or "no provider configured")


ASK_SYSTEM = (
    "You write small, correct Python 3 programs. Reply with ONE fenced code block containing the "
    "complete script and nothing else. The script runs unattended in an empty directory on Linux with "
    "no GUI, no input, and a 60 second limit. Print the answer to stdout. If it needs a package, put "
    "'# requires: pkg1, pkg2' on the first line. Never ask the user anything; never use placeholders."
)

FIX_SYSTEM = (
    "You fix Python programs. You get the script and its error output. Reply with ONE fenced code block "
    "containing the complete corrected script and nothing else. Change only what is needed to fix the error."
)


def extract_code(text):
    if not text:
        return ""
    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", text, re.DOTALL)
    if m:
        return m.group(1).strip("\n")
    return text.strip()


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #

def esc(s):
    return html.escape(s or "", quote=False)


def trim(text, budget):
    """Keep head and tail when the output is longer than the budget."""
    if text is None:
        return "", False
    if len(text) <= budget:
        return text, False
    head = int(budget * 0.6)
    tail = budget - head
    return text[:head] + "\n… [%d characters cut] …\n" % (len(text) - budget) + text[-tail:], True


def result_message(res, full_note=True):
    parts = []
    status = "تم" if (res["exit_code"] == 0 and not res["timed_out"] and not res["cancelled"]) else "فشل"
    if res["timed_out"]:
        status = "اتوقف بالوقت"
    if res["cancelled"]:
        status = "اتلغى"
    head = "<b>%s</b> · كود الخروج: <code>%s</code> · المدة: %.1fs" % (
        esc(status), esc(str(res["exit_code"])), res["duration"])
    parts.append(head)
    if res.get("pip"):
        parts.append("<i>%s</i>" % esc(" · ".join(res["pip"])))
    if res["stdout"].strip():
        out, cut = trim(res["stdout"], MAX_OUTPUT)
        parts.append("<b>stdout</b>\n<pre>%s</pre>" % esc(out))
    if res["stderr"].strip():
        err, _ = trim(res["stderr"], MAX_OUTPUT // 2)
        parts.append("<b>stderr</b>\n<pre>%s</pre>" % esc(err))
    if not res["stdout"].strip() and not res["stderr"].strip():
        parts.append("<i>(مفيش أي مخرجات)</i>")
    if res["created"]:
        parts.append("ملفات جديدة: " + esc(", ".join(res["created"][:10])))
    if full_note:
        parts.append("<i>الحجم الكامل للمخرجات في الملف المرفق.</i>")
    return "\n\n".join(parts)


def send_long(chat_id, text, reply_to=None, keyboard=None):
    """Telegram caps a message at 4096 characters; split on paragraph breaks."""
    chunks = []
    while text:
        if len(text) <= 3800:
            chunks.append(text)
            break
        cut = text.rfind("\n\n", 0, 3800)
        if cut < 1000:
            cut = 3800
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    for i, chunk in enumerate(chunks):
        params = dict(chat_id=chat_id, text=chunk, parse_mode="HTML", disable_web_page_preview=True)
        if reply_to:
            params["reply_to_message_id"] = reply_to
        if keyboard and i == len(chunks) - 1:
            params["reply_markup"] = keyboard
        tg("sendMessage", **params)


# --------------------------------------------------------------------------- #
# Command handling
# --------------------------------------------------------------------------- #

HELP = (
    "<b>مشغّل بايثون</b> — بيشغّل كود بايثون على السيرفر ويرجعلك النتيجة.\n\n"
    "<b>الأوامر</b>\n"
    "/run — تبعت كود: إما بعد الأمر نفسه، أو في بلوك <code>```</code>، أو رد على رسالة فيها كود.\n"
    "/ask — توصف المهمة بالعربي وهو يكتب السكريبت ويشغّله ويوريك الكود الأول.\n"
    "/file — ترفع ملف، وبعدها /run بيشتغل والملف موجود في نفس المجلد، وأي ملف يطلع من السكريبت بيرجعلك.\n"
    "/files — الملفات المرفوعة عندك. /get اسم-الملف — يبعتهولك تاني. /clear — يمسحهم.\n"
    "/explain — يشرح أي سكريبت بالعربي، سطر سطر (ابعته أو رد بيه على رسالة).\n"
    "/web — رابط واجهة الترمنال وكود دخول صالح 15 دقيقة.\n"
    "/stop — يوقف التشغيل الحالي.\n"
    "/status — الحدود والاستهلاك.\n\n"
    "<b>الحدود</b>: %d ثانية للرن، %d ميجا رام، %d ميجا لأي ملف، %d تشغيل في الساعة.\n"
    "كل رن في مجلد لوحده، من غير أي وصول للتوكن أو أسرار السيرفر."
) % (TIME_LIMIT, MEM_MB, FILE_MB, QUOTA_PER_HOUR)


def is_owner(uid):
    return OWNER_ID and int(uid) == int(OWNER_ID)


def allowed(uid):
    return is_owner(uid) or PUBLIC


def handle_command(msg):
    chat_id = msg["chat"]["id"]
    uid = msg.get("from", {}).get("id", 0)
    text = msg.get("text") or msg.get("caption") or ""
    mid = msg.get("message_id")

    if not allowed(uid):
        tg("sendMessage", chat_id=chat_id,
           text="البوت ده خاص بصاحبه. لو محتاجه كلمه.", reply_to_message_id=mid)
        return

    low = text.strip()
    cmd = ""
    arg = ""
    if low.startswith("/"):
        parts = low.split(None, 1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        tg("sendMessage", chat_id=chat_id, text=HELP, parse_mode="HTML", reply_to_message_id=mid)
        return

    if cmd == "/status":
        used, limit = quota_used(uid)
        with ACTIVE_LOCK:
            running = str(uid) in ACTIVE
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
           text=("<b>الحالة</b>\nمشغّل دلوقتي: %s\nاستهلاك الساعة: %d/%d\n"
                 "الحد: %ds · %dMB رام · %dMB ملف\nالخادم شغال من: %.1f ساعة")
                % ("أيوه" if running else "لأ", used, limit, TIME_LIMIT, MEM_MB, FILE_MB,
                   (time.time() - START_TS) / 3600.0))
        return

    if cmd == "/stop":
        ok = stop_user(uid)
        tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
           text="وقفت التشغيل." if ok else "مفيش حاجة شغالة دلوقتي.")
        return

    if cmd == "/tg":
        if not arg:
            tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid, text=TG_HELP)
            return

        def tg_work():
            try:
                argv = shlex.split(arg)
            except ValueError as e:
                tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid, text="الأمر مش مفهوم: %s" % e)
                return
            ok, out = tg_run(uid, argv)
            body = out if len(out) <= MAX_OUTPUT else out[:MAX_OUTPUT] + "\n… (اتقص)"
            tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
               text="<pre>%s</pre>" % esc(body))
            if not ok:
                log("tg command failed: %s" % arg[:80])

        threading.Thread(target=tg_work, daemon=True).start()
        return

    if cmd in ("/files", "/list"):
        names = sorted(os.listdir(user_files_dir(uid)))
        tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
           text=("الملفات: " + ", ".join(names)) if names else "مفيش ملفات مرفوعة.")
        return

    if cmd == "/clear":
        d = user_files_dir(uid)
        for n in os.listdir(d):
            p = os.path.join(d, n)
            if os.path.isfile(p):
                os.remove(p)
        tg("sendMessage", chat_id=chat_id, text="مسحت الملفات.", reply_to_message_id=mid)
        return

    if cmd == "/get":
        name = safe_name(arg)
        p = os.path.join(user_files_dir(uid), name)
        if os.path.isfile(p):
            tg_send_file("sendDocument", chat_id, p, caption=name, reply_to=mid)
        else:
            tg("sendMessage", chat_id=chat_id, text="الملف مش موجود. /files", reply_to_message_id=mid)
        return

    if cmd == "/run":
        code = arg
        reply = msg.get("reply_to_message")
        if not code and reply:
            code = reply.get("text") or reply.get("caption") or ""
        code = extract_code(code)
        if not code:
            tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
               text="ابعت الكود بعد /run، أو في بلوك <code>```</code>، أو رد على رسالة فيها كود.")
            return
        start_run(chat_id, uid, mid, code, label="run")
        return

    if cmd in ("/explain", "/شرح"):
        code = arg
        reply = msg.get("reply_to_message")
        if not code and reply:
            code = reply.get("text") or reply.get("caption") or ""
        code = extract_code(code)
        if not code:
            tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
               text="ابعت السكريبت بعد /explain أو رد بيه على رسالة فيها كود.")
            return
        start_explain(chat_id, uid, mid, code)
        return

    if cmd == "/web":
        try:
            import webui
            code = webui.issue_code(uid)
        except Exception as e:  # noqa: BLE001
            tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
               text="الواجهة مش متاحة دلوقتي (%s)." % esc(str(e))[:80])
            return
        link = WEB_URL or "الرابط مش متظبط"
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
           text=("<b>واجهة الترمنال</b>\n%s\nكود الدخول: <code>%s</code> (صالح 15 دقيقة)\n"
                 "افتح الرابط من الموبايل والصق الكود.") % (esc(link), code))
        return

    if cmd == "/ask":
        if not arg:
            tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
               text="قولي المهمة اللي عايزها: /ask اطبع أول 20 عدد أولي.")
            return
        start_ask(chat_id, uid, mid, arg)
        return

    # A bare message that is only a fenced code block runs directly.
    if "```" in text and text.strip().startswith("```"):
        start_run(chat_id, uid, mid, extract_code(text), label="run")
        return

    tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
       text="مش فاهم. /help")


def start_run(chat_id, uid, mid, code, label="run", extra=None):
    ok, used, limit = quota_check_and_count(uid)
    if not ok:
        tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
           text="وصلت حد %d تشغيل في الساعة. جرّب بعد شوية." % limit)
        return
    notice = tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
                text="بشغّل… (حد أقصى %d ثانية)" % TIME_LIMIT)

    def work():
        try:
            res = run_python(uid, chat_id, code)
        except Exception as e:  # noqa: BLE001
            tg("sendMessage", chat_id=chat_id, text="حصل خطأ في التشغيل: %s" % esc(str(e)),
               parse_mode="HTML", reply_to_message_id=mid)
            return
        deliver(chat_id, uid, mid, res, notice)

    threading.Thread(target=work, daemon=True).start()


def deliver(chat_id, uid, mid, res, notice=None):
    body = result_message(res)
    if notice:
        tg("editMessageText", chat_id=chat_id, message_id=notice["message_id"],
           text="خلصت في %.1fs · كود الخروج %s" % (res["duration"], res["exit_code"]))
    send_long(chat_id, body, reply_to=mid)
    # full log + produced files
    log_path = os.path.join(res["run_dir"], "output.txt")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("$ python main.py\n--- stdout ---\n%s\n--- stderr ---\n%s\n--- exit: %s in %.2fs ---\n"
                 % (res["stdout"], res["stderr"], res["exit_code"], res["duration"]))
    if len(res["stdout"]) + len(res["stderr"]) > MAX_OUTPUT:
        tg_send_file("sendDocument", chat_id, log_path, caption="المخرجات كاملة", reply_to=mid)
    sent = 0
    for rel in res["created"]:
        if sent >= MAX_RUN_FILES:
            break
        p = os.path.join(res["run_dir"], rel)
        if os.path.isfile(p) and os.path.getsize(p) <= UPLOAD_MAX_MB * 1024 * 1024:
            tg_send_file("sendDocument", chat_id, p, caption=rel, reply_to=mid)
            sent += 1


EXPLAIN_SYSTEM = (
    "انت بتشرح كود بايثون لمبرمج مبتدئ مصري. اشرح بالعربي المصري البسيط، قسم قسم أو سطر سطر: "
    "كل جزء بيعمل ايه، وليه، وأي حاجة ممكن تبوظ. متكتبش كود جديد ومتسألش أسئلة. خلي الشرح مرتب بنقط."
)


def start_explain(chat_id, uid, mid, code):
    notice = tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid, text="بقرأ السكريبت…")

    def work():
        try:
            text = llm([{"role": "system", "content": EXPLAIN_SYSTEM},
                        {"role": "user", "content": code[:12000]}], max_tokens=2000)
        except NoModel as e:
            tg("editMessageText", chat_id=chat_id, message_id=notice["message_id"],
               text="مفيش موديل متاح دلوقتي (%s)." % str(e)[:120])
            return
        tg("editMessageText", chat_id=chat_id, message_id=notice["message_id"], text="الشرح:")
        send_long(chat_id, esc(text), reply_to=mid)

    threading.Thread(target=work, daemon=True).start()


def start_ask(chat_id, uid, mid, task):
    ok, used, limit = quota_check_and_count(uid)
    if not ok:
        tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
           text="وصلت حد %d تشغيل في الساعة." % limit)
        return
    notice = tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid, text="بكتب السكريبت…")

    def work():
        try:
            raw = llm([{"role": "system", "content": ASK_SYSTEM},
                       {"role": "user", "content": task}])
        except NoModel as e:
            tg("editMessageText", chat_id=chat_id, message_id=notice["message_id"],
               text="مفيش موديل متاح دلوقتي (%s). /run شغال عادي بالكود اللي تبعته." % str(e)[:120])
            return
        code = extract_code(raw)
        tg("editMessageText", chat_id=chat_id, message_id=notice["message_id"], text="كتبت السكريبت، بشغّله…")
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
           text="<b>السكريبت</b>\n<pre>%s</pre>" % esc(code[:3000]))
        res = run_python(uid, chat_id, code)
        if res["exit_code"] != 0 and not res["timed_out"]:
            try:
                raw2 = llm([{"role": "system", "content": FIX_SYSTEM},
                            {"role": "user", "content": "SCRIPT:\n%s\n\nERROR:\n%s" % (code, res["stderr"][-2000:])}])
                code2 = extract_code(raw2)
            except NoModel:
                code2 = ""
            if code2 and code2 != code:
                diff = list(difflib.unified_diff(code.splitlines(), code2.splitlines(), "قبل", "بعد", lineterm=""))
                changed = [l for l in diff if l.startswith(("+", "-")) and not l.startswith(("+++", "---"))]
                tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
                   text="<b>صلّحت %d سطر</b>\n<pre>%s</pre>" % (len(changed), esc("\n".join(changed[:60]))))
                res = run_python(uid, chat_id, code2)
        deliver(chat_id, uid, mid, res)

    threading.Thread(target=work, daemon=True).start()


def handle_document(msg):
    chat_id = msg["chat"]["id"]
    uid = msg.get("from", {}).get("id", 0)
    mid = msg.get("message_id")
    if not allowed(uid):
        return
    doc = msg.get("document") or {}
    size = doc.get("file_size") or 0
    if size > UPLOAD_MAX_MB * 1024 * 1024:
        tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid,
           text="الملف أكبر من %d ميجا." % UPLOAD_MAX_MB)
        return
    info = tg("getFile", file_id=doc.get("file_id"))
    if not info:
        tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid, text="مقدرتش أستلم الملف.")
        return
    name = safe_name(doc.get("file_name") or "upload.bin")
    dest = os.path.join(user_files_dir(uid), name)
    url = "https://api.telegram.org/file/bot%s/%s" % (TOKEN, info["file_path"])
    try:
        with urllib.request.urlopen(url, timeout=180) as r, open(dest, "wb") as fh:
            shutil.copyfileobj(r, fh)
    except Exception as e:  # noqa: BLE001
        tg("sendMessage", chat_id=chat_id, reply_to_message_id=mid, text="التحميل فشل: %s" % esc(str(e)),
           parse_mode="HTML")
        return
    if store is not None:
        try:
            with open(dest, "rb") as fh:
                store.queue("data/files/%d/%s" % (uid, name), fh.read())
        except Exception as e:  # noqa: BLE001
            log("store upload push failed: %s" % e)
    caption = (msg.get("caption") or "").strip()
    if caption.startswith("/run"):
        code = extract_code(caption[4:].strip())
        if code:
            start_run(chat_id, uid, mid, code)
            return
    tg("sendMessage", chat_id=chat_id, parse_mode="HTML", reply_to_message_id=mid,
       text="استلمت <code>%s</code> (%d كيلوبايت). الملف موجود في مجلد التشغيل — ابعته مع /run."
            % (esc(name), max(1, size // 1024)))


def handle_update(upd):
    msg = upd.get("message")
    if not msg:
        return
    if msg.get("document"):
        handle_document(msg)
        return
    if msg.get("text") or msg.get("caption"):
        handle_command(msg)


# --------------------------------------------------------------------------- #
# Long polling + health endpoint
# --------------------------------------------------------------------------- #

def poll_loop():
    st = load_state()
    offset = st.get("offset", 0)
    while True:
        try:
            updates = tg("getUpdates", offset=offset, timeout=25,
                         allowed_updates=["message"])
            if not updates:
                continue
            for upd in updates:
                offset = max(offset, upd.get("update_id", 0) + 1)
                try:
                    handle_update(upd)
                except Exception as e:  # noqa: BLE001
                    log("update failed: %s" % e)
            with STATE_LOCK:
                st = load_state()
                st["offset"] = offset
                save_state(st)
        except Exception as e:  # noqa: BLE001
            log("poll error: %s" % e)
            time.sleep(3)


class Health(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = json.dumps({"ok": True, "uptime_s": int(time.time() - START_TS),
                           "active": len(ACTIVE)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        return


def keepalive_loop():
    """Hit our own /health on a schedule: a host that sleeps after idle traffic stays awake."""
    if not PUBLIC_URL:
        return
    url = PUBLIC_URL.rstrip("/") + "/health"
    while True:
        time.sleep(KEEPALIVE_SECONDS)
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                r.read(64)
        except Exception as e:  # noqa: BLE001
            log("keepalive failed: %s" % e)


def start_health():
    port = _env_int("PORT", 0)
    if not port:
        return
    try:
        srv = HTTPServer(("0.0.0.0", port), Health)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log("health on :%d" % port)
    except Exception as e:  # noqa: BLE001
        log("health failed: %s" % e)


def main():
    if not TOKEN:
        log("PYRUN_BOT_TOKEN is missing")
        sys.exit(1)
    os.makedirs(DATA_DIR, exist_ok=True)
    restored, restored_items, store_note = False, [], "no store configured"
    if store is not None:
        restored, restored_items, store_note = store.hydrate(DATA_DIR, log=log)
        store.start()
        log("store: %s (repo=%s)" % (store_note, store.REPO if store.enabled() else "-"))
        if OWNER_ID:
            tg_restore(OWNER_ID)
    me = tg("getMe") or {}
    log("bot: @%s (owner=%s public=%s)" % (me.get("username"), OWNER_ID, PUBLIC))
    if not WEB_PORT:
        start_health()
    threading.Thread(target=keepalive_loop, daemon=True).start()
    threading.Thread(target=announce_restart, args=(restored, store_note), daemon=True).start()
    if WEB_PORT:
        try:
            import webui
            webui.serve(WEB_PORT)
        except Exception as e:  # noqa: BLE001
            log("web ui failed: %s" % e)
    poll_loop()


if __name__ == "__main__":
    main()
