#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Durable state for the runner.

The host hands the process an empty filesystem on every restart, so anything
worth keeping is mirrored into a private GitHub repository through the
contents API: one file per key, plain bytes, stdlib only, no extra service.

Nothing here is required for the bot to work. If the two environment values
are missing or the network is down, the bot keeps running on local disk and
says so, instead of pretending the data was saved.
"""

import base64
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = os.environ.get("PYRUN_STORE_REPO", "").strip()
TOKEN = os.environ.get("PYRUN_STORE_TOKEN", "").strip()
BRANCH = os.environ.get("PYRUN_STORE_BRANCH", "main").strip() or "main"
API = "https://api.github.com"
TIMEOUT = 25
MAX_BYTES = 40 * 1024 * 1024          # the contents API refuses anything bigger

_lock = threading.Lock()
_shas = {}
_pending = {}
_wake = threading.Event()
_thread = None
log = print


def logline(msg):
    log("[store] %s" % msg)


def enabled():
    return bool(REPO and TOKEN)


def _url(path):
    return "%s/repos/%s/contents/%s" % (API, REPO, urllib.parse.quote(path))


def _request(method, url, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + TOKEN)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "pyrunner-store")
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        body = r.read()
    return json.loads(body) if body else {}


def get_bytes(path):
    """The file's bytes, or None when it does not exist."""
    try:
        d = _request("GET", _url(path) + "?ref=" + BRANCH)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if isinstance(d, list):          # a directory, not a file
        return None
    _shas[path] = d.get("sha")
    return base64.b64decode(d.get("content") or "")


def put_bytes(path, data, message=None):
    if len(data) > MAX_BYTES:
        raise ValueError("too big for the store: %d bytes" % len(data))
    payload = {"message": message or ("store: " + path),
               "content": base64.b64encode(data).decode("ascii"),
               "branch": BRANCH}
    sha = _shas.get(path)
    if sha:
        payload["sha"] = sha
    for attempt in (1, 2):
        try:
            d = _request("PUT", _url(path), payload)
            _shas[path] = (d.get("content") or {}).get("sha") or _shas.get(path)
            return True
        except urllib.error.HTTPError as e:
            if e.code in (409, 422) and attempt == 1:
                # someone (or a restart) moved the file: refresh and retry once
                try:
                    get_bytes(path)
                except Exception:
                    _shas.pop(path, None)
                sha = _shas.get(path)
                if sha:
                    payload["sha"] = sha
                else:
                    payload.pop("sha", None)
                continue
            raise
    return False


def list_dir(path):
    """Names inside a directory, or [] when it does not exist."""
    try:
        d = _request("GET", _url(path) + "?ref=" + BRANCH)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    if isinstance(d, dict):
        return []
    return [item.get("name") for item in d if item.get("name")]


def get_json(path, default=None):
    raw = get_bytes(path)
    if raw is None:
        return default
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return default


def put_json(path, obj):
    return put_bytes(path, json.dumps(obj, ensure_ascii=False).encode("utf-8"))


# --------------------------------------------------------------------------- #
# Encryption for the one thing that must never sit in git readable: the
# Telegram session (it is full access to the account). The key comes from the
# host environment, so a copy in the repo is useless without it.
# --------------------------------------------------------------------------- #

def _key():
    k = (os.environ.get("PYRUN_SESSION_KEY") or os.environ.get("PYRUN_WEB_SECRET") or "").strip()
    return k.encode("utf-8") if k else b""


def can_encrypt():
    return bool(_key())


def _keystream(key, nonce, n):
    out = b""
    counter = 0
    while len(out) < n:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return out[:n]


def encrypt(data):
    """HMAC-SHA256 in counter mode, encrypt-then-MAC. No third-party crypto."""
    key = _key()
    if not key:
        raise RuntimeError("no PYRUN_SESSION_KEY / PYRUN_WEB_SECRET set")
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(data, _keystream(key, nonce, len(data))))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
    return b"PYRUNENC1" + nonce + tag + ct


