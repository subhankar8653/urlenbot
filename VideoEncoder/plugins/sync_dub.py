"""
sync_dub.py — /sync : FAN DUB audio ko ORIGINAL video ke saath lip-sync karke mux karo

Use:
  1) Fan-dub wali video/audio file bot ko bhejo → us pe reply karke  /sync  likho
       (optional:  /sync hindi   |  /sync english +0.3   — language tag aur extra manual shift)
  2) Bot bolega "ab ORIGINAL file bhejo" → original file bhejo (ya original pe reply karke /sync)
  3) Bot 2 button dega:
        🎙 Sirf Fan Dub       → original ke saare audio hata ke sirf fan-dub audio (subtitles rahenge)
        ➕ Original + Fan Dub → original audios + fan-dub (fan-dub DEFAULT track)
  3b) Pehli baar SIRF sabse kam quality (jaise 480p) ki original maangta hai. Sync + upload ke baad poochta hai
      "baki quality (720p / 1080p...) ke liye bhi karna hai?" — Haan to agli original bhejo, pehle wala sync result
      reuse hota hai (chhota verify, dobara poora analysis nahi) — Nahi to session band.
  4) Bot offset + speed-farak (25fps PAL jaisa) khud nikalta hai, audio ko shift/tempo karke original
     video+subtitles pe laga ke .mkv bana ke upload kar deta hai.

Args:  /sync [language] [±seconds]
   language : hindi / english / tamil / telugu / bengali / malayalam / kannada / japanese  (track ka naam/language)
   ±seconds : sync ke baad bhi thoda aage-peeche lage to  +0.3 (audio der se) ya -0.2 (audio pehle)
Cancel:  /sync cancel
"""

import asyncio
import contextvars
import io
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor

from pyrogram import Client, ContinuePropagation, StopPropagation, filters
from pyrogram.enums import ParseMode
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import LOGGER, download_dir
from ..utils import job_ctl
from ..utils import audio_sync as AS
from ..utils.database.add_user import AddUserToDatabase
from ..utils.helper import check_chat

_SYNC: dict = {}            # user_id -> session
# FIX: pehle bot ke SHARED thread-pool mein ffprobe/analysis chalta tha — auto-upload/Selenium jobs se pool bhara ho
# to Sync "Finalizing" pe atka rehta tha. Ab apna alag pool (aur ffprobe async subprocess).
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sync")


_LOG_CV: contextvars.ContextVar = contextvars.ContextVar("sync_log", default=None)


