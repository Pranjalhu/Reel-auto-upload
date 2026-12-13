"""Instagram Reel Upload Bot — एक बार अकाउंट चुनो, कैप्शन दो, जितनी चाहो वीडियो भेजो।

फ़्लो:  🚀 नया अपलोड → ① अकाउंट चुनें (याद रहता है) → ② कैप्शन → ③ वीडियो भेजें → 🚀 शुरू
हर (वीडियो × अकाउंट) एक job बनकर DB की queue में जाता है — रीस्टार्ट के बाद भी वहीं से चलता है।
"""
import asyncio
import concurrent.futures
import logging
import secrets
import shutil
import time
from pathlib import Path

from pyrogram import Client, filters, idle
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup as Kb,
    Message,
)

import db
import ig
import ui
from config import (
    API_HASH,
    API_ID,
    BOT_TOKEN,
    DATA_DIR,
    MAX_ATTEMPTS,
    MAX_PARALLEL_UPLOADS,
    MEDIA_DIR,
    TMP_DIR,
    UPLOAD_GAP_SECONDS,
)
from ui import LINE, THIN, esc, num

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logging.getLogger("instagrapi").setLevel(logging.WARNING)
logging.getLogger("private_request").setLevel(logging.WARNING)
logging.getLogger("public_request").setLevel(logging.WARNING)
log = logging.getLogger("bot")

app = Client(
    "igbot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=str(DATA_DIR),
    parse_mode=ParseMode.HTML,
)

executor = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_PARALLEL_UPLOADS + 8)
LOOP: asyncio.AbstractEventLoop
DL_SEM: asyncio.Semaphore

STATE: dict[int, dict] = {}                 # लॉगिन/बायो वाले टेक्स्ट स्टेप
CODE_WAITERS: dict[int, concurrent.futures.Future] = {}
DRAFTS: dict[int, dict] = {}                # tg_id -> चल रहा नया अपलोड
RUNNING_ACCOUNTS: set[int] = set()
LAST_UPLOAD: dict[int, float] = {}          # account_id -> आखिरी अपलोड का समय
DIRTY_BATCHES: set[int] = set()
REFRESHING: set[int] = set()                # tg_id जिनका views-refresh चल रहा है

CODE_TIMEOUT = 300
PAGE = 8
RETRY_BACKOFF = [120, 300, 900, 1800, 3600, 7200]


# ═════════════════════════ छोटे helpers ═════════════════════════

async def safe_edit(msg: Message, text: str, markup=None):
    try:
        return await msg.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except MessageNotModified:
        return msg
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
        try:
            return await msg.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:  # noqa: BLE001
            return msg
    except Exception as e:  # noqa: BLE001
        log.debug("edit failed: %r", e)
        return None


async def send(chat_id: int, text: str, markup=None):
    try:
        return await app.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
        return await app.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)


def home_btn():
    return Btn("🏠 मेन्यू", callback_data="menu")


