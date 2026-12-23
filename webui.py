#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
مشغّل بايثون — web terminal.

A small stdlib HTTP server that puts a terminal in front of the same runner the
Telegram bot uses: code pane, run button, live streaming console, ready-made
tasks, file upload/download and a stop button that really kills the process.

Auth: a one-time code from the bot (/web). It is his, so nothing is public.
"""
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pyrunner as P  # noqa: E402

CODE_TTL = 900          # a login code is good for 15 minutes
COOKIE_TTL = 12 * 3600
RUNS = {}               # run_id -> {queue, proc, cancelled, user}
RUNS_LOCK = threading.Lock()

TASKS = [
    ("تنضيف CSV", "csv-clean", """# ينضف ملف data.csv: يشيل الصفوف الفاضية والمكررة ويطبع ملخص
import csv, io

rows = list(csv.reader(open('data.csv', encoding='utf-8')))
header, body = rows[0], [r for r in rows[1:] if any(c.strip() for c in r)]
seen, clean = set(), []
for r in body:
    k = tuple(r)
    if k not in seen:
        seen.add(k)
        clean.append(r)
print("الأعمدة:", header)
print("قبل:", len(body), "بعد:", len(clean))
open('clean.csv', 'w', newline='', encoding='utf-8').write(
    io.StringIO().getvalue())
with open('clean.csv', 'w', newline='', encoding='utf-8') as fh:
    w = csv.writer(fh)
    w.writerow(header)
    w.writerows(clean)
print("اتحفظ في clean.csv")
"""),
    ("تحويل PDF إلى نص", "pdf-text", """# requires: pypdf
# يقرأ ملف اسمه input.pdf ويطبع أول 3 صفحات كنص
from pypdf import PdfReader
r = PdfReader('input.pdf')
print("عدد الصفحات:", len(r.pages))
for i, page in enumerate(r.pages[:3], 1):
    print("\\n=== صفحة", i, "===")
    print(page.extract_text()[:1500])
"""),
    ("تصغير صور", "images", """# requires: pillow
# يصغّر كل صورة في المجلد ويحفظها في resized/
import os
from PIL import Image
os.makedirs('resized', exist_ok=True)
done = 0
for f in os.listdir('.'):
    if f.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
        im = Image.open(f)
        im.thumbnail((1280, 1280))
        im.save(os.path.join('resized', f))
        done += 1
print("اتصغرت", done, "صورة")
"""),
    ("قراءة صفحة ويب", "scrape", """# requires: requests, beautifulsoup4
# يقرأ عنوان وروابط صفحة ويطبعهم
import requests
from bs4 import BeautifulSoup
r = requests.get('https://example.com', timeout=20)
s = BeautifulSoup(r.text, 'html.parser')
print("الحالة:", r.status_code)
print("العنوان:", s.title.string if s.title else "-")
for a in s.find_all('a')[:10]:
    print("-", a.get_text(strip=True)[:60], "->", a.get('href'))
"""),
    ("إعادة تسمية ملفات", "rename", """# يعيد تسمية كل الملفات في المجلد ويزيل المسافات ويضيف التاريخ
import os, time
n = 0
for f in sorted(os.listdir('.')):
    if os.path.isfile(f) and not f.startswith('.') and f != 'main.py':
        new = f.replace(' ', '_')
        if new != f:
            os.rename(f, new)
            print(f, '->', new)
            n += 1