async def _bg(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    job = job_ctl.CURRENT.get()
    lg = _LOG_CV.get()

    def _run():
        AS.set_cancel((lambda: bool(job is not None and getattr(job, "cancelled", False))) if job is not None else None)
        AS.set_log(lg)
        try:
            return ctx.run(fn, *args, **kwargs)
        finally:
            AS.set_cancel(None)
            AS.set_log(None)

    return await loop.run_in_executor(_POOL, _run)


async def _say(pm, text: str, **kw):
    """Status edit — fail ho to bhi kabhi chup nahi (log + dobara try)."""
    kw.setdefault("parse_mode", ParseMode.HTML)
    try:
        await pm.edit(text, **kw)
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" in str(e).upper():
            return
        LOGGER.warning(f"[Sync] status edit fail: {e!r}")
_TTL = 3600
_LANGS = {
    "hindi": ("hin", "Hindi"), "hin": ("hin", "Hindi"), "hi": ("hin", "Hindi"),
    "english": ("eng", "English"), "eng": ("eng", "English"), "en": ("eng", "English"),
    "tamil": ("tam", "Tamil"), "tam": ("tam", "Tamil"),
    "telugu": ("tel", "Telugu"), "tel": ("tel", "Telugu"),
    "bengali": ("ben", "Bengali"), "ben": ("ben", "Bengali"), "bangla": ("ben", "Bengali"),
    "malayalam": ("mal", "Malayalam"), "mal": ("mal", "Malayalam"),
    "kannada": ("kan", "Kannada"), "kan": ("kan", "Kannada"),
    "japanese": ("jpn", "Japanese"), "jpn": ("jpn", "Japanese"),
}
_MEDIA_EXT = {".mkv", ".mp4", ".webm", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".mka", ".m4a", ".aac", ".ac3",
              ".eac3", ".opus", ".ogg", ".flac", ".wav", ".mp3", ".dts", ".mp2"}


# ───────────────────────── helpers ─────────────────────────
def _cleanup(sess: dict):
    for k in ("fan", "orig"):
        p = sess.get(k)
        if p:
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except Exception:
                pass
    d = sess.get("workdir")
    if d:
        shutil.rmtree(d, ignore_errors=True)


def _gc():
    now = time.time()
    for uid in [u for u, s in _SYNC.items() if now - s.get("ts", 0) > _TTL]:
        _cleanup(_SYNC.pop(uid))


def _is_media_msg(m: Message) -> bool:
    if not m:
        return False
    if m.video or m.audio:
        return True
    if m.document:
        name = (m.document.file_name or "").lower()
        mt = (m.document.mime_type or "").lower()
        return mt.startswith(("video/", "audio/")) or os.path.splitext(name)[1] in _MEDIA_EXT
    return False


def _parse_args(text: str) -> dict:
    out = {"lang": "hin", "lang_name": "Hindi", "shift": 0.0}      # default Hindi (channel Hindi dub ka hai); /sync english se badlo
    for tok in (text or "").split()[1:]:
        t = tok.lower().strip()
        if t in _LANGS:
            out["lang"], out["lang_name"] = _LANGS[t]
        elif re.fullmatch(r"[+-]\d+(?:\.\d+)?", t):
            out["shift"] = float(t)
    return out


def _fmt_streams(info: dict) -> str:
    a = ", ".join(f"{x['lang']}/{x['codec']}/{x['channels']}ch" for x in info["audio"]) or "—"
    return f"🔊 {a} • 💬 subs: {info['sub']}"


async def _send_log(bot: Client, uid: int, lg, sess: dict, why: str):
    """Fail hone par poora log (.txt) user ko bhejo — wajah dikhane ke liye."""
    try:
        head = [f"=== SYNC FAIL LOG ===", f"time: {time.strftime('%Y-%m-%d %H:%M:%S')}", f"reason: {why}", ""]
        try:
            head.append(await _bg(AS.env_info))
        except Exception as e:
            head.append(f"env_info error: {e}")
        head += ["", f"args: {sess.get('args')}", f"fan: {sess.get('fan')}", f"orig: {sess.get('orig')}",
                 f"fan_info: {sess.get('fan_info')}", f"orig_info: {sess.get('orig_info')}", "", "--- steps ---"]
        body = "\n".join(head) + "\n" + (lg.text() if lg else "(no log)") + "\n"
        buf = io.BytesIO(body.encode("utf-8", "replace"))
        buf.name = "sync_log.txt"
        await bot.send_document(uid, buf, caption=f"🧪 Sync fail log — {why[:150]}")
    except Exception as e:
        LOGGER.warning(f"[Sync] log send fail: {e!r}")


def _kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎙 Sirf Fan Dub", callback_data="snc:only"),
         InlineKeyboardButton("➕ Original + Fan Dub", callback_data="snc:both")],
        [InlineKeyboardButton("❌ Cancel", callback_data="snc:cancel")],
    ])


def _more_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Haan, baki quality bhi", callback_data="snc:more_yes"),
         InlineKeyboardButton("❌ Nahi, bas", callback_data="snc:more_no")],
    ])


def _quality_label(path: str, info: dict) -> str:
    """File ke naam se (480p / 720p / 1080p) ya video height se quality ka naam."""
    m = re.search(r"(?<!\d)(\d{3,4})\s*p(?![a-z])", os.path.basename(path or ""), re.I)
    if m:
        return f"{m.group(1)}p"
    try:
        h = (info.get("video") or [{}])[0].get("h")
        if h:
            return f"{int(h)}p"
    except Exception:
        pass
    return "original"