def decrypt(blob):
    key = _key()
    if not key:
        raise RuntimeError("no PYRUN_SESSION_KEY / PYRUN_WEB_SECRET set")
    if not blob.startswith(b"PYRUNENC1") or len(blob) < 41:
        raise ValueError("not an encrypted blob")
    nonce, tag, ct = blob[9:25], blob[25:41], blob[41:]
    want = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, want):
        raise ValueError("wrong key or corrupted blob")
    return bytes(a ^ b for a, b in zip(ct, _keystream(key, nonce, len(ct))))


# --------------------------------------------------------------------------- #
# Background pushing: a run must never wait on GitHub
# --------------------------------------------------------------------------- #

def queue(path, data, message=None):
    """Remember the newest value for this path and let the worker push it."""
    if not enabled():
        return False
    with _lock:
        _pending[path] = (data, message)
    _wake.set()
    return True


def _worker():
    while True:
        _wake.wait(timeout=5)
        _wake.clear()
        with _lock:
            items = list(_pending.items())
            _pending.clear()
        for path, (data, message) in items:
            try:
                put_bytes(path, data, message)
            except Exception as e:  # noqa: BLE001 - a failed push must not kill the bot
                logline("push %s failed: %s" % (path, e))
                with _lock:
                    _pending.setdefault(path, (data, message))
                time.sleep(2)


def start():
    global _thread
    if not enabled():
        return False
    if _thread is None:
        _thread = threading.Thread(target=_worker, daemon=True)
        _thread.start()
    return True


def flush(timeout=20):
    """Push everything queued right now, in this thread. True when all of it went."""
    if not enabled():
        return True
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _lock:
            items = list(_pending.items())
            _pending.clear()
        if not items:
            return True
        for path, (data, message) in items:
            try:
                put_bytes(path, data, message)
            except Exception as e:  # noqa: BLE001
                logline("flush %s failed: %s" % (path, e))
                with _lock:
                    _pending.setdefault(path, (data, message))
                return False
    return False


# --------------------------------------------------------------------------- #
# Hydration: put the stored state back on the local disk at startup
# --------------------------------------------------------------------------- #

# Only non-secret state is stored. Login codes stay in memory and the cookie
# signing key comes from the environment, so neither is ever written to git.
STATE_FILES = ("state.json",)


def hydrate(data_dir, log=print):
    """Copy the stored files into data_dir.

    Returns (ok, restored, note): ok is False when nothing could be read (the
    caller then tells the owner that the local state is fresh), restored lists
    what came back, and note is a short human line for the log.
    """
    if not enabled():
        return False, [], "no store configured"
    os.makedirs(data_dir, exist_ok=True)
    restored = []
    try:
        for name in STATE_FILES:
            raw = get_bytes("data/" + name)
            if raw is None:
                continue
            with open(os.path.join(data_dir, name), "wb") as fh:
                fh.write(raw)
            restored.append(name)
        hist_dir = os.path.join(data_dir, "history")
        os.makedirs(hist_dir, exist_ok=True)
        for name in list_dir("data/history"):
            raw = get_bytes("data/history/" + name)
            if raw is not None:
                with open(os.path.join(hist_dir, name), "wb") as fh:
                    fh.write(raw)
                restored.append("history/" + name)
        for uid in list_dir("data/files"):
            dest = os.path.join(data_dir, "users", uid, "files")
            os.makedirs(dest, exist_ok=True)
            for name in list_dir("data/files/%s" % uid):
                raw = get_bytes("data/files/%s/%s" % (uid, name))
                if raw is not None:
                    with open(os.path.join(dest, name), "wb") as fh:
                        fh.write(raw)
                    restored.append("%s/%s" % (uid, name))
    except Exception as e:  # noqa: BLE001 - never block startup on the store
        return False, restored, "store read failed: %s" % e
    return True, restored, "restored %d item(s)" % len(restored)
