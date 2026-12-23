# -*- coding: utf-8 -*-
"""
أداة تيليجرام شاملة بحسابك إنت (Telethon) — نسخة أوامر، من غير أي أسئلة تفاعلية.

التثبيت:  pip install telethon
الإعداد:  حط API_ID و API_HASH في متغيّرات البيئة (مش جوه الملف) من
          https://my.telegram.org/apps

الأوامر: بحث برقم، بحث بيوزر، إرسال رسالة، قائمة الشاتات، آخر رسائل،
تصدير محادثة، تنزيل وسائط، أعضاء مجموعة، انضمام برابط، معلومات حسابي.

ليه اتغيّرت: الأداة الأصلية كانت بتسأل بـ input() وده مش بيشتغل في البوت ولا
في واجهة الترمنال، فكل خطوة بقت أمرًا واختياراته في نفس السطر. وكمان فيه
إصلاحان حقيقيان: بقت بتمرّر الكيان (entity) نفسه بدل user.id في
iter_messages/send_message/iter_participants — اللي كان بيكسر القنوات
والمجموعات — ومعالجة FloodWait بقت على كل أمر، مش على الانضمام بس.

أمثلة:
    python3 telegram_toolkit.py me
    python3 telegram_toolkit.py login-start --phone +2010...
    python3 telegram_toolkit.py login-finish --code 12345
    python3 telegram_toolkit.py search-phone +2010...
    python3 telegram_toolkit.py search-username durov
    python3 telegram_toolkit.py send @durov "أهلاً"
    python3 telegram_toolkit.py chats --limit 30
    python3 telegram_toolkit.py last @durov --limit 10
    python3 telegram_toolkit.py export @durov --limit 500
    python3 telegram_toolkit.py media @durov --limit 5
    python3 telegram_toolkit.py members @group --limit 50
    python3 telegram_toolkit.py join https://t.me/+abc123
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys

API_ID = (os.environ.get("TELEGRAM_API_ID") or os.environ.get("API_ID") or "").strip()
API_HASH = (os.environ.get("TELEGRAM_API_HASH") or os.environ.get("API_HASH") or "").strip()
SESSION = os.environ.get("TG_SESSION") or "tg_tool_session"
DOWNLOAD_DIR = os.environ.get("TG_DOWNLOAD_DIR") or "downloads"
MAX_FLOOD_WAIT = int(os.environ.get("TG_MAX_FLOOD_WAIT", "120"))
PIP_PACKAGE = os.environ.get("TG_PIP_PACKAGE", "telethon")

HELP = """
1  بحث برقم موبايل
2  بحث بيوزرنيم
3  إرسال رسالة (يوزر أو رقم)
4  قائمة الشاتات
5  آخر رسائل شات
6  تصدير محادثة لملف نصي
7  تنزيل وسائط من شات
8  أعضاء مجموعة
9  انضمام برابط قناة/جروب
0  معلومات حسابي
خروج
"""


class ToolkitError(Exception):
    """مشكلة المستخدم يقدر يتصرف فيها."""


# --------------------------------------------------------------------------- #
# الاعتماد والجلسة
# --------------------------------------------------------------------------- #

def credentials():
    if not API_ID or not API_HASH:
        raise ToolkitError("حط API_ID و API_HASH في متغيّرات البيئة (من my.telegram.org/apps).")
    try:
        return int(API_ID), API_HASH
    except ValueError:
        raise ToolkitError("API_ID لازم يكون رقم.")


def load_session(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ToolkitError("ملف الجلسة %s تالف — امسحه وابدأ login-start من جديد." % path)


def save_session(path, session_str, phone=""):
    data = load_session(path)
    data["session"] = session_str
    if phone:
        data["phone"] = phone
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


DEPS_DIR = os.path.join(os.path.expanduser("~"), ".tg_deps")


def import_telethon(auto_install=True):
    """Import telethon, installing it once into a private folder if needed."""
    for path in (DEPS_DIR,):
        if path not in sys.path and os.path.isdir(path):
            sys.path.insert(0, path)
    try:
        import telethon  # noqa: F401
        return telethon
    except ImportError:
        pass
    if not auto_install:
        raise ToolkitError("مكتبة telethon مش متسطّبة: pip install telethon")
    print("بسطّب telethon أول مرة…", file=sys.stderr)
    try:
        os.makedirs(DEPS_DIR, exist_ok=True)
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--no-input",
                        "--disable-pip-version-check", "--target", DEPS_DIR, PIP_PACKAGE],
                       check=True, timeout=240)
    except Exception as e:  # noqa: BLE001
        raise ToolkitError("مقدرتش أسطّب telethon: %s" % e)
    if DEPS_DIR not in sys.path:
        sys.path.insert(0, DEPS_DIR)
    import telethon  # noqa: F811
    return telethon


def build_client(session_path, allow_empty=False):
    api_id, api_hash = credentials()          # fail fast, before any install
    import_telethon()
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    s = load_session(session_path).get("session") or ""
    if not s and not allow_empty:
        raise ToolkitError("مفيش جلسة محفوظة في %s. اعمل login-start الأول." % session_path)
    return TelegramClient(StringSession(s), api_id, api_hash, device_model="pyrunner-cli")


async def connected(args, allow_empty=False):
    """A connected client; the caller disconnects in a finally block."""
    client = build_client(args.session, allow_empty=allow_empty)
    await client.connect()
    return client


# --------------------------------------------------------------------------- #
# FloodWait على كل أمر
# --------------------------------------------------------------------------- #

async def guarded(call, *a, **kw):
    import_telethon()
    from telethon.errors import FloodWaitError
    try:
        return await call(*a, **kw)
    except FloodWaitError as e:
        wait = int(getattr(e, "seconds", 0) or 0) + 1
        if wait > MAX_FLOOD_WAIT:
            raise ToolkitError("فلود — استنى %d ثانية قبل المحاولة الجاية." % wait)
        print("فلود — استنى %d ثانية، وبعدها هجرب مرة واحدة كمان." % wait, file=sys.stderr)
        await asyncio.sleep(wait)
        try:
            return await call(*a, **kw)
        except FloodWaitError as e2:
            raise ToolkitError("فلود — استنى %d ثانية وجرّب بعدها."
                               % (int(getattr(e2, "seconds", 0) or 0) + 1))


# --------------------------------------------------------------------------- #
# الكيانات: نرجّع الكيان نفسه ونمرّره، مش .id
# --------------------------------------------------------------------------- #

async def resolve(client, target):
    """رقم → استيراد جهة اتصال ثم المستخدم؛ غير كده → get_entity.

    بترجّع الكيان (User/Chat/Channel). الأمر اللي بيستخدمها لازم يمرّرها هي
    نفسها لـ iter_messages/send_message/iter_participants، لأن تمرير .id
    بيكسر القنوات والمجموعات.
    """
    from telethon.tl.functions.contacts import ImportContactsRequest
    from telethon.tl.types import InputPhoneContact, User, Chat, Channel

    t = (target or "").strip()
    if not t:
        raise ToolkitError("لازم تحدد شات: يوزر أو رقم أو id.")
    if t.startswith("+") or t.replace("+", "").replace(" ", "").isdigit():
        phone = t if t.startswith("+") else "+" + t
        res = await guarded(client, ImportContactsRequest(
            [InputPhoneContact(client_id=0, phone=phone, first_name=" ", last_name="")]))
        if not getattr(res, "users", None):
            print("الرقم مش ظاهر على تيليجرام (غير مسجّل أو صاحبه مخفي رقمه)")
            return None
        return res.users[0]
    try:
        if t.lstrip("-").isdigit():
            ent = await guarded(client.get_entity, int(t))
        else:
            ent = await guarded(client.get_entity, t)
    except ToolkitError:
        raise
    except Exception as e:  # noqa: BLE001 - نفس رسالة الأداة الأصلية
        raise ToolkitError("مش لاقي الحساب: %s" % e)
    if not isinstance(ent, (User, Chat, Channel)):
        raise ToolkitError("مش لاقي الحساب: %s" % t)
    return ent


def label(ent):
    return (getattr(ent, "username", None) or str(getattr(ent, "id", "chat")))


# --------------------------------------------------------------------------- #
# الأوامر — بنفس صياغة الأداة الأصلية
# --------------------------------------------------------------------------- #

async def show_entity(client, target):
    user = await resolve(client, target)
    if not user:
        return None
    print("الاسم:", getattr(user, "first_name", "") or getattr(user, "title", ""),
          getattr(user, "last_name", ""))
    print("ID:", user.id)
    if getattr(user, "username", None):
        print("Username: @" + user.username)
        print("رابط: https://t.me/" + user.username)
    return user


async def send_msg(client, target, text):
    user = await resolve(client, target)
    if user:
        await guarded(client.send_message, user, text)
        print("اتبعتت ✔")


async def list_dialogs(client, limit=30):
    rows = []
    async for d in client.iter_dialogs(limit=limit):
        kind = "قناة" if d.is_channel else ("جروب" if d.is_group else "شخص")
        print(f"- {d.name} [{kind}] id={d.id}")
        rows.append({"name": d.name, "kind": kind, "id": d.id})
    return rows


async def last_messages(client, target, limit=10):
    user = await resolve(client, target)
    if not user:
        return []
    rows = []
    async for m in client.iter_messages(user, limit=limit):
        who = "أنا" if m.out else "هو"
        when = m.date.strftime("%Y-%m-%d %H:%M") if getattr(m, "date", None) else "?"
        print(f"[{when}] {who}: {(m.text or '').strip()[:200]}")
        rows.append({"id": m.id, "date": m.date.isoformat() if getattr(m, "date", None) else None,
                     "who": who, "text": m.text or ""})
    return rows


async def export_chat(client, target, limit=500, out=""):
    user = await resolve(client, target)
    if not user:
        return None
    path = out or f"chat_{label(user)}.txt"
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        async for m in client.iter_messages(user, limit=limit):
            who = "أنا" if m.out else "هو"
            when = m.date.strftime("%Y-%m-%d %H:%M") if getattr(m, "date", None) else "?"
            f.write(f"[{when}] {who}: {m.text or ''}\n")
            n += 1
    print(f"اتصدّر {n} رسالة في {path}")
    return {"file": path, "count": n}


async def download_media(client, target, limit=10, scan=200):
    user = await resolve(client, target)
    if not user:
        return []
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    got, saved = 0, []
    async for m in client.iter_messages(user, limit=scan):
        if m.media:
            p = await client.download_media(m, file=DOWNLOAD_DIR)
            if p:
                saved.append(p)
            got += 1
            if got >= limit:
                break
    print(f"اتنزّل {got} ملف في {DOWNLOAD_DIR}/")
    return saved


async def members(client, target, limit=50):
    user = await resolve(client, target)
    if not user:
        return []
    rows = []
    try:
        async for u in client.iter_participants(user, limit=limit):
            uname = ("@" + u.username) if u.username else ""
            print(f"- {u.first_name or ''} {u.last_name or ''} {uname} id={u.id}")
            rows.append({"id": u.id, "name": f"{u.first_name or ''} {u.last_name or ''}".strip(),
                         "username": uname})
    except Exception as e:  # noqa: BLE001 - نفس سلوك الأداة الأصلية
        print("مش مجموعة ولا مش مسموح:", e)
    return rows


async def join_link(client, link):
    from telethon.tl.functions.channels import JoinChannelRequest
    from telethon.tl.functions.messages import ImportChatInviteRequest
    link = (link or "").strip()
    if not link:
        raise ToolkitError("لازم تحدد رابط الدعوة.")
    if "joinchat/" in link or "+" in link:
        h = link.rstrip("/").split("/")[-1].lstrip("+")
        await guarded(client, ImportChatInviteRequest(h))
    else:
        await guarded(client, JoinChannelRequest, link)
    print("اتضم ✔")


# --------------------------------------------------------------------------- #
# الدخول: خطوتين، من غير input()
# --------------------------------------------------------------------------- #

async def login_start(args):
    client = await connected(args, allow_empty=True)
    try:
        phone = args.phone.strip()
        if not phone.startswith("+"):
            phone = "+" + phone
        await guarded(client.send_code_request, phone)
        save_session(args.session, client.session.save(), phone)
        print("بعته كود على %s.\nالخطوة الجاية: login-finish --code <الكود اللي وصلك في تيليجرام>" % phone)
    finally:
        await client.disconnect()


async def login_finish(args):
    from telethon.errors import SessionPasswordNeededError
    phone = args.phone or load_session(args.session).get("phone") or ""
    if not phone:
        raise ToolkitError("مش عارف الرقم — ابعت --phone مع الأمر.")
    client = await connected(args, allow_empty=True)
    try:
        try:
            await guarded(client.sign_in, phone=phone, code=args.code.strip())
        except SessionPasswordNeededError:
            if not args.password:
                raise ToolkitError("الحساب عليه تحقق بخطوتين — ابعت --password مع الأمر.")
            await guarded(client.sign_in, password=args.password)
        me = await guarded(client.get_me)
        save_session(args.session, client.session.save(), phone)
        print("اتسجلت الدخول بحسابك:", getattr(me, "first_name", ""), "| id:", getattr(me, "id", ""))
    finally:
        await client.disconnect()


async def my_account(args):
    client = await connected(args)
    try:
        me = await guarded(client.get_me)
        if me is None:
            raise ToolkitError("مش مسجّل دخول. اعمل login-start.")
        print("اسمك:", me.first_name, "| id:", me.id, "| @" + (me.username or ""))
    finally:
        await client.disconnect()


# --------------------------------------------------------------------------- #
# سطر الأوامر
# --------------------------------------------------------------------------- #

def build_parser():
    p = argparse.ArgumentParser(
        prog="telegram_toolkit.py",
        description="أدوات تيليجرام من غير أي أسئلة تفاعلية: كل أمر واختياراته في سطر واحد.",
        epilog="الاعتماد: API_ID و API_HASH من متغيّرات البيئة. الجلسة في ملف %s." % SESSION)
    p.add_argument("--session", default=SESSION, help="ملف الجلسة (افتراضي: %(default)s)")
    p.add_argument("--json", action="store_true", help="اطبع JSON للبرامج بدل النص")
    sub = p.add_subparsers(dest="cmd", metavar="الأمر")

    def add(name, func, desc, **flags):
        sp = sub.add_parser(name, help=desc, description=desc)
        sp.add_argument("--session", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        sp.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        for flag, opts in flags.items():
            sp.add_argument(flag, **opts)
        sp.set_defaults(func=func)

    add("me", my_account, "معلومات حسابي")
    add("login-start", login_start, "يبعت كود الدخول (أول خطوة)",
        **{"--phone": dict(required=True, help="رقمك بصيغة دولية +20...")})
    add("login-finish", login_finish, "يكمّل الدخول بالكود",
        **{"--code": dict(required=True, help="الكود اللي وصلك في تيليجرام"),
           "--phone": dict(default="", help="الرقم لو مش محفوظ"),
           "--password": dict(default="", help="باسورد التحقق بخطوتين لو مفعّل")})
    add("search-phone", lambda a: _show(a, a.phone), "بحث برقم موبايل",
        **{"phone": dict(help="الرقم بصيغة دولية")})
    add("search-username", lambda a: _show(a, a.username), "بحث بيوزرنيم",
        **{"username": dict(help="اليوزر بدون @ أو به")})
    add("send", _send, "إرسال رسالة (يوزر أو رقم)",
        **{"chat": dict(help="يوزر أو رقم أو id"), "text": dict(nargs="+", help="نص الرسالة")})
    add("chats", _chats, "قائمة الشاتات",
        **{"--limit": dict(type=int, default=30)})
    add("last", _last, "آخر رسائل شات",
        **{"chat": dict(help="يوزر أو رقم أو id"), "--limit": dict(type=int, default=10)})
    add("export", _export, "تصدير محادثة لملف نصي",
        **{"chat": dict(help="يوزر أو رقم أو id"), "--limit": dict(type=int, default=500),
           "--out": dict(default="", help="اسم الملف (افتراضي chat_<name>.txt)")})
    add("media", _media, "تنزيل وسائط من شات",
        **{"chat": dict(help="يوزر أو رقم أو id"), "--limit": dict(type=int, default=10),
           "--scan": dict(type=int, default=200, help="عدد الرسائل المفحوصة")})
    add("members", _members, "أعضاء مجموعة",
        **{"group": dict(help="يوزر أو id الجروب"), "--limit": dict(type=int, default=50)})
    add("join", _join, "انضمام برابط قناة/جروب",
        **{"link": dict(help="https://t.me/... أو رابط دعوة +")})
    return p


async def _show(args, target):
    client = await connected(args)
    try:
        ent = await show_entity(client, target)
        if args.json and ent is not None:
            print(json.dumps({"id": ent.id, "username": getattr(ent, "username", None),
                              "title": getattr(ent, "title", None) or getattr(ent, "first_name", None)},
                             ensure_ascii=False))
    finally:
        await client.disconnect()


async def _send(args):
    client = await connected(args)
    try:
        await send_msg(client, args.chat, " ".join(args.text))
    finally:
        await client.disconnect()


async def _chats(args):
    client = await connected(args)
    try:
        rows = await list_dialogs(client, args.limit)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False))
    finally:
        await client.disconnect()


async def _last(args):
    client = await connected(args)
    try:
        rows = await last_messages(client, args.chat, args.limit)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False))
    finally:
        await client.disconnect()


async def _export(args):
    client = await connected(args)
    try:
        out = await export_chat(client, args.chat, args.limit, args.out)
        if args.json and out:
            print(json.dumps(out, ensure_ascii=False))
    finally:
        await client.disconnect()


async def _media(args):
    client = await connected(args)
    try:
        saved = await download_media(client, args.chat, args.limit, args.scan)
        if args.json:
            print(json.dumps(saved, ensure_ascii=False))
    finally:
        await client.disconnect()


async def _members(args):
    client = await connected(args)
    try:
        rows = await members(client, args.group, args.limit)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False))
    finally:
        await client.disconnect()


async def _join(args):
    client = await connected(args)
    try:
        await join_link(client, args.link)
    finally:
        await client.disconnect()


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        asyncio.run(args.func(args))
        return 0
    except ToolkitError as e:
        print(str(e), file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