def _drop_orig(sess: dict):
    """Ek quality ho gayi — uski original + output file hata do (disk bachane ke liye); fan file aur result rakho."""
    p = sess.get("orig")
    if p:
        try:
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass
    sess["orig"] = None
    d = sess.get("workdir")
    if d:
        shutil.rmtree(d, ignore_errors=True)


async def _after_success(bot: Client, uid: int, sess: dict):
    """Ek quality poori — baki quality ke liye poocho."""
    label = sess.get("last_label") or "ye quality"
    dl = sess.setdefault("done", [])
    if label not in dl:
        dl.append(label)
    done = ", ".join(dl)
    _drop_orig(sess)
    sess["state"], sess["ts"] = "ask_more", time.time()
    await bot.send_message(
        uid,
        f"✅ <b>{label}</b> ho gayi. (Ab tak: {done})\n\n"
        "Baki quality (jaise 720p / 1080p) ke liye bhi ye fan dub lagana hai?\n"
        "• <b>Haan</b> — agli quality ki original bhejo, wahi sync use hoga (fast, dobara analysis nahi)\n"
        "• <b>Nahi</b> — session band",
        parse_mode=ParseMode.HTML, reply_markup=_more_kb())


def _sha1_file(path: str) -> str:
    import hashlib
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


async def _download(bot: Client, replied: Message, status: Message):
    """Download + integrity check. Turbo/parallel download kabhi adhoori (zero-filled) file chhod de to sync ka
    'Signal nahi bana' aata tha — ab file ke 5 jagah decode check hota hai, kharab ho to single-connection se dobara."""
    from .rename import _download_replied_file
    path = await _download_replied_file(bot, replied, status)
    if not path:
        return path
    media = replied.video or replied.audio or replied.document
    want = int(getattr(media, "file_size", 0) or 0)

    async def _bad(p):
        try:
            if want and os.path.getsize(p) != want:
                return True, f"size {os.path.getsize(p)} != {want}"
            good, total, detail = await asyncio.to_thread(AS.integrity, p)
            return (total > 0 and good < max(1, total - 1)), detail
        except AS.SyncError:
            raise
        except Exception as e:  # noqa: BLE001
            LOGGER.warning(f"[Sync] integrity check skip: {e!r}")
            return False, "skip"

    bad, detail = await _bad(path)
    if not bad:
        return path
    LOGGER.warning(f"[Sync] download adhoora/kharab ({detail}) — single-connection se dobara: {path}")
    await _say(status, "⚠️ <b>Download adhoora nikla</b> — safe tareeke se dobara download kar raha hoon...")
    try:
        sha1 = await asyncio.to_thread(_sha1_file, path)
    except Exception:
        sha1 = None
    try:
        os.remove(path)
    except OSError:
        pass
    # re-download: apna progress (file size poll) — pehle ka progress message "done" mark ho chuka hota hai, wahan bar nahi chalta
    dl_task = asyncio.ensure_future(replied.download(file_name=path))
    t0 = time.time()
    try:
        while not dl_task.done():
            await asyncio.wait({dl_task}, timeout=3)
            if dl_task.done():
                break
            try:
                cur = os.path.getsize(path)
            except OSError:
                cur = 0
            pct = f" ({cur * 100 / want:.0f}%)" if want else ""
            try:
                await _say(status, f"⚠️ <b>Download adhoora nikla</b> — safe tareeke se dobara download ho rahi hai...\n"
                                   f"⬇️ {cur / 1048576:.1f}"
                                   + (f" / {want / 1048576:.1f}" if want else "") + f" MB{pct} • {int(time.time() - t0)}s")
            except Exception:
                pass
        path2 = dl_task.result()
    except asyncio.CancelledError:
        dl_task.cancel()
        raise
    except Exception as e:  # noqa: BLE001
        LOGGER.error(f"[Sync] re-download fail: {e!r}")
        raise RuntimeError("Download dobara bhi fail hua — thodi der baad file phir bhejo")
    path2 = str(path2 or path)
    bad, detail = await _bad(path2)
    try:
        sha2 = await asyncio.to_thread(_sha1_file, path2)
    except Exception:
        sha2 = None
    same = bool(sha1 and sha2 and sha1 == sha2)
    LOGGER.warning(f"[Sync] download#1 sha1={sha1} download#2 sha1={sha2} same={same} bad_after_redownload={bad} ({detail})")
    if not bad:
        LOGGER.warning("[Sync] pehla (turbo) download kharab tha, dobara wala theek — turbo downloader mein gadbad")
        return path2
    if same:
        # Dono baar Telegram se bilkul wahi bytes aaye aur wo decode nahi hote => file Telegram par hi kharab hai
        try:
            os.remove(path2)
        except OSError:
            pass
        raise RuntimeError(
            "Ye fan-dub file Telegram par hi kharab hai — 2 baar alag tareeke se download ki, dono baar bilkul "
            f"same kharab data aaya ({detail}). Sahi/poori file dobara upload karke bhejo "
            "(jis tool/bot se banai, usse dobara export/upload karo).")
    LOGGER.error(f"[Sync] dono download alag + dono kharab: {detail} — phir bhi aage badh raha hoon")
    await _say(status, f"⚠️ File saaf nahi lag rahi ({detail}) — phir bhi sync try kar raha hoon...")
    return path2