print("اتعدل", n, "ملف")
"""),
]

PAGE = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>مشغّل بايثون</title>
<style>
  :root { --bg:#0b0f14; --panel:#11161d; --line:#1e2731; --fg:#d7e2ee; --dim:#7d8b9c;
          --green:#3ddc84; --red:#ff6b6b; --amber:#ffb454; --accent:#4cc2ff; }
  * { box-sizing:border-box; }
  html,body { margin:0; height:100%; background:var(--bg); color:var(--fg);
              font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  body { display:flex; flex-direction:column; height:100dvh; }
  header { display:flex; align-items:center; gap:10px; padding:10px 14px;
           background:var(--panel); border-bottom:1px solid var(--line); flex-wrap:wrap; }
  header .dot { width:10px; height:10px; border-radius:50%; background:var(--green); }
  header h1 { font-size:15px; margin:0; font-weight:600; letter-spacing:.3px; }
  header .sp { flex:1; }
  button, select { font-family:inherit; font-size:14px; color:var(--fg); background:#182029;
          border:1px solid var(--line); border-radius:8px; padding:9px 14px; cursor:pointer; }
  button.primary { background:#12351f; border-color:#1f6b3d; color:var(--green); font-weight:700; }
  button.stop { background:#3a1414; border-color:#6b2020; color:var(--red); font-weight:700; }
  button:disabled { opacity:.45; cursor:default; }
  main { flex:1; display:flex; flex-direction:column; min-height:0; padding:10px; gap:10px; }
  .editor { flex:1 1 50%; display:flex; min-height:120px; background:var(--panel);
            border:1px solid var(--line); border-radius:10px; overflow:hidden; }
  .gutter { padding:10px 6px; text-align:left; color:#43505f; font-size:13px; line-height:1.5;
            background:#0d1319; user-select:none; overflow:hidden; min-width:34px; direction:ltr; }
  textarea { flex:1; border:0; outline:0; resize:none; background:transparent; color:var(--fg);
             font-size:13.5px; line-height:1.5; padding:10px 12px; direction:ltr; text-align:left;
             white-space:pre; overflow:auto; tab-size:4; }
  .console { flex:1 1 50%; background:#05080b; border:1px solid var(--line); border-radius:10px;
             padding:10px 12px; overflow:auto; font-size:13px; line-height:1.55; direction:ltr;
             text-align:left; white-space:pre-wrap; word-break:break-word; min-height:100px; }
  .console .out { color:var(--fg); }
  .console .err { color:var(--red); }
  .console .sys { color:var(--dim); }
  .console .ok { color:var(--green); }
  .console .warn { color:var(--amber); }
  .bar { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  .files { display:flex; gap:8px; align-items:center; flex-wrap:wrap; color:var(--dim); font-size:13px; }
  .files a { color:var(--accent); text-decoration:none; }
  .chip { background:#182029; border:1px solid var(--line); border-radius:20px; padding:5px 12px;
          font-size:13px; cursor:pointer; }
  .chip:hover { border-color:var(--accent); }
  #login { position:fixed; inset:0; background:var(--bg); display:flex; align-items:center;
           justify-content:center; flex-direction:column; gap:14px; padding:24px; text-align:center; }
  #login input { font-size:22px; letter-spacing:6px; text-align:center; background:var(--panel);
                 border:1px solid var(--line); color:var(--fg); border-radius:10px; padding:12px; width:220px; }
  #login p { color:var(--dim); font-size:13px; max-width:340px; line-height:1.6; }
  .hidden { display:none !important; }
  @media (max-width:640px){ header h1{font-size:13px} button{padding:8px 11px; font-size:13px} }
</style>
</head>
<body>
<div id="login">
  <h1>مشغّل بايثون</h1>
  <input id="loginCode" inputmode="numeric" autocomplete="one-time-code" placeholder="000000" maxlength="8">
  <button class="primary" onclick="login()">دخول</button>
  <p>الكود بيطلع من البوت: ابعت <b>/web</b> في تليجرام وهتلاقي كود صالح 15 دقيقة.</p>
  <p id="loginerr" style="color:var(--red)"></p>
</div>

<div id="app" class="hidden" style="display:flex; flex-direction:column; height:100%">
<header>
  <span class="dot"></span>
  <h1>مشغّل بايثون</h1>
  <span class="sp"></span>
  <button class="primary" id="runbtn" onclick="run()">▶ شغّل</button>
  <button class="stop" id="stopbtn" onclick="stopRun()" disabled>■ وقف</button>
</header>
<main>
  <div class="bar">
    <select id="taskpick" onchange="loadTask(this.value)">
      <option value="">اختار مهمة جاهزة…</option>
    </select>
    <span class="sp" style="flex:1"></span>
    <label class="chip" for="file">＋ ارفع ملف</label>
    <input id="file" type="file" multiple style="display:none" onchange="upload()">
  </div>
  <div class="bar">
    <input id="tgcmd" placeholder="أمر تيليجرام: me · chats · last @user · send @user النص · help"
           style="flex:1;min-width:200px" onkeydown="if(event.key==='Enter')tgRun()">
    <button onclick="tgRun()">تيليجرام</button>
  </div>
  <div class="files" id="files"></div>
  <div class="editor">
    <div class="gutter" id="gutter">1</div>
    <textarea id="code" spellcheck="false"></textarea>
  </div>
  <div class="console" id="console"><span class="sys">جاهز. الكود اللي فوق هو اللي هيتشغل.</span></div>
</main>
</div>

<script>
const $ = id => document.getElementById(id);
let current = null;

async function login(){
  const code = $('loginCode').value.trim();
  const r = await fetch('/api/login', {method:'POST', body: JSON.stringify({code})});
  if (r.ok) { $('login').classList.add('hidden'); $('app').classList.remove('hidden'); boot(); }
  else { $('loginerr').textContent = 'الكود غلط أو انتهت صلاحيته — ابعت /web تاني.'; }
}

function gutter(){
  const lines = $('code').value.split('\n').length;
  let s = ''; for (let i=1;i<=lines;i++) s += i + '\n';
  $('gutter').textContent = s;
  $('gutter').scrollTop = $('code').scrollTop;
}
$('code').addEventListener('input', gutter);
$('code').addEventListener('scroll', () => { $('gutter').scrollTop = $('code').scrollTop; });
$('code').addEventListener('keydown', e => {
  if (e.key === 'Tab') { e.preventDefault();
    const s = $('code').selectionStart, en = $('code').selectionEnd;
    const v = $('code').value;
    $('code').value = v.slice(0,s) + '    ' + v.slice(en);
    $('code').selectionStart = $('code').selectionEnd = s + 4; gutter(); }
});

function out(text, cls){
  const c = $('console');
  const span = document.createElement('span');
  span.className = cls || 'out'; span.textContent = text;
  c.appendChild(span); c.scrollTop = c.scrollHeight;
}

async function boot(){
  const st = await (await fetch('/api/state')).json();
  const sel = $('taskpick');
  st.tasks.forEach(t => { const o = document.createElement('option'); o.value=t.id; o.textContent=t.title; sel.appendChild(o); });
  window.TASKS = st.tasks;
  if (!window._loaded && st.tasks.length){ loadTask(st.tasks[0].id); window._loaded = 1; }
  files(st.files);
  if (!window._histShown){ window._histShown = 1; showHistory(st.history || []); }
}
function showHistory(list){
  if (!list.length) return;
  out('\n$ سجل التشغيلات المحفوظ\n', 'sys');
  list.slice(-10).forEach(h => {
    const when = new Date((h.ts || 0) * 1000).toLocaleString('ar-EG');
    out('\n— ' + when + ' · exit ' + h.exit + ' · ' + h.duration + 's\n', 'warn');
    const first = (h.code || '').split('\n').slice(0, 3).join('\n> ');
    out('> ' + first + '\n', 'sys');
    if (h.output) out(h.output, h.exit === 0 ? 'out' : 'err');
  });
  out('\n$ جاهز. الكود اللي فوق هو اللي هيتشغل.\n', 'sys');
}
function loadTask(id){
  const t = (window.TASKS||[]).find(x => x.id === id);
  if (!t) return;
  $('code').value = t.code; gutter();
  out('\n$ محمّل: ' + t.title + '\n', 'sys');
}
function files(list){
  const box = $('files'); box.innerHTML = '';
  if (!list.length){ box.innerHTML = '<span>مفيش ملفات مرفوعة</span>'; return; }
  list.forEach(f => {
    const a = document.createElement('a');
    a.href = '/api/download/' + encodeURIComponent(f); a.textContent = '⬇ ' + f;
    box.appendChild(a);
  });
}
async function upload(){
  const fd = new FormData();
  for (const f of $('file').files) fd.append('files', f, f.name);
  const r = await fetch('/api/upload', {method:'POST', body: fd});
  const j = await r.json(); files(j.files);
  out('\n$ اترفع: ' + j.saved.join(', ') + '\n', 'sys');
}
async function run(){
  const code = $('code').value;
  if (!code.trim()) return;
  $('console').innerHTML = '';
  out('$ python main.py\n', 'sys');
  const r = await fetch('/api/run', {method:'POST', body: JSON.stringify({code})});
  if (!r.ok){ out('مش قادر أبدأ: ' + (await r.text()) + '\n', 'err'); return; }
  const j = await r.json();
  current = j.run_id;
  $('runbtn').disabled = true; $('stopbtn').disabled = false;
  const es = new EventSource('/api/stream/' + current);
  es.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === 'out') out(m.text, 'out');
    else if (m.type === 'err') out(m.text, 'err');
    else if (m.type === 'sys') out(m.text, 'warn');
    else if (m.type === 'done') {
      out('\n[exit ' + m.exit + ' · ' + m.duration.toFixed(1) + 's' +
          (m.timed_out ? ' · اتوقف بالوقت' : '') + ']\n', m.exit === 0 ? 'ok' : 'err');
      if (m.files && m.files.length) {
        out('ملفات: ', 'sys');
        m.files.forEach(f => {
          const a = document.createElement('a');
          a.href = '/api/download/' + encodeURIComponent(f); a.textContent = f + ' ';
          $('console').appendChild(a);
        });
        out('\n', 'sys');
      }
      es.close(); $('runbtn').disabled = false; $('stopbtn').disabled = true;
      boot();
    }
  };
  es.onerror = () => { es.close(); $('runbtn').disabled = false; $('stopbtn').disabled = true; };
}
async function tgRun(){
  const raw = $('tgcmd').value.trim();
  if (!raw) { out('\n$ اكتب أمر تيليجرام الأول، مثال: me\n', 'warn'); return; }
  if (raw === 'help') {
    out('\n$ أوامر: me · login-start --phone +20... · login-finish --code 12345 · chats · last @user · ' +
        'send @user النص · search-username name · search-phone +20... · export @user · media @user · ' +
        'members @group · join https://t.me/+abc\n', 'sys');
    return;
  }
  const args = raw.split(/\s+/);
  out('\n$ tg ' + raw + '\n', 'sys');
  const r = await fetch('/api/tg', {method:'POST', body: JSON.stringify({args})});
  if (!r.ok) { out('مش قادر أشغّل الأمر: ' + (await r.text()) + '\n', 'err'); return; }
  const j = await r.json();
  out((j.text || '') + '\n', j.ok ? 'out' : 'err');
}
async function stopRun(){
  if (!current) return;
  await fetch('/api/stop/' + current, {method:'POST'});
  out('\n$ اتطلب الإيقاف\n', 'warn');
}
gutter();

// a valid session cookie should skip the code box entirely, including after a
// restart of the service
(async () => {
  try {
    const r = await fetch('/api/state');
    if (r.ok) {
      $('login').classList.add('hidden');
      $('app').classList.remove('hidden');
      boot();
    }
  } catch (e) {}
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# One-time codes (shared with the bot through a file in DATA_DIR)
# --------------------------------------------------------------------------- #

CODES = {}            # in memory only, never written to disk or to the store
CODES_LOCK = threading.Lock()


def history_path(uid):
    d = os.path.join(P.DATA_DIR, "history")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "%d.json" % int(uid))


def load_history(uid, limit=40):
    try:
        with open(history_path(uid), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data[-limit:] if isinstance(data, list) else []
    except Exception:
        return []


def add_history(uid, entry):
    """Keep the last runs on disk and in the store, so a restart keeps them."""
    data = load_history(uid, limit=39) + [entry]
    try:
        with open(history_path(uid), "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return
    if P.store is not None:
        try:
            P.store.queue("data/history/%d.json" % int(uid),
                          json.dumps(data, ensure_ascii=False).encode("utf-8"))
        except Exception:  # noqa: BLE001
            pass


def issue_code(user_id):
    """A one-time login code. Kept in memory: a restart makes an unused code dead."""
    code = "%06d" % secrets.randbelow(1000000)
    now = time.time()
    with CODES_LOCK:
        for k in [k for k, v in CODES.items() if v.get("exp", 0) <= now]:
            CODES.pop(k, None)
        CODES[code] = {"user": int(user_id), "exp": now + CODE_TTL}
    return code


def consume_code(code):
    now = time.time()
    key = str(code).strip()
    with CODES_LOCK:
        entry = CODES.get(key)
        if not entry or entry.get("exp", 0) <= now:
            return None
        CODES.pop(key, None)
        return entry["user"]


_WEB_SECRET = ""


def secret():
    """Cookie signing key.

    PYRUN_WEB_SECRET comes from the host's environment, so it survives a restart
    without ever being written to the store or to git. Without it the key is
    per-process: the bot still works, and a restart asks for a new login code.
    """
    global _WEB_SECRET
    if _WEB_SECRET:
        return _WEB_SECRET
    env = (os.environ.get("PYRUN_WEB_SECRET") or "").strip()
    if env:
        _WEB_SECRET = env
    else:
        _WEB_SECRET = secrets.token_hex(32)
        P.log("web secret: PYRUN_WEB_SECRET is not set, using a per-process key")
    return _WEB_SECRET


def make_cookie(user_id):
    msg = "%d:%d" % (user_id, int(time.time()))
    sig = hmac.new(secret().encode(), msg.encode(), "sha256").hexdigest()[:32]
    return "%s.%s" % (msg, sig)


def read_cookie(value):
    try:
        msg, sig = value.rsplit(".", 1)
        want = hmac.new(secret().encode(), msg.encode(), "sha256").hexdigest()[:32]
        if not hmac.compare_digest(sig, want):
            return None
        uid, ts = msg.split(":")
        if time.time() - int(ts) > COOKIE_TTL:
            return None
        return int(uid)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Streaming run
# --------------------------------------------------------------------------- #

def stream_run(user_id, code, emit, run_id):
    """Run code with live output. emit(kind, text) pushes chunks to the client."""
    run_dir = os.path.join(P.user_root(user_id), "runs", run_id)
    os.makedirs(os.path.join(run_dir, ".tmp"), exist_ok=True)
    fdir = P.user_files_dir(user_id)
    for name in os.listdir(fdir):
        src = os.path.join(fdir, name)
        if os.path.isfile(src):
            try:
                shutil.copy2(src, os.path.join(run_dir, name))
            except OSError:
                pass
    with open(os.path.join(run_dir, "main.py"), "w", encoding="utf-8") as fh:
        fh.write(code)

    before = P.list_files(run_dir, skip=("main.py",))
    env = P.clean_env(run_dir)
    started = time.time()
    timed_out = False

    proc = subprocess.Popen(
        [sys.executable, "-u", "-s", "main.py"], cwd=run_dir, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        preexec_fn=P._preexec(P.CPU_LIMIT, P.MEM_MB * 1024 * 1024, P.FILE_MB * 1024 * 1024),
    )
    with RUNS_LOCK:
        entry = RUNS.setdefault(run_id, {"queue": None, "user": user_id, "cancelled": False})
        entry["proc"] = proc
    deadline = started + P.TIME_LIMIT

    def pump(stream, kind):
        for chunk in iter(lambda: stream.readline(4096), b""):
            if chunk:
                emit(kind, chunk.decode("utf-8", "replace"))

    threads = [threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True)]
    for t in threads:
        t.start()
    while proc.poll() is None and time.time() < deadline:
        time.sleep(0.2)
    if proc.poll() is None:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), 9)
        except Exception:
            proc.kill()
    for t in threads:
        t.join(timeout=2)
    duration = time.time() - started
    after = P.list_files(run_dir, skip=("main.py",))
    created = [k for k in after if k not in before and not k.startswith(".")]
    with RUNS_LOCK:
        info = RUNS.pop(run_id, {})
    return {"run_id": run_id, "run_dir": run_dir, "exit": proc.returncode,
            "duration": duration, "timed_out": timed_out,
            "cancelled": bool(info.get("cancelled")), "files": created}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    server_version = "pyrunner-web"

    def log_message(self, *a):
        return

    # -- helpers ---------------------------------------------------------- #
    def user(self):
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "pyw":
                return read_cookie(urllib.parse.unquote(v))
        return None

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text, status=200, ctype="text/plain; charset=utf-8"):
        body = text.encode() if isinstance(text, str) else text
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    # -- routes ----------------------------------------------------------- #
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            return self.send_json({"ok": True, "uptime_s": int(time.time() - P.START_TS), "active": len(RUNS),
                                   "secret_source": "env" if (os.environ.get("PYRUN_WEB_SECRET") or "").strip() else "process",
                                   "secret_fp": hashlib.sha256(secret().encode()).hexdigest()[:8],
                                   "store": bool(P.store is not None and P.store.enabled())})
        if path in ("/", "/index.html"):
            return self.send_text(PAGE, ctype="text/html; charset=utf-8")
        uid = self.user()
        if uid is None:
            return self.send_json({"error": "auth"}, 401)
        if path == "/api/state":
            files = sorted(os.listdir(P.user_files_dir(uid)))
            tasks = [{"id": t[1], "title": t[0], "code": t[2]} for t in TASKS]
            return self.send_json({"tasks": tasks, "files": files,
                                   "history": load_history(uid)})
        if path.startswith("/api/download/"):
            name = P.safe_name(urllib.parse.unquote(path.split("/api/download/", 1)[1]))
            p = os.path.join(P.user_files_dir(uid), name)
            if not os.path.isfile(p):
                return self.send_json({"error": "no such file"}, 404)
            with open(p, "rb") as fh:
                return self.send_text(fh.read(), ctype="application/octet-stream")
        if path.startswith("/api/stream/"):
            return self.stream(path.rsplit("/", 1)[1], uid)
        return self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/login":
            try:
                code = json.loads(self.body() or b"{}").get("code", "")
            except Exception:
                code = ""
            uid = consume_code(code)
            if uid is None:
                return self.send_json({"error": "bad code"}, 403)
            self.send_response(200)
            self.send_header("Set-Cookie", "pyw=%s; Path=/; Max-Age=%d; SameSite=Lax" %
                             (urllib.parse.quote(make_cookie(uid)), COOKIE_TTL))
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        uid = self.user()
        if uid is None:
            return self.send_json({"error": "auth"}, 401)
        if path == "/api/run":
            code = json.loads(self.body() or b"{}").get("code", "")
            ok, used, limit = P.quota_check_and_count(uid)
            if not ok:
                return self.send_json({"error": "quota %d/%d" % (used, limit)}, 429)
            run_id = self.start(code, uid)
            return self.send_json({"run_id": run_id})
        if path == "/api/tg":
            try:
                args = json.loads(self.body() or b"{}").get("args") or []
            except Exception:
                return self.send_json({"ok": False, "text": "الأمر مش مفهوم."}, 400)
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                return self.send_json({"ok": False, "text": "الأمر لازم يكون قائمة كلمات."}, 400)
            ok, text = P.tg_run(uid, args)
            return self.send_json({"ok": ok, "text": text})
        if path == "/api/upload":
            return self.upload(uid)
        if path.startswith("/api/stop/"):
            rid = path.rsplit("/", 1)[1]
            with RUNS_LOCK:
                info = RUNS.get(rid)
            if info and info.get("proc"):
                info["cancelled"] = True
                try:
                    os.killpg(os.getpgid(info["proc"].pid), 9)
                except Exception:
                    try:
                        info["proc"].kill()
                    except Exception:
                        pass
                return self.send_json({"stopped": True})
            return self.send_json({"stopped": False})
        return self.send_json({"error": "not found"}, 404)

    def start(self, code, uid):
        rid = "web-" + uuid.uuid4().hex[:10]
        q = queue.Queue()
        with RUNS_LOCK:
            RUNS[rid] = {"queue": q, "proc": None, "user": uid, "cancelled": False}

        chunks = []

        def emit(kind, text):
            chunks.append((kind, text))
            q.put({"type": kind, "text": text})

        def work():
            started = time.time()
            try:
                res = stream_run(uid, code, emit, rid)
            except Exception as e:  # noqa: BLE001
                q.put({"type": "err", "text": "خطأ في التشغيل: %s\n" % e})
                q.put({"type": "done", "exit": -1, "duration": 0.0, "timed_out": False, "files": []})
                q.put(None)
                return
            q.put({"type": "done", "exit": res["exit"], "duration": res["duration"],
                   "timed_out": res["timed_out"], "files": res["files"]})
            q.put(None)
            try:
                add_history(uid, {
                    "ts": int(started),
                    "code": code[:4000],
                    "output": "".join(t for k, t in chunks if k in ("out", "err"))[-6000:],
                    "exit": res["exit"],
                    "duration": round(float(res["duration"]), 1),
                    "timed_out": bool(res["timed_out"]),
                })
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=work, daemon=True).start()
        return rid

    def stream(self, rid, uid):
        with RUNS_LOCK:
            info = RUNS.get(rid)
        if not info or info.get("user") != uid:
            return self.send_json({"error": "no run"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = info["queue"]
        try:
            while True:
                try:
                    item = q.get(timeout=20)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
                self.wfile.write(("data: " + json.dumps(item, ensure_ascii=False) + "\n\n").encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def upload(self, uid):
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r"boundary=([^;]+)", ctype)
        if not m:
            return self.send_json({"error": "no boundary"}, 400)
        boundary = ("--" + m.group(1)).encode()
        raw = self.body()
        saved = []
        for part in raw.split(boundary):
            if b'filename="' not in part:
                continue
            head, _, data = part.partition(b"\r\n\r\n")
            fn = re.search(rb'filename="([^"]*)"', head)
            if not fn:
                continue
            name = P.safe_name(fn.group(1).decode("utf-8", "replace"))
            data = data.rstrip(b"\r\n-")
            if len(data) > P.UPLOAD_MAX_MB * 1024 * 1024:
                continue
            with open(os.path.join(P.user_files_dir(uid), name), "wb") as fh:
                fh.write(data)
            if P.store is not None:
                try:
                    P.store.queue("data/files/%d/%s" % (int(uid), name), data)
                except Exception:  # noqa: BLE001
                    pass
            saved.append(name)
        return self.send_json({"saved": saved,
                               "files": sorted(os.listdir(P.user_files_dir(uid)))})


def serve(port):
    if P.store is not None:
        try:
            P.store.start()
        except Exception:  # noqa: BLE001
            pass
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    P.log("web terminal on :%d" % port)
    return srv


if __name__ == "__main__":
    P.DATA_DIR = P._env("PYRUN_DATA", P.DATA_DIR)
    os.makedirs(P.DATA_DIR, exist_ok=True)
    port = P._env_int("PYRUN_WEB_PORT", 8080)
    serve(port)
    print("http://127.0.0.1:%d  (code: python3 -c \"import webui;print(webui.issue_code(%d))\" % (port, P.OWNER_ID))")
    while True:
        time.sleep(3600)