def pager(prefix: str, page: int, total: int, per: int = PAGE) -> list:
    pages = max(1, (total + per - 1) // per)
    if pages <= 1:
        return []
    row = []
    if page > 0:
        row.append(Btn("◀️", callback_data=f"{prefix}:{page - 1}"))
    row.append(Btn(f"{page + 1} / {pages}", callback_data="noop"))
    if page < pages - 1:
        row.append(Btn("▶️", callback_data=f"{prefix}:{page + 1}"))
    return row


def make_ask_code(tg_id: int):
    """Instagram कोड माँगे तो (worker thread से) यूज़र से पूछता है।"""
    def ask_code(prompt: str) -> str:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        CODE_WAITERS[tg_id] = fut
        try:
            asyncio.run_coroutine_threadsafe(send(tg_id, prompt), LOOP).result(timeout=60)
            code = fut.result(timeout=CODE_TIMEOUT)
            return "".join(ch for ch in code if ch.isalnum())
        except concurrent.futures.TimeoutError:
            asyncio.run_coroutine_threadsafe(send(tg_id, "⌛ कोड का समय खत्म हो गया।"), LOOP)
            return ""
        finally:
            if CODE_WAITERS.get(tg_id) is fut:
                CODE_WAITERS.pop(tg_id, None)

    return ask_code


# ═════════════════════════ मेन्यू ═════════════════════════

def menu_view(uid: int):
    accs = db.list_accounts(uid)
    bad = sum(a["status"] == "needs_login" for a in accs)
    q = db.queue_overview(uid)
    pending = q.get("pending", 0) + q.get("running", 0) + q.get("waiting_login", 0)
    t = db.totals(uid)
    lines = [
        ui.title("🎬", "REEL UPLOAD BOT"),
        f"👤 अकाउंट: <b>{len(accs)}</b>" + (f"   🔴 <b>{bad}</b> को लॉगिन चाहिए" if bad else ""),
        f"⏳ Queue में: <b>{pending}</b> अपलोड",
        f"👁 कुल Views: <b>{num(t['views'])}</b>   🎬 Reels: <b>{t['reels']}</b>",
        "",
        "👇 नीचे से चुनें",
    ]
    kb = Kb([
        [Btn("🚀 नया अपलोड", callback_data="up:new")],
        [Btn("📊 डैशबोर्ड", callback_data="dash:0"), Btn("👤 अकाउंट्स", callback_data="accs:0")],
        [Btn("📦 अपलोड स्टेटस", callback_data="queue"), Btn("❓ मदद", callback_data="help")],
    ])
    return "\n".join(lines), kb


HELP = (
    ui.title("❓", "HOW TO USE") + "\n"
    "<b>① अकाउंट जोड़ें</b>\n"
    "👤 अकाउंट्स → 🍪 Session ID से जोड़ें (सबसे भरोसेमंद) या 🔑 पासवर्ड से।\n\n"
    "<b>② अपलोड</b>\n"
    "🚀 नया अपलोड → अकाउंट टिक करें (चुनाव याद रहता है) → कैप्शन भेजें → "
    "जितनी चाहें वीडियो एक साथ भेजें → 🚀 अपलोड शुरू करें।\n"
    f"हर वीडियो हर चुने अकाउंट पर जाएगी, एक अकाउंट पर दो अपलोड के बीच ~{UPLOAD_GAP_SECONDS} सेकंड का गैप।\n\n"
    "<b>③ Views</b>\n"
    "📊 डैशबोर्ड → 🔄 रिफ्रेश। किसी अकाउंट पर टैप करें तो उसकी हर Reel के views और Instagram लिंक दिखेंगे।\n\n"
    "<b>④ बायो</b>\n"
    "अकाउंट खोलें → ✏️ बायो बदलें, या 👤 अकाउंट्स → ✏️ सभी का बायो।\n\n"
    f"{THIN}\n"
    "🛡 अपलोड कभी बीच में नहीं रुकता — फेल हो तो अपने आप दोबारा कोशिश, "
    "बॉट रीस्टार्ट हो तो वहीं से आगे। किसी अकाउंट का सेशन खत्म हो तो बस उसी को दोबारा लॉगिन करें, बाकी चलते रहेंगे।\n"
    "💡 क्वालिटी के लिए वीडियो <b>File</b> की तरह भेजें।"
)


@app.on_message(filters.private & filters.command(["start", "menu"]))
async def cmd_start(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    STATE.pop(m.from_user.id, None)
    text, kb = menu_view(m.from_user.id)
    await m.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


@app.on_message(filters.private & filters.command("help"))
async def cmd_help(_, m: Message):
    await m.reply_text(HELP, reply_markup=Kb([[home_btn()]]), disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^noop$"))
async def cb_noop(_, q: CallbackQuery):
    await q.answer()


@app.on_callback_query(filters.regex(r"^menu$"))
async def cb_menu(_, q: CallbackQuery):
    STATE.pop(q.from_user.id, None)
    text, kb = menu_view(q.from_user.id)
    await q.answer()
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^help$"))
async def cb_help(_, q: CallbackQuery):
    await q.answer()
    await safe_edit(q.message, HELP, Kb([[home_btn()]]))


@app.on_message(filters.private & filters.command("cancel"))
async def cmd_cancel(_, m: Message):
    uid = m.from_user.id
    STATE.pop(uid, None)
    fut = CODE_WAITERS.pop(uid, None)
    if fut and not fut.done():
        fut.set_result("")
    drop_draft(uid)
    await m.reply_text("❌ रद्द कर दिया।", reply_markup=Kb([[home_btn()]]))


# ═════════════════════════ अकाउंट जोड़ना ═════════════════════════

SESSION_HELP = (
    ui.title("🍪", "ADD WITH SESSION ID") + "\n"
    "1️⃣ Firefox में instagram.com पर अकाउंट में लॉगिन करें\n"
    "2️⃣ मेन्यू ⋮ → Extensions → <b>Cookie-Editor</b> खोलें\n"
    "3️⃣ <code>sessionid</code> पर टैप करके उसकी <b>Value</b> पूरी कॉपी करें\n"
    "4️⃣ वो वैल्यू यहाँ भेज दें (मैसेज तुरंत डिलीट हो जाएगा)\n\n"
    "⚠️ उसके बाद ब्राउज़र में Instagram से <b>Log out</b> मत करना।\n"
    "एक से ज़्यादा अकाउंट हों तो हर अकाउंट के लिए यही दोहराएँ।\n\n"
    "(रद्द करने के लिए /cancel)"
)
PASSWORD_HELP = (
    ui.title("🔑", "ADD WITH PASSWORD") + "\n"
    "अपना Instagram <b>यूज़रनेम</b> या <b>ईमेल</b> या <b>मोबाइल नंबर</b> भेजें:\n\n"
    "(रद्द करने के लिए /cancel)"
)


@app.on_message(filters.private & filters.command("add"))
async def cmd_add(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    STATE[m.from_user.id] = {"step": "username"}
    await m.reply_text(PASSWORD_HELP)


@app.on_message(filters.private & filters.command("session"))
async def cmd_session(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    STATE[m.from_user.id] = {"step": "session"}
    await m.reply_text(SESSION_HELP, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^add:(pw|sess)$"))
async def cb_add(_, q: CallbackQuery):
    uid = q.from_user.id
    db.touch_user(uid, q.from_user.first_name or "")
    await q.answer()
    if q.matches[0].group(1) == "pw":
        STATE[uid] = {"step": "username"}
        await send(uid, PASSWORD_HELP)
    else:
        STATE[uid] = {"step": "session"}
        await send(uid, SESSION_HELP)


def added_view(res: dict):
    text = (
        f"✅ <b>@{esc(res['username'])}</b> जुड़ गया!\n{LINE}\n"
        f"🔗 <a href=\"{ui.profile_url(res['username'])}\">instagram.com/{esc(res['username'])}</a>\n\n"
        "अब 🚀 नया अपलोड दबाएँ, या और अकाउंट जोड़ें।"
    )
    kb = Kb([
        [Btn("🚀 नया अपलोड", callback_data="up:new")],
        [Btn("➕ और अकाउंट", callback_data="add:sess"), home_btn()],
    ])
    return text, kb


async def _do_login(uid: int, status: Message, fn, *args):
    try:
        res = await LOOP.run_in_executor(executor, fn, *args)
    except ig.IGError as e:
        await safe_edit(status, str(e), Kb([[home_btn()]]))
    except Exception as e:  # noqa: BLE001
        log.exception("login crash")
        await safe_edit(status, f"❌ लॉगिन नहीं हुआ: {esc(e)}", Kb([[home_btn()]]))
    else:
        text, kb = added_view(res)
        await safe_edit(status, text, kb)
    finally:
        STATE.pop(uid, None)


# ═════════════════════════ टेक्स्ट मैसेज ═════════════════════════

@app.on_message(filters.private & filters.text & ~filters.regex(r"^/"))
async def on_text(_, m: Message):
    uid = m.from_user.id
    text = m.text.strip()

    fut = CODE_WAITERS.get(uid)
    if fut and not fut.done():
        fut.set_result(text)
        await m.reply_text("⏳ कोड चेक हो रहा है...")
        return

    st = STATE.get(uid)
    if st:
        step = st["step"]
        if step == "username":
            st["username"] = text.lstrip("@")
            st["step"] = "password"
            await m.reply_text("🔑 अब <b>पासवर्ड</b> भेजें (मैसेज तुरंत डिलीट कर दिया जाएगा):")
            return
        if step == "password":
            st["step"] = "busy"
            username, password = st["username"], m.text
            await _try_delete(m)
            status = await send(uid, f"⏳ @{esc(username)} में लॉगिन हो रहा है...")
            await _do_login(uid, status, ig.login, uid, username, password, make_ask_code(uid))
            return
        if step == "session":
            st["step"] = "busy"
            await _try_delete(m)
            status = await send(uid, "⏳ Session ID से लॉगिन हो रहा है...")
            await _do_login(uid, status, ig.login_session, uid, m.text)
            return
        if step == "bio":
            if len(m.text) > 150:
                await m.reply_text(f"⚠️ बायो 150 अक्षर तक ही हो सकता है (अभी {len(m.text)})। छोटा करके भेजें:")
                return
            STATE.pop(uid, None)
            await run_bio(uid, st["ids"], m.text)
            return
        if step == "busy":
            await m.reply_text("⏳ काम चल रहा है, थोड़ा रुकें...")
            return

    d = DRAFTS.get(uid)
    if d and d["step"] == "caption":
        d["caption"] = m.text
        d["step"] = "videos"
        await show_draft(uid, resend=True)
        return
    if d and d["step"] == "videos":
        await m.reply_text("🎬 अब वीडियो भेजें, या नीचे 🚀 अपलोड शुरू करें दबाएँ।")
        return

    text_, kb = menu_view(uid)
    await m.reply_text(text_, reply_markup=kb, disable_web_page_preview=True)


async def _try_delete(m: Message):
    try:
        await m.delete()
    except Exception:  # noqa: BLE001
        pass


# ═════════════════════════ नया अपलोड (draft) ═════════════════════════

def new_draft(uid: int) -> dict:
    drop_draft(uid)
    d = {
        "id": secrets.token_hex(4),
        "step": "select",
        "selected": set(db.get_selected(uid)),
        "caption": None,
        "videos": [],
        "page": 0,
        "panel": None,
        "redraw": None,
    }
    DRAFTS[uid] = d
    return d


def drop_draft(uid: int):
    d = DRAFTS.pop(uid, None)
    if not d:
        return
    for v in d["videos"]:
        if not v["task"].done():
            v["task"].cancel()
    shutil.rmtree(MEDIA_DIR / f"d{d['id']}", ignore_errors=True)


def videos_line(d: dict) -> str:
    n = len(d["videos"])
    ready = sum(1 for v in d["videos"] if v["task"].done() and not v["task"].cancelled()
                and v["task"].exception() is None)
    bad = sum(1 for v in d["videos"] if v["task"].done() and (v["task"].cancelled()
              or v["task"].exception() is not None))
    s = f"🎬 वीडियो: <b>{n}</b>"
    if n:
        s += f"   ✅ तैयार {ready}"
        if n - ready - bad:
            s += f"   ⏳ {n - ready - bad}"
        if bad:
            s += f"   ❌ {bad}"
    return s


def draft_view(uid: int):
    d = DRAFTS[uid]
    accs = db.list_accounts(uid)
    sel = d["selected"] & {a["id"] for a in accs}
    d["selected"] = sel

    if d["step"] == "select":
        text = (
            ui.title("🚀", "NEW UPLOAD") + "\n"
            "<b>Step 1/3 · अकाउंट चुनें</b>\n"
            f"✅ चुने गए: <b>{len(sel)}</b> / {len(accs)}\n"
            + (videos_line(d) + "\n" if d["videos"] else "")
            + "\nजिन अकाउंट पर अपलोड करना है उन्हें टिक करें। ये चुनाव अगली बार के लिए भी याद रहेगा।"
        )
        rows = []
        page = d["page"]
        chunk = accs[page * PAGE:(page + 1) * PAGE]
        for i in range(0, len(chunk), 2):
            row = []
            for a in chunk[i:i + 2]:
                mark = "✅" if a["id"] in sel else "⬜"
                warn = " 🔴" if a["status"] == "needs_login" else ""
                row.append(Btn(f"{mark} @{a['ig_username']}{warn}", callback_data=f"sel:t:{a['id']}"))
            rows.append(row)
        nav = pager("sel:p", page, len(accs))
        if nav:
            rows.append(nav)
        rows.append([Btn("☑️ सभी चुनें", callback_data="sel:all"),
                     Btn("✖️ कोई नहीं", callback_data="sel:none")])
        rows.append([Btn(f"➡️ आगे — कैप्शन ({len(sel)})", callback_data="sel:next")])
        rows.append([Btn("❌ रद्द करें", callback_data="dr:cancel")])
        if not accs:
            text = (ui.title("🚀", "NEW UPLOAD") + "\n📭 अभी कोई अकाउंट नहीं जुड़ा है। पहले अकाउंट जोड़ें 👇")
            rows = [[Btn("🍪 Session ID से जोड़ें", callback_data="add:sess")],
                    [Btn("🔑 पासवर्ड से जोड़ें", callback_data="add:pw")], [home_btn()]]
        return text, Kb(rows)

    if d["step"] == "caption":
        last = db.get_last_caption(uid)
        text = (
            ui.title("🚀", "NEW UPLOAD") + "\n"
            "<b>Step 2/3 · कैप्शन</b>\n"
            f"👤 अकाउंट: <b>{len(sel)}</b>\n"
            + (videos_line(d) + "\n" if d["videos"] else "")
            + "\n✍️ अब अपना <b>कैप्शन टाइप करके भेजें</b> 👇\n"
            "इस बार की सारी वीडियो पर यही कैप्शन लगेगा।"
        )
        rows = []
        if last:
            preview = last if len(last) <= 120 else last[:117] + "..."
            text += f"\n\n♻️ <b>पिछला कैप्शन:</b>\n<blockquote>{esc(preview)}</blockquote>"
            rows.append([Btn("♻️ पिछला कैप्शन लगाएँ", callback_data="cap:last")])
        rows.append([Btn("⏭ बिना कैप्शन", callback_data="cap:none")])
        rows.append([Btn("⬅️ वापस", callback_data="cap:back"), Btn("❌ रद्द", callback_data="dr:cancel")])
        return text, Kb(rows)

    # videos
    n = len(d["videos"])
    cap = d["caption"] or ""
    cap_prev = cap if len(cap) <= 200 else cap[:197] + "..."
    total = n * len(sel)
    text = (
        ui.title("🚀", "NEW UPLOAD") + "\n"
        "<b>Step 3/3 · वीडियो भेजें</b>\n"
        f"👤 अकाउंट: <b>{len(sel)}</b>\n"
        f"{videos_line(d)}\n"
        f"📝 कैप्शन:\n<blockquote>{esc(cap_prev) if cap else '<i>(बिना कैप्शन)</i>'}</blockquote>\n"
        "📤 एक साथ जितनी चाहें वीडियो भेजें, फिर नीचे 🚀 दबाएँ।"
    )
    if n:
        text += f"\n\n🧮 कुल अपलोड: <b>{n} × {len(sel)} = {total}</b>"
    rows = []
    if n:
        rows.append([Btn(f"🚀 अपलोड शुरू करें ({total})", callback_data="dr:start")])
    rows.append([Btn("✏️ कैप्शन बदलें", callback_data="cap:edit"),
                 Btn("👤 अकाउंट बदलें", callback_data="cap:back")])
    rows.append([Btn("❌ रद्द करें", callback_data="dr:cancel")])
    return text, Kb(rows)


async def show_draft(uid: int, resend: bool = False, msg: Message = None):
    d = DRAFTS.get(uid)
    if not d:
        return
    text, kb = draft_view(uid)
    if msg is not None:
        d["panel"] = await safe_edit(msg, text, kb) or msg
        return
    if resend or d["panel"] is None:
        old = d["panel"]
        d["panel"] = await send(uid, text, kb)
        if old is not None:
            await _try_delete(old)
    else:
        await safe_edit(d["panel"], text, kb)


def schedule_redraw(uid: int, resend: bool):
    """कई वीडियो एक साथ आएँ तो पैनल एक बार ही बने (debounce)।"""
    d = DRAFTS.get(uid)
    if not d:
        return
    if d["redraw"] and not d["redraw"].done():
        d["redraw"].cancel()
        resend = True

    async def later():
        await asyncio.sleep(1.5)
        await show_draft(uid, resend=resend)

    d["redraw"] = asyncio.create_task(later())


@app.on_callback_query(filters.regex(r"^up:new$"))
async def cb_new(_, q: CallbackQuery):
    uid = q.from_user.id
    db.touch_user(uid, q.from_user.first_name or "")
    await q.answer()
    new_draft(uid)
    await show_draft(uid, msg=q.message)


@app.on_message(filters.private & filters.command("upload"))
async def cmd_upload(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    new_draft(m.from_user.id)
    await show_draft(m.from_user.id, resend=True)


@app.on_callback_query(filters.regex(r"^sel:(t|p|all|none|next)(?::(\d+))?$"))
async def cb_select(_, q: CallbackQuery):
    uid = q.from_user.id
    d = DRAFTS.get(uid)
    if not d or d["step"] != "select":
        await q.answer("ये पैनल पुराना है — 🚀 नया अपलोड दबाएँ", show_alert=True)
        return
    action, arg = q.matches[0].group(1), q.matches[0].group(2)
    accs = db.list_accounts(uid)
    if action == "t":
        aid = int(arg)
        d["selected"] ^= {aid}
        await q.answer()
    elif action == "p":
        d["page"] = int(arg)
        await q.answer()
    elif action == "all":
        d["selected"] = {a["id"] for a in accs}
        await q.answer(f"☑️ सभी {len(accs)} अकाउंट चुने गए")
    elif action == "none":
        d["selected"] = set()
        await q.answer("✖️ सब हटा दिए")
    elif action == "next":
        if not d["selected"]:
            await q.answer("⚠️ कम से कम एक अकाउंट चुनें", show_alert=True)
            return
        db.set_selected(uid, list(d["selected"]))
        d["step"] = "caption"
        await q.answer("✅ चुनाव सेव हो गया")
    await show_draft(uid, msg=q.message)


@app.on_callback_query(filters.regex(r"^cap:(last|none|back|edit)$"))
async def cb_caption(_, q: CallbackQuery):
    uid = q.from_user.id
    d = DRAFTS.get(uid)
    if not d:
        await q.answer("ये पैनल पुराना है — 🚀 नया अपलोड दबाएँ", show_alert=True)
        return
    action = q.matches[0].group(1)
    await q.answer()
    if action == "last":
        d["caption"] = db.get_last_caption(uid) or ""
        d["step"] = "videos"
    elif action == "none":
        d["caption"] = ""
        d["step"] = "videos"
    elif action == "back":
        d["step"] = "select"
    elif action == "edit":
        d["step"] = "caption"
    await show_draft(uid, msg=q.message)


@app.on_callback_query(filters.regex(r"^dr:(cancel|start)$"))
async def cb_draft(_, q: CallbackQuery):
    uid = q.from_user.id
    d = DRAFTS.get(uid)
    if not d:
        await q.answer("ये पैनल पुराना है", show_alert=True)
        return
    if q.matches[0].group(1) == "cancel":
        drop_draft(uid)
        await q.answer("❌ रद्द")
        await safe_edit(q.message, "❌ नया अपलोड रद्द कर दिया।", Kb([[home_btn()]]))
        return
    if not d["videos"] or not d["selected"]:
        await q.answer("⚠️ पहले वीडियो भेजें", show_alert=True)
        return
    await q.answer("🚀 शुरू हो रहा है...")
    DRAFTS.pop(uid, None)  # अब नई वीडियो नया draft बनाएँगी
    if d["redraw"] and not d["redraw"].done():
        d["redraw"].cancel()
    await start_batch(uid, d, q.message)


# ═════════════════════════ वीडियो आना ═════════════════════════

def _is_video_doc(_, __, m: Message) -> bool:
    doc = m.document
    return bool(doc and (doc.mime_type or "").startswith("video/"))


video_doc = filters.create(_is_video_doc)


@app.on_message(filters.private & (filters.video | video_doc))
async def on_video(_, m: Message):
    uid = m.from_user.id
    db.touch_user(uid, m.from_user.first_name or "")
    if STATE.get(uid, {}).get("step") in ("username", "password", "session", "busy"):
        await m.reply_text("⚠️ पहले अकाउंट जोड़ना पूरा करें या /cancel करें।")
        return

    d = DRAFTS.get(uid)
    created = d is None
    if created:
        d = new_draft(uid)
        if d["selected"]:
            # पहले से चुने अकाउंट हैं — सीधा कैप्शन पर
            d["step"] = "caption"
    folder = MEDIA_DIR / f"d{d['id']}"
    folder.mkdir(parents=True, exist_ok=True)
    idx = len(d["videos"]) + 1
    task = asyncio.create_task(_download_and_prepare(m, folder, idx))
    d["videos"].append({"task": task})
    task.add_done_callback(lambda _t, u=uid: schedule_redraw(u, resend=False))

    # वीडियो के साथ कैप्शन आया और अभी कैप्शन स्टेप है → वही कैप्शन ले लो
    if d["step"] == "caption" and m.caption:
        d["caption"] = str(m.caption)
        d["step"] = "videos"
    schedule_redraw(uid, resend=True)


async def _download_and_prepare(m: Message, folder: Path, idx: int) -> tuple[str, str]:
    media = m.video or m.document
    name = getattr(media, "file_name", None) or "video.mp4"
    ext = Path(name).suffix or ".mp4"
    async with DL_SEM:
        path = Path(await m.download(file_name=str(folder / f"v{idx:03d}_src{ext}")))
    video, thumb = await LOOP.run_in_executor(executor, ig.prepare_video, path)
    final_v = folder / f"v{idx:03d}.mp4"
    final_t = folder / f"v{idx:03d}.jpg"
    Path(video).replace(final_v)
    Path(thumb).replace(final_t)
    for leftover in folder.glob(f"v{idx:03d}_src*"):
        leftover.unlink(missing_ok=True)
    return str(final_v), str(final_t)


async def start_batch(uid: int, d: dict, panel: Message):
    n = len(d["videos"])
    await safe_edit(panel, f"⏳ वीडियो तैयार हो रही हैं... (0/{n})")
    files, errors = [], 0
    for i, v in enumerate(d["videos"], 1):
        try:
            files.append(await v["task"])
        except Exception as e:  # noqa: BLE001
            errors += 1
            log.warning("video prep failed: %r", e)
        if i % 3 == 0 or i == n:
            await safe_edit(panel, f"⏳ वीडियो तैयार हो रही हैं... ({i}/{n})")
    if not files:
        await safe_edit(panel, "❌ कोई भी वीडियो तैयार नहीं हो पाई। दोबारा भेजें।", Kb([[home_btn()]]))
        shutil.rmtree(MEDIA_DIR / f"d{d['id']}", ignore_errors=True)
        return

    # फ़ाइलों को batch फ़ोल्डर में ले जाना
    accounts = sorted(d["selected"])
    caption = d["caption"] or ""
    batch_id = db.create_batch(uid, caption, files, accounts)
    src = MEDIA_DIR / f"d{d['id']}"
    dst = MEDIA_DIR / f"b{batch_id}"
    src.rename(dst)
    with db._conn() as con:  # noqa: SLF001
        con.execute(
            "UPDATE videos SET path=REPLACE(path, ?, ?), thumb=REPLACE(thumb, ?, ?) WHERE batch_id=?",
            (str(src), str(dst), str(src), str(dst), batch_id),
        )
    if caption:
        db.set_last_caption(uid, caption)

    note = f"\n⚠️ {errors} वीडियो खराब थी, उसे छोड़ दिया।" if errors else ""
    text, kb = batch_view(batch_id)
    msg = await safe_edit(panel, text + note, kb) or await send(uid, text + note, kb)
    db.set_batch_message(batch_id, msg.chat.id, msg.id)
    log.info("batch #%s: %s videos × %s accounts", batch_id, len(files), len(accounts))


# ═════════════════════════ batch स्टेटस ═════════════════════════

def batch_view(batch_id: int):
    b = db.get_batch(batch_id)
    s = db.batch_stats(batch_id)
    left = s["pending"] + s["running"] + s["waiting_login"]
    finished = left == 0
    cap = (b["caption"] or "").strip()
    cap_prev = cap if len(cap) <= 80 else cap[:77] + "..."

    head = "✅" if finished and s["failed"] == 0 else ("⚠️" if finished else "🚀")
    lines = [
        ui.title(head, f"UPLOAD #{batch_id}"),
        f"🎬 वीडियो: <b>{s['videos']}</b>   👤 अकाउंट: <b>{s['accounts']}</b>",
        f"📝 <i>{esc(cap_prev) if cap else '(बिना कैप्शन)'}</i>",
        THIN,
        f"✅ अपलोड हुईं: <b>{s['done']}</b> / {s['total'] - s['cancelled']}",
    ]
    if left:
        lines.append(f"⏳ बाकी: <b>{left}</b>" + (f"   ⚡ अभी चल रहे: {s['running']}" if s["running"] else ""))
    if s["waiting_login"]:
        lines.append(f"🔴 लॉगिन के इंतज़ार में: <b>{s['waiting_login']}</b>")
    if s["failed"]:
        lines.append(f"❌ फेल: <b>{s['failed']}</b>")
    if s["cancelled"]:
        lines.append(f"⏹ रोके गए: {s['cancelled']}")
    lines.append(ui.bar(s["done"], max(1, s["total"] - s["cancelled"])))
    if s["pending"] + s["running"]:
        per_acc = max(1, min(MAX_PARALLEL_UPLOADS, s["accounts"]))
        eta = (s["pending"] + s["running"]) * (UPLOAD_GAP_SECONDS + 30) / per_acc
        lines.append(f"⏱ अनुमानित समय: {ui.duration(int(eta))}")
    elif left:
        lines.append("⏸ बाकी अपलोड अकाउंट के दोबारा लॉगिन का इंतज़ार कर रहे हैं")
    else:
        lines.append("")
        lines.append("✅ <b>Done!</b> आपकी वीडियो अपलोड हो गई है 🎉" if s["failed"] == 0
                     else "⚠️ कुछ अपलोड फेल हुए — 🔁 दबाकर दोबारा भेज सकते हैं")

    rows = [[Btn("🔄 रिफ्रेश", callback_data=f"bt:r:{batch_id}"),
             Btn("📋 अकाउंट वाइज़", callback_data=f"bt:d:{batch_id}")]]
    if left:
        rows.append([Btn("⏹ बाकी अपलोड रोकें", callback_data=f"bt:x:{batch_id}")])
    if s["failed"]:
        rows.append([Btn(f"🔁 फेल वाले दोबारा ({s['failed']})", callback_data=f"bt:y:{batch_id}")])
    rows.append([Btn("📊 डैशबोर्ड", callback_data="dash:0"), home_btn()])
    return "\n".join(lines), Kb(rows)


def batch_detail_view(batch_id: int):
    rows_ = db.batch_account_summary(batch_id)
    lines = [ui.title("📋", f"UPLOAD #{batch_id}"), "<b>अकाउंट वाइज़ स्टेटस</b>", ""]
    for r in rows_:
        icon = "✅" if not r["left_"] and not r["failed"] else ("❌" if r["failed"] and not r["left_"] else "⏳")
        lines.append(
            f"{icon} <a href=\"{ui.profile_url(r['username'])}\">@{esc(r['username'])}</a> — "
            f"✅ {r['done'] or 0}  ⏳ {r['left_'] or 0}  ❌ {r['failed'] or 0}"
        )
        if r["failed"] and r["error"]:
            err = r["error"] if len(r["error"]) <= 120 else r["error"][:117] + "..."
            lines.append(f"     └ <i>{esc(_strip_tags(err))}</i>")
    kb = Kb([[Btn("⬅️ वापस", callback_data=f"bt:r:{batch_id}"), home_btn()]])
    return "\n".join(lines), kb


def _strip_tags(s: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", s or "")


@app.on_callback_query(filters.regex(r"^bt:(r|d|x|y):(\d+)$"))
async def cb_batch(_, q: CallbackQuery):
    uid = q.from_user.id
    action, bid = q.matches[0].group(1), int(q.matches[0].group(2))
    b = db.get_batch(bid)
    if not b or b["tg_id"] != uid:
        await q.answer("ये अपलोड नहीं मिला", show_alert=True)
        return
    if action == "d":
        await q.answer()
        text, kb = batch_detail_view(bid)
        await safe_edit(q.message, text, kb)
        return
    if action == "x":
        n = db.cancel_batch(bid, uid)
        await q.answer(f"⏹ {n} बाकी अपलोड रोक दिए", show_alert=True)
        DIRTY_BATCHES.add(bid)
    elif action == "y":
        n = db.retry_failed(bid, uid)
        await q.answer(f"🔁 {n} अपलोड दोबारा queue में", show_alert=True)
    else:
        await q.answer("🔄 अपडेट")
    text, kb = batch_view(bid)
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^queue$"))
async def cb_queue(_, q: CallbackQuery):
    uid = q.from_user.id
    await q.answer()
    batches = db.active_batches(uid)
    recent = [b for b in db.recent_batches(uid, 5) if b["finished"]]
    lines = [ui.title("📦", "UPLOAD STATUS")]
    rows = []
    if not batches and not recent:
        lines.append("अभी कोई अपलोड नहीं है। 🚀 नया अपलोड से शुरू करें।")
    if batches:
        lines.append("<b>⏳ चल रहे</b>")
        for b in batches:
            s = db.batch_stats(b["id"])
            lines.append(f"#{b['id']}  {ui.bar(s['done'], max(1, s['total'] - s['cancelled']), 8)}  "
                         f"({s['done']}/{s['total'] - s['cancelled']})")
            rows.append([Btn(f"🚀 #{b['id']} खोलें", callback_data=f"bt:r:{b['id']}")])
    if recent:
        lines.append("\n<b>✅ हाल के पूरे</b>")
        for b in recent:
            s = db.batch_stats(b["id"])
            lines.append(f"#{b['id']}  ✅ {s['done']}  ❌ {s['failed']}  · {ui.ago(b['created'])}")
            rows.append([Btn(f"📋 #{b['id']} देखें", callback_data=f"bt:r:{b['id']}")])
    rows.append([Btn("🔄 रिफ्रेश", callback_data="queue"), home_btn()])
    await safe_edit(q.message, "\n".join(lines), Kb(rows))


# ═════════════════════════ queue worker ═════════════════════════

async def worker_loop():
    while True:
        try:
            await _schedule_jobs()
        except Exception:  # noqa: BLE001
            log.exception("worker loop error")
        await asyncio.sleep(3)


async def _schedule_jobs():
    if len(RUNNING_ACCOUNTS) >= MAX_PARALLEL_UPLOADS:
        return
    t = time.time()
    for job in db.due_jobs(300):
        if len(RUNNING_ACCOUNTS) >= MAX_PARALLEL_UPLOADS:
            break
        acc = job["account_id"]
        if acc in RUNNING_ACCOUNTS:
            continue
        if t - LAST_UPLOAD.get(acc, 0) < UPLOAD_GAP_SECONDS:
            continue
        RUNNING_ACCOUNTS.add(acc)
        db.update_job(job["id"], status="running")
        DIRTY_BATCHES.add(job["batch_id"])
        asyncio.create_task(_run_job(job))


async def _run_job(job: dict):
    acc_id, tg_id = job["account_id"], job["tg_id"]
    try:
        code = await LOOP.run_in_executor(
            executor, ig.upload_job, acc_id, job["path"], job["thumb"], job["caption"] or "",
            make_ask_code(tg_id),
        )
        db.update_job(job["id"], status="done", media_code=code, error=None)
        log.info("job %s ✅ acc=%s reel=%s", job["id"], acc_id, code)
    except ig.NeedsLogin as e:
        db.update_job(job["id"], status="waiting_login", error=str(e))
        db.pause_account_jobs(acc_id)
        db.set_account_status(acc_id, "needs_login")
        await _alert_login(acc_id, tg_id, str(e))
    except ig.TryLater as e:
        attempts = job["attempts"] + 1
        if attempts >= MAX_ATTEMPTS * 2:
            db.update_job(job["id"], status="failed", attempts=attempts, error=str(e))
        else:
            db.update_job(job["id"], status="pending", attempts=attempts,
                          next_try=int(time.time()) + e.wait, error=str(e))
    except ig.BadFile as e:
        db.update_job(job["id"], status="failed", error=str(e))
    except Exception as e:  # noqa: BLE001
        attempts = job["attempts"] + 1
        msg = str(e) if isinstance(e, ig.IGError) else f"❌ {ui.esc(e)}"
        if not isinstance(e, ig.IGError):
            log.exception("job %s crash", job["id"])
        if attempts >= MAX_ATTEMPTS:
            db.update_job(job["id"], status="failed", attempts=attempts, error=msg)
        else:
            wait = RETRY_BACKOFF[min(attempts - 1, len(RETRY_BACKOFF) - 1)]
            db.update_job(job["id"], status="pending", attempts=attempts,
                          next_try=int(time.time()) + wait, error=msg)
            log.info("job %s retry %s in %ss: %s", job["id"], attempts, wait, msg[:120])
    finally:
        LAST_UPLOAD[acc_id] = time.time()
        RUNNING_ACCOUNTS.discard(acc_id)
        DIRTY_BATCHES.add(job["batch_id"])


async def _alert_login(acc_id: int, tg_id: int, reason: str):
    if not db.mark_alerted(acc_id):
        return
    acc = db.account_brief(acc_id, tg_id)
    name = acc["ig_username"] if acc else "?"
    text = (
        ui.title("🔴", "LOGIN NEEDED") + "\n"
        f"<b>@{esc(name)}</b> का सेशन खत्म हो गया / Instagram ने वेरिफिकेशन माँगा।\n\n"
        f"<i>{esc(_strip_tags(reason))[:300]}</i>\n\n"
        "⏸ इस अकाउंट के अपलोड रुके हैं (बाकी अकाउंट चलते रहेंगे)।\n"
        "दोबारा लॉगिन करते ही ये अपने आप फिर से शुरू हो जाएँगे 👇"
    )
    kb = Kb([[Btn("🍪 Session ID से लॉगिन", callback_data="add:sess")],
             [Btn("🔑 पासवर्ड से लॉगिन", callback_data="add:pw")]])
    try:
        await send(tg_id, text, kb)
    except Exception:  # noqa: BLE001
        log.exception("alert failed")


async def status_loop():
    """batch स्टेटस मैसेज को लाइव अपडेट करता है और पूरा होने पर Done भेजता है।"""
    while True:
        await asyncio.sleep(5)
        try:
            dirty = list(DIRTY_BATCHES)
            DIRTY_BATCHES.clear()
            for bid in dirty:
                await _refresh_batch_message(bid)
        except Exception:  # noqa: BLE001
            log.exception("status loop error")


async def _refresh_batch_message(bid: int):
    b = db.get_batch(bid)
    if not b:
        return
    s = db.batch_stats(bid)
    left = s["pending"] + s["running"] + s["waiting_login"]
    text, kb = batch_view(bid)
    if b["status_chat"] and b["status_msg"]:
        try:
            await app.edit_message_text(b["status_chat"], b["status_msg"], text,
                                        reply_markup=kb, disable_web_page_preview=True)
        except MessageNotModified:
            pass
        except FloodWait as e:
            await asyncio.sleep(e.value)
            DIRTY_BATCHES.add(bid)
        except Exception as e:  # noqa: BLE001
            log.debug("status edit failed: %r", e)
    if left == 0 and db.mark_batch_finished(bid):
        ok = s["done"]
        if s["failed"] == 0:
            head = "✅ <b>Done!</b> आपकी वीडियो अपलोड हो गई है 🎉"
        else:
            head = f"⚠️ <b>अपलोड पूरा</b> — {s['failed']} फेल हुए"
        msg = (
            f"{head}\n{LINE}\n"
            f"🚀 अपलोड #{bid}\n"
            f"🎬 {s['videos']} वीडियो × 👤 {s['accounts']} अकाउंट\n"
            f"✅ {ok} सफल" + (f"   ❌ {s['failed']} फेल" if s["failed"] else "")
        )
        kb2 = Kb([[Btn("📋 डिटेल", callback_data=f"bt:d:{bid}"), Btn("📊 डैशबोर्ड", callback_data="dash:0")]])
        try:
            await send(b["tg_id"], msg, kb2)
        except Exception:  # noqa: BLE001
            log.exception("done msg failed")


async def cleanup_loop():
    while True:
        await asyncio.sleep(600)
        try:
            for v in db.videos_to_clean() + db.old_failed_videos(int(time.time()) - 3 * 86400):
                for p in (v["path"], v["thumb"]):
                    if p:
                        Path(p).unlink(missing_ok=True)
                db.mark_video_cleaned(v["id"])
            # खाली batch फ़ोल्डर हटाना
            for folder in MEDIA_DIR.glob("b*"):
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            # 6 घंटे से पुराने अधूरे draft फ़ोल्डर
            for folder in MEDIA_DIR.glob("d*"):
                if folder.is_dir() and time.time() - folder.stat().st_mtime > 6 * 3600:
                    if not any(d["id"] == folder.name[1:] for d in DRAFTS.values()):
                        shutil.rmtree(folder, ignore_errors=True)
        except Exception:  # noqa: BLE001
            log.exception("cleanup error")


# ═════════════════════════ डैशबोर्ड / views ═════════════════════════

def dashboard_view(uid: int, page: int = 0):
    accs = sorted(db.list_accounts(uid), key=lambda a: a["views"], reverse=True)
    t = db.totals(uid)
    lines = [
        ui.title("📊", "DASHBOARD"),
        f"👁 कुल Views: <b>{num(t['views'])}</b>",
        f"🎬 कुल Reels: <b>{t['reels']}</b>   👤 अकाउंट: <b>{len(accs)}</b>",
        f"📤 पिछले 24 घंटे में अपलोड: <b>{t['uploads_24h']}</b>",
        f"🕒 Views अपडेट: {ui.ago(t['newest'])}",
        THIN,
    ]
    if not accs:
        lines.append("📭 अभी कोई अकाउंट नहीं जुड़ा।")
    else:
        lines.append("🏆 <b>अकाउंट रैंकिंग</b> (Views के हिसाब से)")
        chunk = accs[page * PAGE:(page + 1) * PAGE]
        for i, a in enumerate(chunk, page * PAGE):
            medal = ui.MEDALS[i] if i < 3 else f"{i + 1}."
            st = " 🔴" if a["status"] == "needs_login" else ""
            lines.append(
                f"{medal} <a href=\"{ui.profile_url(a['ig_username'])}\">@{esc(a['ig_username'])}</a>{st}"
                f" — 👁 <b>{num(a['views'])}</b> · 🎬 {a['reels']}"
            )
        top = db.top_reels(uid, 3)
        if top and top[0]["views"]:
            lines.append(f"\n🔥 <b>टॉप Reels</b>")
            for i, r in enumerate(top):
                if not r["views"]:
                    break
                lines.append(
                    f"{ui.MEDALS[i]} <a href=\"{ui.reel_url(r['code'])}\">👁 {num(r['views'])}</a>"
                    f" · @{esc(r['ig_username'])} · {ui.date(r['taken_at'])}"
                )
    lines.append("\n<i>किसी अकाउंट पर टैप करें — उसकी हर Reel के views दिखेंगे</i>")

    rows = []
    chunk = accs[page * PAGE:(page + 1) * PAGE]
    for i in range(0, len(chunk), 2):
        rows.append([
            Btn(f"@{a['ig_username']} · {num(a['views'])}", callback_data=f"acc:{a['id']}:0")
            for a in chunk[i:i + 2]
        ])
    nav = pager("dash", page, len(accs))
    if nav:
        rows.append(nav)
    rows.append([Btn("🔄 सभी के Views रिफ्रेश", callback_data=f"dref:{page}")])
    rows.append([home_btn()])
    return "\n".join(lines), Kb(rows)


@app.on_message(filters.private & filters.command(["dashboard", "views"]))
async def cmd_dashboard(_, m: Message):
    text, kb = dashboard_view(m.from_user.id)
    await m.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^dash:(\d+)$"))
async def cb_dash(_, q: CallbackQuery):
    await q.answer()
    text, kb = dashboard_view(q.from_user.id, int(q.matches[0].group(1)))
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^dref:(\d+)$"))
async def cb_dash_refresh(_, q: CallbackQuery):
    uid = q.from_user.id
    page = int(q.matches[0].group(1))
    if uid in REFRESHING:
        await q.answer("⏳ रिफ्रेश पहले से चल रहा है", show_alert=True)
        return
    accs = db.list_accounts(uid)
    if not accs:
        await q.answer("कोई अकाउंट नहीं", show_alert=True)
        return
    await q.answer("🔄 Views अपडेट हो रहे हैं...")
    REFRESHING.add(uid)
    try:
        failed = []
        for i, a in enumerate(accs, 1):
            await safe_edit(
                q.message,
                ui.title("🔄", "REFRESHING") + f"\n👁 Views ला रहे हैं... <b>{i}/{len(accs)}</b>\n"
                f"@{esc(a['ig_username'])}\n{ui.bar(i - 1, len(accs))}",
            )
            if a["status"] == "needs_login":
                failed.append(a["ig_username"])
                continue
            if a["views_refreshed"] and time.time() - a["views_refreshed"] < 60:
                continue
            try:
                await LOOP.run_in_executor(executor, ig.fetch_views, a["id"], uid)
            except ig.NeedsLogin as e:
                failed.append(a["ig_username"])
                db.set_account_status(a["id"], "needs_login")
                db.pause_account_jobs(a["id"])
                await _alert_login(a["id"], uid, str(e))
            except Exception as e:  # noqa: BLE001
                failed.append(a["ig_username"])
                log.warning("refresh @%s failed: %r", a["ig_username"], e)
            if i < len(accs):
                await asyncio.sleep(2)
        text, kb = dashboard_view(uid, page)
        if failed:
            text += "\n\n⚠️ इनके views नहीं आए: " + ", ".join(f"@{esc(x)}" for x in failed[:10])
        await safe_edit(q.message, text, kb)
    finally:
        REFRESHING.discard(uid)


REELS_PER_PAGE = 10


def account_view(uid: int, acc_id: int, page: int = 0):
    a = db.account_brief(acc_id, uid)
    if not a:
        return "❌ अकाउंट नहीं मिला (शायद हटा दिया गया)।", Kb([[Btn("👤 अकाउंट्स", callback_data="accs:0"), home_btn()]])
    total = db.count_reels(acc_id)
    reels = db.list_reels(acc_id, page * REELS_PER_PAGE, REELS_PER_PAGE)
    ok = a["status"] != "needs_login"
    lines = [
        f"👤 <b>@{esc(a['ig_username'])}</b>\n{LINE}",
        f"🔗 <a href=\"{ui.profile_url(a['ig_username'])}\">instagram.com/{esc(a['ig_username'])}</a>",
        f"{'🟢 स्टेटस: चालू' if ok else '🔴 स्टेटस: दोबारा लॉगिन चाहिए'}",
        f"👁 कुल Views: <b>{num(a['views'])}</b>   🎬 Reels: <b>{total}</b>",
        f"🕒 Views अपडेट: {ui.ago(a['views_refreshed'])}",
        THIN,
    ]
    if not reels:
        lines.append("अभी कोई Reel नहीं दिख रही। 🔄 Views रिफ्रेश दबाएँ।")
    else:
        lines.append(f"🎬 <b>Reels</b> (नई पहले)")
        for i, r in enumerate(reels, page * REELS_PER_PAGE + 1):
            bot_mark = " 🤖" if r["from_bot"] else ""
            lines.append(
                f"<b>{i}.</b> <a href=\"{ui.reel_url(r['code'])}\">👁 {num(r['views'])} views</a>"
                f" · {ui.date(r['taken_at'])}{bot_mark}"
            )
        lines.append("\n<i>🤖 = इस बॉट से अपलोड हुई · लिंक दबाकर Instagram पर खोलें</i>")
    rows = [[Btn("🔗 Instagram पर खोलें", url=ui.profile_url(a["ig_username"]))]]
    rows.append([Btn("🔄 Views रिफ्रेश", callback_data=f"accr:{acc_id}:{page}"),
                 Btn("✏️ बायो बदलें", callback_data=f"bio:{acc_id}")])
    nav = pager(f"acc:{acc_id}", page, total, REELS_PER_PAGE)
    if nav:
        rows.append(nav)
    if not ok:
        rows.append([Btn("🍪 दोबारा लॉगिन (Session)", callback_data="add:sess"),
                     Btn("🔑 पासवर्ड से", callback_data="add:pw")])
    rows.append([Btn("🗑 अकाउंट हटाएँ", callback_data=f"del:{acc_id}")])
    rows.append([Btn("📊 डैशबोर्ड", callback_data="dash:0"), Btn("👤 अकाउंट्स", callback_data="accs:0")])
    return "\n".join(lines), Kb(rows)


@app.on_callback_query(filters.regex(r"^acc:(\d+):(\d+)$"))
async def cb_account(_, q: CallbackQuery):
    await q.answer()
    text, kb = account_view(q.from_user.id, int(q.matches[0].group(1)), int(q.matches[0].group(2)))
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^accr:(\d+):(\d+)$"))
async def cb_account_refresh(_, q: CallbackQuery):
    uid = q.from_user.id
    acc_id, page = int(q.matches[0].group(1)), int(q.matches[0].group(2))
    a = db.account_brief(acc_id, uid)
    if not a:
        await q.answer("अकाउंट नहीं मिला", show_alert=True)
        return
    if a["views_refreshed"] and time.time() - a["views_refreshed"] < 30:
        await q.answer("✅ अभी-अभी अपडेट हुआ है", show_alert=False)
        text, kb = account_view(uid, acc_id, page)
        await safe_edit(q.message, text, kb)
        return
    await q.answer("🔄 Views ला रहे हैं...")
    await safe_edit(q.message, f"🔄 <b>@{esc(a['ig_username'])}</b> के Views ला रहे हैं...")
    note = ""
    try:
        n = await LOOP.run_in_executor(executor, ig.fetch_views, acc_id, uid)
        note = f"\n\n✅ {n} Reels अपडेट हुईं"
    except ig.NeedsLogin as e:
        db.set_account_status(acc_id, "needs_login")
        db.pause_account_jobs(acc_id)
        note = f"\n\n🔴 {e}"
    except ig.IGError as e:
        note = f"\n\n⚠️ {e}"
    except Exception as e:  # noqa: BLE001
        log.exception("refresh crash")
        note = f"\n\n⚠️ {esc(e)}"
    text, kb = account_view(uid, acc_id, page)
    await safe_edit(q.message, text + note, kb)


# ═════════════════════════ अकाउंट्स मैनेज ═════════════════════════

def accounts_view(uid: int, page: int = 0):
    accs = db.list_accounts(uid)
    lines = [ui.title("👤", "ACCOUNTS"), f"कुल अकाउंट: <b>{len(accs)}</b>", ""]
    chunk = accs[page * PAGE:(page + 1) * PAGE]
    for i, a in enumerate(chunk, page * PAGE + 1):
        icon = ui.STATUS_ICON.get(a["status"] or "ok", "🟢")
        lines.append(
            f"{icon} <b>{i}.</b> <a href=\"{ui.profile_url(a['ig_username'])}\">@{esc(a['ig_username'])}</a>"
            f"  · 👁 {num(a['views'])}"
        )
    if not accs:
        lines.append("📭 अभी कोई अकाउंट नहीं जुड़ा। नीचे से जोड़ें 👇")
    else:
        lines.append("\n<i>🟢 चालू · 🔴 दोबारा लॉगिन चाहिए · नाम दबाकर Instagram खोलें</i>")
    rows = []
    for i in range(0, len(chunk), 2):
        rows.append([Btn(f"⚙️ @{a['ig_username']}", callback_data=f"acc:{a['id']}:0") for a in chunk[i:i + 2]])
    nav = pager("accs", page, len(accs))
    if nav:
        rows.append(nav)
    rows.append([Btn("🍪 Session ID से जोड़ें", callback_data="add:sess"),
                 Btn("🔑 पासवर्ड से जोड़ें", callback_data="add:pw")])
    if accs:
        rows.append([Btn("✏️ सभी का बायो बदलें", callback_data="bio:all")])
    rows.append([home_btn()])
    return "\n".join(lines), Kb(rows)


@app.on_message(filters.private & filters.command("accounts"))
async def cmd_accounts(_, m: Message):
    text, kb = accounts_view(m.from_user.id)
    await m.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^accs:(\d+)$"))
async def cb_accounts(_, q: CallbackQuery):
    await q.answer()
    text, kb = accounts_view(q.from_user.id, int(q.matches[0].group(1)))
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^del:(\d+)$"))
async def cb_delete_ask(_, q: CallbackQuery):
    acc_id = int(q.matches[0].group(1))
    a = db.account_brief(acc_id, q.from_user.id)
    await q.answer()
    if not a:
        text, kb = accounts_view(q.from_user.id)
        await safe_edit(q.message, text, kb)
        return
    await safe_edit(
        q.message,
        f"🗑 <b>@{esc(a['ig_username'])}</b> को हटाना है?\n\n"
        "इसके बाकी अपलोड रुक जाएँगे और इसके views का डेटा हट जाएगा। "
        "Instagram अकाउंट पर कोई असर नहीं होगा।",
        Kb([[Btn("✅ हाँ, हटाएँ", callback_data=f"delc:{acc_id}"),
             Btn("❌ नहीं", callback_data=f"acc:{acc_id}:0")]]),
    )


@app.on_callback_query(filters.regex(r"^delc:(\d+)$"))
async def cb_delete(_, q: CallbackQuery):
    acc_id = int(q.matches[0].group(1))
    ok = db.delete_account(acc_id, q.from_user.id)
    ig.forget_client(acc_id)
    await q.answer("🗑 हटा दिया" if ok else "पहले ही हटाया जा चुका है")
    text, kb = accounts_view(q.from_user.id)
    await safe_edit(q.message, text, kb)


# ═════════════════════════ बायो ═════════════════════════

@app.on_callback_query(filters.regex(r"^bio:(\d+|all)$"))
async def cb_bio(_, q: CallbackQuery):
    uid = q.from_user.id
    arg = q.matches[0].group(1)
    accs = db.list_accounts(uid)
    if arg == "all":
        ids = [a["id"] for a in accs]
        who = f"सभी <b>{len(ids)}</b> अकाउंट"
    else:
        a = db.account_brief(int(arg), uid)
        if not a:
            await q.answer("अकाउंट नहीं मिला", show_alert=True)
            return
        ids = [a["id"]]
        who = f"<b>@{esc(a['ig_username'])}</b>"
    if not ids:
        await q.answer("कोई अकाउंट नहीं", show_alert=True)
        return
    await q.answer()
    STATE[uid] = {"step": "bio", "ids": ids}
    await send(
        uid,
        ui.title("✏️", "SET BIO") + f"\n{who} का नया बायो भेजें 👇\n\n"
        "• 150 अक्षर तक\n• नई लाइन, emoji, @mention, #hashtag सब चलेंगे\n\n(रद्द करने के लिए /cancel)",
    )


async def run_bio(uid: int, ids: list[int], text: str):
    status = await send(uid, f"⏳ बायो सेट हो रहा है... (0/{len(ids)})")
    ok, bad = [], []
    for i, acc_id in enumerate(ids, 1):
        a = db.account_brief(acc_id, uid)
        if not a:
            continue
        try:
            await LOOP.run_in_executor(executor, ig.set_bio, acc_id, uid, text)
            ok.append(a["ig_username"])
        except ig.IGError as e:
            bad.append((a["ig_username"], _strip_tags(str(e))))
        except Exception as e:  # noqa: BLE001
            bad.append((a["ig_username"], str(e)))
        await safe_edit(status, f"⏳ बायो सेट हो रहा है... ({i}/{len(ids)})\n{ui.bar(i, len(ids))}")
        if i < len(ids):
            await asyncio.sleep(3)
    lines = [ui.title("✏️", "BIO UPDATED")]
    lines.append(f"<blockquote>{esc(text)}</blockquote>")
    if ok:
        lines.append(f"✅ {len(ok)} अकाउंट: " + ", ".join(f"@{esc(x)}" for x in ok[:20]))
    for name, err in bad[:20]:
        lines.append(f"❌ @{esc(name)} — <i>{esc(err[:120])}</i>")
    kb = Kb([[Btn("👤 अकाउंट्स", callback_data="accs:0"), home_btn()]])
    await safe_edit(status, "\n".join(lines), kb)


# ═════════════════════════ start ═════════════════════════

async def main():
    global LOOP, DL_SEM
    LOOP = asyncio.get_running_loop()
    DL_SEM = asyncio.Semaphore(3)
    db.init()
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    # अधूरे draft फ़ोल्डर (रीस्टार्ट से पहले के) हटाना
    for folder in MEDIA_DIR.glob("d*"):
        shutil.rmtree(folder, ignore_errors=True)

    await app.start()
    me = await app.get_me()
    try:
        await app.set_bot_commands([
            BotCommand("start", "🏠 मेन्यू"),
            BotCommand("upload", "🚀 नया अपलोड"),
            BotCommand("dashboard", "📊 Views डैशबोर्ड"),
            BotCommand("accounts", "👤 अकाउंट्स"),
            BotCommand("session", "🍪 Session ID से अकाउंट जोड़ें"),
            BotCommand("add", "🔑 पासवर्ड से अकाउंट जोड़ें"),
            BotCommand("cancel", "❌ रद्द करें"),
            BotCommand("help", "❓ मदद"),
        ])
    except Exception:  # noqa: BLE001
        log.warning("set_bot_commands failed")

    for b in db.active_batches():
        DIRTY_BATCHES.add(b["id"])
    asyncio.create_task(worker_loop())
    asyncio.create_task(status_loop())
    asyncio.create_task(cleanup_loop())
    log.info("Bot चालू: @%s | gap=%ss parallel=%s", me.username, UPLOAD_GAP_SECONDS, MAX_PARALLEL_UPLOADS)
    await idle()
    await app.stop()


if __name__ == "__main__":
    app.run(main())