# ───────────────────────── /sync ─────────────────────────
@Client.on_message(filters.command("sync") & filters.private)
async def sync_cmd(bot: Client, message: Message):
    c = await check_chat(message, chat="Both")
    if not c:
        return
    await AddUserToDatabase(bot, message)
    uid = message.from_user.id
    _gc()
    args = _parse_args(message.text or "")
    low = (message.text or "").lower().split()
    sess = _SYNC.get(uid)

    if len(low) > 1 and low[1] in ("cancel", "stop", "clear"):
        if sess:
            _cleanup(_SYNC.pop(uid, {}))
        await message.reply("❌ Sync session cancel kar diya.")
        return

    replied = message.reply_to_message
    if not _is_media_msg(replied):
        if sess and sess.get("state") == "wait_orig":
            await message.reply("⏳ Fan-dub file mil chuki hai. Ab <b>sabse kam quality</b> (jaise 480p) ki "
                                "<b>ORIGINAL</b> file bhejo.\n"
                                "Cancel: <code>/sync cancel</code>", parse_mode=ParseMode.HTML)
        elif sess and sess.get("state") == "wait_orig_more":
            await message.reply("⏳ Ab agli quality (720p / 1080p...) ki <b>ORIGINAL</b> file bhejo.\n"
                                "Cancel / bas karna ho: <code>/sync cancel</code>", parse_mode=ParseMode.HTML)
        elif sess and sess.get("state") == "ask_more":
            await message.reply("☝️ Upar ke buttons se chuno: baki quality bhi karni hai ya nahi.\n"
                                "Band karne ke liye: <code>/sync cancel</code>", parse_mode=ParseMode.HTML)
        else:
            await message.reply(
                "🎙 <b>Fan Dub Sync</b>\n\n"
                "1️⃣ Fan-dub file bhejo → us pe reply karke <code>/sync</code>\n"
                "2️⃣ Phir <b>sabse kam quality</b> (jaise 480p) ki <b>original</b> file bhejo\n"
                "3️⃣ Button se chuno: <b>Sirf Fan Dub</b> ya <b>Original + Fan Dub</b>\n\n"
                "4️⃣ Ho jaane par bot poochega: baki quality (720p/1080p) bhi karni hai? — Haan to bas unki original bhejte jao\n\n"
                "Optional: <code>/sync hindi</code> (language tag), <code>/sync +0.3</code> (extra shift)\n"
                "Cancel: <code>/sync cancel</code>", parse_mode=ParseMode.HTML)
        return

    # Pehle se fan-dub wait mein hai aur ab doosri file pe reply => ye ORIGINAL hai
    if sess and sess.get("state") in ("wait_orig", "wait_orig_more"):
        await _take_original(bot, message, replied, sess)
        return

    # Naya session: ye file FAN DUB hai
    if sess:
        _cleanup(_SYNC.pop(uid, {}))
    status = await message.reply("<b>⬇️ Fan-dub file download ho rahi hai...</b>", parse_mode=ParseMode.HTML)
    sess = {"state": "dl_fan", "ts": time.time(), "args": args, "fan": None, "orig": None,
            "workdir": os.path.join(download_dir, f"sync_{uid}_{int(time.time())}")}
    _SYNC[uid] = sess

    async def _body(pm):
        try:
            path = await _download(bot, replied, pm)
            if not path:
                await _say(pm, "❌ Download fail hua (ya file type unsupported).")
                _cleanup(_SYNC.pop(uid, {}))
                return
            sess["fan"], sess["ts"] = path, time.time()
            await _say(pm, "✅ <b>Download complete</b>\n🔍 File check ho rahi hai (audio tracks / length)...")
            fi = await AS.aprobe(path)
            if not fi["audio"]:
                await _say(pm, "❌ Is file mein koi <b>audio</b> track nahi mila.")
                _cleanup(_SYNC.pop(uid, {}))
                return
            sess["fan_info"], sess["state"] = fi, "wait_orig"
            extra = f"\n🌐 Language tag: <b>{args['lang_name']}</b>" if args["lang_name"] else ""
            extra += f"\n⏱ Extra shift: <b>{args['shift']:+.2f}s</b>" if args["shift"] else ""
            await _say(pm,
                "✅ <b>Fan-dub file mil gayi</b>\n"
                f"<code>{os.path.basename(path)}</code>\n"
                f"{_fmt_streams(fi)} • ⏱ {fi['duration'] / 60:.1f} min{extra}\n\n"
                "Ab <b>sabse kam quality</b> (jaise 480p) ki <b>ORIGINAL</b> file bhejo "
                "(video — jisme subtitles / original audio hain).\n"
                "<i>Baki quality (720p/1080p) ka sync ke baad poochunga — abhi sirf ek file bhejo.</i>\n"
                "<i>Cancel: /sync cancel</i>")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            LOGGER.error(f"[Sync] fan step error: {e}", exc_info=True)
            await _say(pm, f"❌ Fan-dub file ka step fail: <code>{e}</code>")
            _cleanup(_SYNC.pop(uid, {}))

    await job_ctl.run_cancelable(status, uid, "Sync (download)", _body)


async def _take_original(bot: Client, message: Message, media: Message, sess: dict):
    uid = message.from_user.id
    more = sess.get("state") == "wait_orig_more"          # 2nd/3rd quality — pehle wala sync reuse hoga
    prev_state = sess.get("state")
    sess["state"], sess["ts"] = "dl_orig", time.time()
    status = await message.reply("<b>⬇️ Original file download ho rahi hai...</b>", parse_mode=ParseMode.HTML)

    async def _body(pm):
        try:
            path = await _download(bot, media, pm)
            if not path:
                await _say(pm, "❌ Original download fail hua.")
                sess["state"] = prev_state
                return
            # download ka 100% "Finalizing" message turant badlo — user ko dikhe ki agla step chal raha hai
            await _say(pm, "✅ <b>Original download complete</b>\n🔍 File check ho rahi hai (video / audio / subtitles)...")
            oi = await AS.aprobe(path)
            if not oi["video"]:
                await _say(pm, "❌ Original mein <b>video</b> nahi mila — video file bhejo.")
                try:
                    os.remove(path)
                except Exception:
                    pass
                sess["state"] = prev_state
                return
            if more:
                label = _quality_label(path, oi)
                sess["orig"], sess["orig_info"], sess["state"], sess["ts"] = path, oi, "running", time.time()
                sess["last_label"] = label
                await _say(pm, f"✅ <b>{label}</b> original mil gayi — pehle wala sync use ho raha hai...")
                ok = await _do_sync(bot, uid, sess, sess["mode"], pm, media)
                if ok:
                    await _after_success(bot, uid, sess)
                else:
                    _drop_orig(sess)
                    sess["state"], sess["ts"] = "wait_orig_more", time.time()
                    try:
                        await bot.send_message(uid, "↩️ Is quality mein dikkat aayi. Dobara original bhejo, ya "
                                                    "<code>/sync cancel</code> se band karo.", parse_mode=ParseMode.HTML)
                    except Exception:
                        pass
                return
            sess["orig"], sess["orig_info"], sess["state"], sess["ts"] = path, oi, "choose", time.time()
            sess["msg"] = pm
            fi = sess["fan_info"]
            warn = ""
            if abs(fi["duration"] - oi["duration"]) > 60:
                warn = (f"\n⚠️ Lambai alag hai: fan {fi['duration'] / 60:.1f} min vs original "
                        f"{oi['duration'] / 60:.1f} min (sync phir bhi try hoga)")
            await _say(pm,
                "✅ <b>Dono file ready</b>\n\n"
                f"🎙 Fan dub: {_fmt_streams(fi)} • {fi['duration'] / 60:.1f} min\n"
                f"🎬 Original: {_fmt_streams(oi)} • {oi['duration'] / 60:.1f} min{warn}\n\n"
                "Kya chahiye?\n"
                "• <b>Sirf Fan Dub</b> — original ke audio hat jayenge (subtitles rahenge)\n"
                "• <b>Original + Fan Dub</b> — dono, fan dub default",
                reply_markup=_kb())
        except asyncio.CancelledError:
            _cleanup(_SYNC.pop(uid, {}))
            raise
        except Exception as e:
            LOGGER.error(f"[Sync] original step error: {e}", exc_info=True)
            sess["state"] = prev_state
            await _say(pm, f"❌ Original file ka step fail: <code>{e}</code>\n<i>Dobara original bhejo.</i>")

    await job_ctl.run_cancelable(status, uid, "Sync (download)", _body)


# Original file seedhe bhejne par (reply ke bina)
@Client.on_message(filters.private & (filters.video | filters.document | filters.audio), group=-7)
async def sync_original_input(bot: Client, message: Message):
    if not message.from_user:
        raise ContinuePropagation
    sess = _SYNC.get(message.from_user.id)
    if not sess or sess.get("state") not in ("wait_orig", "wait_orig_more") or not _is_media_msg(message):
        raise ContinuePropagation
    await _take_original(bot, message, message, sess)
    raise StopPropagation


# ───────────────────────── buttons ─────────────────────────
@Client.on_callback_query(filters.regex(r"^snc:"))
async def sync_cb(bot: Client, cb: CallbackQuery):
    uid = cb.from_user.id
    sess = _SYNC.get(uid)
    act = cb.data.split(":")[1]
    if act in ("more_yes", "more_no"):
        if not sess or sess.get("state") != "ask_more":
            await cb.answer("Session khatam ho chuka hai. /sync se dobara shuru karo.", show_alert=True)
            return
        if act == "more_no":
            done = ", ".join(sess.get("done") or [])
            _cleanup(_SYNC.pop(uid, {}))
            await cb.answer("Done")
            try:
                await cb.message.edit(f"✅ Sab ho gaya ({done}). Session band.")
            except Exception:
                pass
            return
        sess["state"], sess["ts"] = "wait_orig_more", time.time()
        await cb.answer()
        try:
            await cb.message.edit(
                "📥 Ab agli quality ki <b>ORIGINAL</b> file bhejo (jaise 720p / 1080p).\n"
                "Ek-ek karke bhejo — har ek ke baad poochunga. Pehle wala sync use hoga, isliye fast hoga.\n"
                "<i>Bas karna ho: /sync cancel</i>", parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return
    if not sess or sess.get("state") != "choose":
        await cb.answer("Session khatam ho chuka hai. /sync se dobara shuru karo.", show_alert=True)
        return
    if act == "cancel":
        _cleanup(_SYNC.pop(uid, {}))
        await cb.answer("Cancelled")
        try:
            await cb.message.edit("❌ Sync cancel kar diya.")
        except Exception:
            pass
        return
    mode = "only" if act == "only" else "both"
    sess["state"] = "running"
    sess["mode"] = mode
    sess["last_label"] = _quality_label(sess.get("orig") or "", sess.get("orig_info") or {})
    await cb.answer("Sync shuru...")
    status = cb.message
    orig_msg = cb.message.reply_to_message or cb.message
    ok = False

    async def _body(pm):
        nonlocal ok
        ok = await _do_sync(bot, uid, sess, mode, pm, orig_msg)

    try:
        await job_ctl.run_cancelable(status, uid, "Sync", _body)
    except BaseException:
        _cleanup(_SYNC.pop(uid, {}))
        raise
    if ok and _SYNC.get(uid) is sess:
        await _after_success(bot, uid, sess)
    else:
        _cleanup(_SYNC.pop(uid, {}))


async def _watch(status, prog: dict, stop: asyncio.Event):
    """Status har 3s update — step + kitna time ho gaya (taaki dikhe ki kuch atka nahi)."""
    t0, last = time.time(), None
    while not stop.is_set():
        txt = prog.get("text")
        if txt:
            el = int(time.time() - t0)
            full = f"{txt}\n⏱ {el // 60}:{el % 60:02d}"
            if full != last:
                await _say(status, full)
                last = full
        try:
            await asyncio.wait_for(stop.wait(), 3)
        except asyncio.TimeoutError:
            pass


async def _do_sync(bot: Client, uid: int, sess: dict, mode: str, status, orig_message: Message):
    args = sess["args"]
    fi, oi = sess["fan_info"], sess["orig_info"]
    orig, fan = sess["orig"], sess["fan"]
    os.makedirs(sess["workdir"], exist_ok=True)
    lg = AS.SyncLog()
    _LOG_CV.set(lg)
    lg.add(f"mode={mode} args={args}")
    lg.add(f"fan : {os.path.basename(fan)} size={os.path.getsize(fan) / 1048576:.1f}MB info={fi}")
    lg.add(f"orig: {os.path.basename(orig)} size={os.path.getsize(orig) / 1048576:.1f}MB info={oi}")
    prog = {"text": "<b>🔎 Sync shuru ho gaya...</b>"}
    stop = asyncio.Event()
    watcher = asyncio.ensure_future(_watch(status, prog, stop))
    out_path = None
    try:
        # fan audio track: language arg match ho to wahi, warna pehla
        f_idx = 0
        if args["lang"] != "und":
            for i, a in enumerate(fi["audio"]):
                if a["lang"].startswith(args["lang"][:2]):
                    f_idx = i
                    break

        def _prog(t):
            prog["text"] = f"<b>{t}</b>"

        res, reused = None, False
        prev = sess.get("res")
        if prev is not None:
            ok_reuse, why = await _bg(AS.verify_reuse, orig, fan, prev, 0, sess.get("f_idx", f_idx),
                                      sess.get("ref_dur", 0.0), AS.DEFAULT_LAG_MAX, _prog)
            lg.add(f"reuse check: {ok_reuse} ({why})")
            if ok_reuse:
                res, reused = prev, True
                f_idx = sess.get("f_idx", f_idx)
            else:
                prog["text"] = f"<b>⚠️ Pehle wala sync is file pe fit nahi ({why}) — naya analysis kar raha hoon...</b>"
        if res is None:
            res = await _bg(AS.analyze, orig, fan, 0, f_idx, AS.DEFAULT_LAG_MAX, _prog)
        sess["res"], sess["f_idx"], sess["ref_dur"] = res, f_idx, oi["duration"]

        title = f"Fan Dub ({args['lang_name']})" if args["lang_name"] else "Fan Dub"
        stem = AS.sanitize_name(os.path.splitext(os.path.basename(orig))[0])
        out_path = os.path.join(sess["workdir"], f"{stem} [{title}].mkv")
        fa = fi["audio"][f_idx]
        ch = 6 if fa["channels"] >= 6 else 2
        cmd, shift = AS.mux_cmd(orig, fan, out_path, res, mode, args["shift"], oi, f_idx, args["lang"], title,
                                "384k" if ch == 6 else "192k", ch, fa.get("sample_rate", 48000))
        prog["text"] = f"<b>🎛 Step 3/3 — audio sync karke mux ho raha hai (offset {res.c:+.2f}s)...</b>"

        def _mux_prog(pct):
            prog["text"] = f"<b>🎛 Step 3/3 — mux {pct}%</b>"

        await _bg(AS.run_mux, cmd, 3600, oi["duration"], _mux_prog)

        if not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024 * 100:
            raise AS.SyncError("Output file nahi bani")
        oi2 = await AS.aprobe(out_path)
        if oi2["duration"] < oi["duration"] * 0.97:
            res.warnings.append(f"Output chhota hai ({oi2['duration'] / 60:.1f} vs {oi['duration'] / 60:.1f} min)")

        win_txt = "\n".join(f"  • {w.center / 60:.1f} min: {w.lag:+.3f}s ({w.method}, match {w.score:.2f})" for w in res.windows)
        label = sess.get("last_label") or ""
        rep = (
            f"✅ <b>Sync ho gaya</b>" + (f" — <b>{label}</b>" if label else "")
            + ("\n♻️ Pehle wale sync ka result reuse hua (verify OK)" if reused else "") + "\n"
            f"⏱ Offset: <b>{res.c:+.3f}s</b>"
            + (f" • Speed: <b>{res.a:.5f}x</b>" if res.drift else "")
            + (f" • Extra: <b>{args['shift']:+.2f}s</b>" if args["shift"] else "")
            + f"\n🎯 Confidence: <b>{res.confidence:.2f}</b> ({res.method})\n{win_txt}"
        )
        if res.warnings:
            rep += "\n⚠️ " + "\n⚠️ ".join(res.warnings)
        rep += ("\n\n<i>Thoda aage-peeche lage to dobara /sync +0.2 ya /sync -0.2 try karo "
                "(+ = audio der se, − = audio pehle).</i>")
        prog["text"] = "<b>📤 Uploading...</b>"
        from ..utils.uploads.telegram import upload_to_tg
        stop.set()
        await watcher
        await status.edit("<b>📤 Uploading...</b>", parse_mode=ParseMode.HTML)
        # /url jaisa hi upload: default caption (+ caption style, swap, community tag), saved thumbnail/cover,
        # auto channel upload — bas caption ke end mein "[Fan Dub]" extra aur file .mkv hi rehti hai
        cap = None
        try:
            from ..utils import auto_caption as _AC
            from ..utils.community import get_community_tag
            from ..utils.database.access_db import db as _db
            chan = await get_community_tag(uid, all_names=True)
            bl = await _db.get_blacklist(uid)
            cap = await asyncio.to_thread(_AC.build_fandub_caption, os.path.basename(orig), out_path,
                                          args["lang_name"] or "Hindi", chan, bl)
            lg.add(f"caption: {cap}")
        except Exception as ce:                    # caption build fail ho to bhi upload na ruke
            LOGGER.warning(f"[Sync] fandub caption fail: {ce!r}")
        await upload_to_tg(out_path, orig_message, status, "OG", user_id=uid,
                           source_name=os.path.basename(orig), tag="[Fan Dub]", ext=".mkv",
                           custom_caption=cap, caption_ext=".mp4")
        try:
            await orig_message.reply(rep, parse_mode=ParseMode.HTML)
        except Exception:
            await bot.send_message(uid, rep, parse_mode=ParseMode.HTML)
        return True
    except asyncio.CancelledError:
        raise
    except AS.SyncError as e:
        stop.set()
        lg.add(f"SyncError: {e}")
        await _say(status, f"❌ <b>Sync fail:</b> {e}\n\n📎 Poora log file bhej raha hoon (wajah dekhne ke liye).")
        if str(e) != "Cancelled":
            await _send_log(bot, uid, lg, sess, str(e))
        return False
    except Exception as e:
        import traceback
        LOGGER.error(f"[Sync] error: {e}", exc_info=True)
        stop.set()
        lg.add("EXCEPTION: " + traceback.format_exc())
        await _say(status, f"❌ Sync error: <code>{e}</code>\n\n📎 Poora log file bhej raha hoon.")
        await _send_log(bot, uid, lg, sess, f"{type(e).__name__}: {e}")
        return False
    finally:
        stop.set()
        try:
            await watcher
        except Exception:
            pass
