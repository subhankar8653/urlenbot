"""
sync_queue.py — /sync ke commands, settings aur poore season ki line (queue).

Flow:
  1) Fan-dub file pe reply /sync  -> naya episode
  2) Sabse kam quality ki original bhejo -> us episode ka kaam line mein lag jaata hai (khaali ho to turant shuru)
  3) Baki qualities bhejo -> sirf list mein judti hain (download apni baari pe) -> ✅ Done
  4) Agla episode: phir fan-dub pe /sync ... jitne chahe. Ek-ek karke sab hote hain.

/sync settings  — Sirf Fan Dub / Original + Fan Dub / har baar poocho
/sync queue     — line dekho
/sync done      — chalu episode ki list band
/sync cancel    — sab kuch roko aur line khaali

Line sync_queue.json mein bhi likhi jaati hai: bot restart ho to agla /sync likhte hi wahan se chalu.
(Redeploy / naya container banane par ye file chali jaati hai.)
"""

import asyncio
import json
import os
import shutil
import time

from pyrogram import Client, ContinuePropagation, StopPropagation, filters
from pyrogram.enums import ParseMode
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import LOGGER, download_dir
from ..utils import job_ctl
from ..utils import audio_sync as AS
from ..utils.database.access_db import db
from ..utils.database.add_user import AddUserToDatabase
from ..utils.helper import check_chat
from .sync_dub import (_do_fast, _do_sync, _download, _drop_orig, _is_media_msg, _parse_args, _quality_label,
                       _say)

_U: dict = {}                       # uid -> {"eps": [...], "worker", "wake", "job", "next"}
_RUN = asyncio.Lock()               # ek time pe ek hi sync (server ki RAM kam hai)
QUIET = 12                          # aakhri file ke itne sec baad sabse kam quality se kaam shuru
CLOSE_MANY, CLOSE_ONE = 60, 180     # itni der koi nayi file na aaye to list apne aap band (Done bhoolne par)
_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(download_dir)), "sync_queue.json")
_MODES = {"only": "🎙 Sirf Fan Dub", "both": "➕ Original + Fan Dub", "ask": "❓ Har episode pe poocho"}


# ───────────────────────── settings ─────────────────────────
async def _get_mode(uid: int) -> str:
    try:
        m = (await db._get_user(uid)).get("sync_mode")
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"[Sync] setting padh nahi paya: {e!r}")
        m = None
    return m if m in _MODES else "ask"


async def _set_mode(uid: int, mode: str):
    await db.col.update_one({"id": uid}, {"$set": {"sync_mode": mode}}, upsert=True)


def _settings_kb(cur: str):
    return InlineKeyboardMarkup([[InlineKeyboardButton(("✅ " if k == cur else "") + v,
                                                       callback_data=f"snq:set:{k}")] for k, v in _MODES.items()])


# ───────────────────────── state ─────────────────────────
def _state(uid: int) -> dict:
    st = _U.get(uid)
    if st is None:
        st = _U[uid] = {"eps": [], "worker": None, "wake": asyncio.Event(), "job": None, "next": 1,
                        "lock": asyncio.Lock()}
    return st


def _new_ep(st: dict, chat: int, fan: Message, args: dict, mode) -> dict:
    ep = {"id": st["next"], "chat": chat, "fan": fan, "args": args, "mode": mode, "items": [], "closed": False,
          "first_done": False, "results": [], "card": None, "sess": None, "last_add": 0.0, "card_task": None}
    st["next"] += 1
    st["eps"].append(ep)
    return ep


def _draft(st: dict):
    return next((e for e in reversed(st["eps"]) if not e["closed"]), None)


def _find(st: dict, ep_id: int):
    return next((e for e in st["eps"] if e["id"] == ep_id), None)


def _media(m: Message):
    return m.video or m.document or m.audio


def _uq(m: Message) -> str:
    return getattr(_media(m), "file_unique_id", None) or f"{m.chat.id}:{m.id}"


def _name(m: Message) -> str:
    return getattr(_media(m), "file_name", None) or (m.caption or "file").splitlines()[0]


def _ep_title(ep: dict) -> str:
    return f"#{ep['id']} {_name(ep['fan'])[:45]}".replace("<", "").replace(">", "")


def _save():
    try:
        try:
            with open(_STATE_FILE) as fh:
                data = json.load(fh)                # jin users ki line abhi load nahi hui, wo mite nahi
        except (OSError, ValueError):
            data = {}
        for uid, st in _U.items():
            data.pop(str(uid), None)
            if st["eps"]:
                data[str(uid)] = [{"chat": e["chat"], "fan": e["fan"].id, "args": e["args"], "mode": e["mode"],
                                   "items": [i["msg"].id for i in e["items"]]} for e in st["eps"]]
        tmp = _STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, _STATE_FILE)
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"[Sync] queue save fail: {e!r}")


def _item(msg: Message) -> dict:
    name = _name(msg)
    label = _quality_label(name, {})
    if label == "original" and getattr(_media(msg), "height", None):
        label = f"{_media(msg).height}p"
    return {"msg": msg, "uq": _uq(msg), "name": name, "label": label}


async def _restore(bot: Client, uid: int) -> int:
    """Restart ke baad pehli baar: file se line wapas."""
    if uid in _U:
        return 0
    try:
        with open(_STATE_FILE) as fh:
            saved = json.load(fh).get(str(uid)) or []
    except (OSError, ValueError):
        saved = []
    st = _state(uid)
    for row in saved:
        try:
            msgs = await bot.get_messages(row["chat"], [row["fan"]] + row["items"])
            fan, rest = msgs[0], [m for m in msgs[1:] if _is_media_msg(m)]
            if not _is_media_msg(fan) or not rest:
                continue
            ep = _new_ep(st, row["chat"], fan, row["args"], row["mode"])
            ep["items"], ep["closed"] = [_item(m) for m in rest], True
        except Exception as e:  # noqa: BLE001
            LOGGER.warning(f"[Sync] restore fail: {e!r}")
    return len(st["eps"])


def _kick(bot: Client, uid: int):
    st = _state(uid)
    st["wake"].set()
    if st["eps"] and (st["worker"] is None or st["worker"].done()):
        st["worker"] = asyncio.ensure_future(_worker(bot, uid, st))


# ───────────────────────── cards ─────────────────────────
async def _card(bot: Client, ep: dict):
    """Chalu episode ka card — hamesha sabse neeche."""
    got = [r[0] for r in ep["results"]] + [i["label"] for i in ep["items"]]
    text = (f"📦 <b>Episode {_ep_title(ep)}</b>\n"
            f"Mode: {_MODES[ep['mode']] if ep['mode'] else 'neeche chuno'}\n"
            f"Qualities: <b>{', '.join(got) or 'abhi koi nahi'}</b>\n\n")
    rows = []
    if not got:
        text += ("Ab <b>ORIGINAL</b> ki saari qualities (360p / 480p / 720p / 1080p) <b>ek saath</b> bhej do.\n"
                 "Sabse kam wali main khud chun ke pehle chalaunga.")
    else:
        text += (f"{QUIET}s tak nayi file na aaye to sabse kam quality se kaam shuru ho jayega.\n"
                 "Sab bhej diya ho to <b>✅ Done</b> dabao (turant shuru).\n"
                 "<i>Agla episode: uske fan-dub pe /sync.</i>")
        if not ep["mode"]:
            rows.append([InlineKeyboardButton(_MODES[m], callback_data=f"snq:mode:{ep['id']}:{m}")
                         for m in ("only", "both")])
        rows.append([InlineKeyboardButton("✅ Done", callback_data=f"snq:done:{ep['id']}")])
    rows.append([InlineKeyboardButton("✖️ Ye episode hatao", callback_data=f"snq:drop:{ep['id']}")])
    old, ep["card"] = ep["card"], None
    if old is not None:
        try:
            await old.delete()
        except Exception:
            pass
    ep["card"] = await bot.send_message(ep["chat"], text, parse_mode=ParseMode.HTML,
                                        reply_markup=InlineKeyboardMarkup(rows))


async def _card_later(bot: Client, ep: dict):
    await asyncio.sleep(1.5)
    ep["card_task"] = None
    if not ep["closed"]:
        await _card(bot, ep)


async def _close(bot: Client, uid: int, ep: dict):
    if ep["closed"]:
        return
    ep["closed"] = True
    if ep["card_task"] is not None:
        ep["card_task"].cancel()
    st = _state(uid)
    if not ep["items"] and not ep["first_done"]:
        _remove(st, ep)
    elif ep["card"] is not None:
        try:
            got = [r[0] for r in ep["results"]] + [i["label"] for i in ep["items"]]
            ahead = st["eps"].index(ep) if ep in st["eps"] else 0
            await ep["card"].edit(
                f"✅ <b>Episode {_ep_title(ep)}</b> line mein: {', '.join(got)}"
                + (f"\n⏳ Isse pehle {ahead} episode" if ahead else ""), parse_mode=ParseMode.HTML,
                reply_markup=None if ep["mode"] else InlineKeyboardMarkup([[
                    InlineKeyboardButton(_MODES[m], callback_data=f"snq:mode:{ep['id']}:{m}")
                    for m in ("only", "both")]]))
        except Exception:
            pass
        ep["card"] = None
    _save()
    _kick(bot, uid)


def _wipe(ep: dict):
    sess = ep.get("sess")
    if not sess:
        return
    for k in ("fan", "orig"):
        p = sess.get(k)
        if p and os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    for k in ("workdir", "keep_dir"):
        if sess.get(k):
            shutil.rmtree(sess[k], ignore_errors=True)
    ep["sess"] = None


def _remove(st: dict, ep: dict):
    if ep in st["eps"]:
        st["eps"].remove(ep)
    _wipe(ep)


# ───────────────────────── worker ─────────────────────────
def _next_item(ep: dict):
    """Hamesha sabse kam quality. Pehli: files aana rukte hi (ya Done). Baki: list band hone par."""
    if not ep["items"] or not ep["mode"]:
        return None
    if not ep["closed"] and (ep["first_done"] or time.time() - ep["last_add"] < QUIET):
        return None
    by_label = all(i["label"].rstrip("p").isdigit() for i in ep["items"])

    def _rank(i):
        size = getattr(_media(i["msg"]), "file_size", 0) or 0
        return (int(i["label"].rstrip("p")) if by_label else 0, size)

    return min(ep["items"], key=_rank)


def _wait_for(ep: dict):
    """Worker kitni der soye (None = jab tak koi jagaye)."""
    if ep["closed"] or not ep["mode"] or not (ep["items"] or ep["first_done"]):
        return None
    if not ep["first_done"]:
        return max(0.05, ep["last_add"] + QUIET - time.time())
    many = len(ep["items"]) + len(ep["results"]) > 1
    return max(0.05, ep["last_add"] + (CLOSE_MANY if many else CLOSE_ONE) - time.time())


async def _worker(bot: Client, uid: int, st: dict):
    try:
        while st["eps"] and _U.get(uid) is st:
            st["wake"].clear()
            ep = st["eps"][0]
            item = _next_item(ep)
            if item is None:
                if ep["closed"] and not ep["items"]:
                    await _finish_ep(bot, st, ep)
                else:
                    delay = _wait_for(ep)
                    try:
                        await asyncio.wait_for(st["wake"].wait(), delay)   # original / mode / Done ka intezaar
                    except asyncio.TimeoutError:
                        if ep["first_done"] and not ep["closed"] and (_wait_for(ep) or 1) <= 0.05:
                            await _close(bot, uid, ep)
                continue
            async with _RUN:
                if _U.get(uid) is not st or ep not in st["eps"] or item not in ep["items"]:
                    continue
                await _process(bot, uid, st, ep, item)
            _save()
        if _U.get(uid) is st:
            _save()
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        LOGGER.error(f"[Sync] worker error: {e}", exc_info=True)
        try:
            await bot.send_message(uid, f"❌ Sync line ruk gayi: <code>{e}</code>\n<code>/sync queue</code> likho.",
                                   parse_mode=ParseMode.HTML)
        except Exception:
            pass


async def _finish_ep(bot: Client, st: dict, ep: dict):
    _remove(st, ep)
    _save()
    if not ep["results"]:
        return
    lines = [("✅ " if ok else "❌ ") + f"<b>{lb}</b>" + ("" if ok else f" — {why}") for lb, ok, why in ep["results"]]
    left = f"\n\n⏭ Line mein abhi {len(st['eps'])} episode" if st["eps"] else "\n\n🏁 Line khatam"
    await bot.send_message(ep["chat"], f"📺 <b>Episode {_ep_title(ep)}</b> complete\n" + "\n".join(lines) + left,
                           parse_mode=ParseMode.HTML)


async def _process(bot: Client, uid: int, st: dict, ep: dict, item: dict):
    first = not ep["first_done"]
    if ep["sess"] is None:
        base = os.path.join(download_dir, f"sync_{uid}_{ep['id']}_{int(time.time())}")
        ep["sess"] = {"args": ep["args"], "mode": ep["mode"], "fan": None, "orig": None, "workdir": base + "_out",
                      "keep_dir": base + "_keep"}
    sess = ep["sess"]
    box = {"ok": False, "why": "dikkat aayi (upar message / log dekho)", "skip_ep": False}
    pm = await bot.send_message(ep["chat"], f"⏳ <b>Episode {_ep_title(ep)} — {item['label']}</b> shuru...",
                                parse_mode=ParseMode.HTML)

    async def _body(pmsg):
        st["job"] = job_ctl.CURRENT.get()
        try:
            if not sess["fan"]:
                path = await _download(bot, ep["fan"], pmsg, "fan-dub file")
                if not path:
                    raise RuntimeError("fan-dub download fail")
                os.makedirs(sess["keep_dir"], exist_ok=True)     # naam takraye nahi (original ka naam same ho sakta hai)
                safe = os.path.join(sess["keep_dir"], "fan" + os.path.splitext(path)[1])
                os.replace(path, safe)
                sess["fan"] = safe
                sess["fan_info"] = await AS.aprobe(safe)
                if not sess["fan_info"]["audio"]:
                    box["skip_ep"] = True
                    raise RuntimeError("fan-dub file mein audio nahi")
            fast = bool(sess.get("synced") and os.path.isfile(sess["synced"]))
            path = await _download(bot, item["msg"], pmsg, "original file", deep=not fast)
            if not path:
                raise RuntimeError("original download fail")
            sess["orig"] = path
            oi = await AS.aprobe(path)
            if not oi["video"]:
                raise RuntimeError("original mein video nahi")
            item["label"] = _quality_label(path, oi)
            sess["orig_info"], sess["last_label"] = oi, item["label"]
            if fast:
                box["ok"] = await _do_fast(bot, uid, sess, pmsg, item["msg"])
            else:
                box["ok"] = await _do_sync(bot, uid, sess, ep["mode"], pmsg, item["msg"])
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            LOGGER.error(f"[Sync] episode step: {e}", exc_info=True)
            box["why"] = str(e)[:140]
            if not sess.get("fan"):
                box["skip_ep"] = True
            await _say(pmsg, f"❌ <b>{item['label']}</b>: <code>{e}</code>")

    try:
        job, _r = await job_ctl.run_cancelable(pm, uid, f"Sync {item['label']}", _body)
    finally:
        st["job"] = None
    if _U.get(uid) is not st:
        return
    _drop_orig(sess)
    cancelled = bool(getattr(job, "cancelled", False))
    if cancelled:
        box["ok"], box["why"] = False, "cancel kiya"
        if first:                                           # pehli quality roki => poora episode chhodo
            box["skip_ep"] = True
    if item in ep["items"]:
        ep["items"].remove(item)
    ep["first_done"] = True
    ep["results"].append((item["label"], box["ok"], box["why"]))
    if box["skip_ep"]:
        ep["closed"], ep["items"] = True, []
    if ep not in st["eps"]:
        _wipe(ep)
    elif not ep["closed"]:
        await _card(bot, ep)                                # yaad dilao: Done dabao
    elif not ep["items"]:
        await _finish_ep(bot, st, ep)


# ───────────────────────── add / cancel ─────────────────────────
async def _add_original(bot: Client, uid: int, ep: dict, media: Message):
    st = _state(uid)
    async with st["lock"]:                                  # ek saath bheji files ek-ek karke judें
        if ep["closed"] or ep not in st["eps"]:
            await media.reply("☝️ Ye episode ki list band ho chuki hai.")
            return
        uq = _uq(media)
        if uq == _uq(ep["fan"]) or any(i["uq"] == uq for i in ep["items"]):
            await media.reply("☝️ Ye file pehle se li ja chuki hai.")
            return
        ep["items"].append(_item(media))
        ep["last_add"] = time.time()
        if ep["card_task"] is not None:
            ep["card_task"].cancel()
        ep["card_task"] = asyncio.ensure_future(_card_later(bot, ep))   # 4 file = 1 card (flood se bachao)
    _save()
    _kick(bot, uid)


async def _cancel_all(uid: int):
    st = _U.pop(uid, None)
    if not st:
        _state(uid)                                         # khaali state => file se wapas load na ho
        _save()
        return
    job, task = st.get("job"), st.get("worker")
    eps, st["eps"] = st["eps"], []
    _state(uid)
    _save()
    if job is not None:
        try:
            await job.cancel()
        except Exception as e:  # noqa: BLE001
            LOGGER.warning(f"[Sync] job cancel: {e!r}")
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except BaseException:  # noqa: BLE001
            pass
    for ep in eps:
        _wipe(ep)


_HELP = ("🎙 <b>Fan Dub Sync</b>\n\n"
         "1️⃣ Fan-dub file pe reply: <code>/sync</code>\n"
         "2️⃣ Original ki <b>saari qualities ek saath</b> bhejo (sabse kam wali khud pehle chalegi)\n"
         "3️⃣ <b>✅ Done</b>\n"
         "4️⃣ Agle episode ke liye yahi dobara — sab line mein lagte jayenge\n\n"
         "<code>/sync settings</code> — Sirf Fan Dub / Original + Fan Dub pehle se set\n"
         "<code>/sync queue</code> — line dekho\n"
         "<code>/sync cancel</code> — sab band\n"
         "Optional: <code>/sync hindi</code>, <code>/sync +0.3</code>, <code>/sync 64k</code>")


@Client.on_message(filters.command("sync") & filters.private)
async def sync_cmd(bot: Client, message: Message):
    if not await check_chat(message, chat="Both"):
        return
    await AddUserToDatabase(bot, message)
    uid = message.from_user.id
    words = (message.text or "").lower().split()
    sub = words[1] if len(words) > 1 else ""

    if sub in ("cancel", "stop", "clear"):
        await _cancel_all(uid)
        await message.reply("❌ Sync band — line khaali kar di.")
        return
    if sub in ("settings", "setting", "set"):
        cur = await _get_mode(uid)
        await message.reply("⚙️ <b>/sync setting</b>\nHar episode mein kya chahiye?", parse_mode=ParseMode.HTML,
                            reply_markup=_settings_kb(cur))
        return

    back = await _restore(bot, uid)
    if back:
        await message.reply(f"♻️ Restart se pehle ke <b>{back}</b> episode wapas line mein laga diye.",
                            parse_mode=ParseMode.HTML)
        _kick(bot, uid)
    st = _state(uid)

    if sub in ("queue", "list", "status"):
        if not st["eps"]:
            await message.reply("📭 Line khaali hai.")
            return
        rows = []
        for n, e in enumerate(st["eps"]):
            got = ", ".join(i["label"] for i in e["items"]) or "—"
            state = "▶️ chal raha" if n == 0 and st["job"] else ("✏️ Done baaki" if not e["closed"] else "⏳")
            rows.append(f"{state} <b>{_ep_title(e)}</b> (bachi: {got})")
        await message.reply("📋 <b>Sync line</b>\n" + "\n".join(rows), parse_mode=ParseMode.HTML)
        _kick(bot, uid)
        return

    draft = _draft(st)
    if sub == "done":
        if draft:
            await _close(bot, uid, draft)
        else:
            await message.reply("Koi khuli list nahi hai.")
        return

    replied = message.reply_to_message
    if not _is_media_msg(replied):
        await message.reply(_HELP, parse_mode=ParseMode.HTML)
        return

    if draft and not draft["items"] and not draft["first_done"]:
        await _add_original(bot, uid, draft, replied)       # fan mil chuki thi => ye original hai
        return

    uq = _uq(replied)
    if draft:                                               # agla fan-dub galti se quality list mein gaya ho to nikaalo
        start = 0 if draft["first_done"] else 1
        draft["items"][start:] = [i for i in draft["items"][start:] if i["uq"] != uq]
        await _close(bot, uid, draft)
    if any(_uq(e["fan"]) == uq for e in st["eps"]):
        await message.reply("☝️ Ye fan-dub pehle se line mein hai.")
        return
    mode = await _get_mode(uid)
    ep = _new_ep(st, message.chat.id, replied, _parse_args(message.text or ""), None if mode == "ask" else mode)
    await _card(bot, ep)
    _save()
    _kick(bot, uid)


# Original file seedhe bhejne par (reply ke bina)
@Client.on_message(filters.private & (filters.video | filters.document | filters.audio), group=-7)
async def sync_original_input(bot: Client, message: Message):
    st = _U.get(message.from_user.id) if message.from_user else None
    draft = _draft(st) if st else None
    if not draft or not _is_media_msg(message):
        raise ContinuePropagation
    await _add_original(bot, message.from_user.id, draft, message)
    raise StopPropagation


@Client.on_callback_query(filters.regex(r"^sn[cq]:"))
async def sync_cb(bot: Client, cb: CallbackQuery):
    uid = cb.from_user.id
    parts = cb.data.split(":")
    if parts[0] == "snc":
        await cb.answer("Purana button hai — /sync se dobara shuru karo.", show_alert=True)
        return
    act = parts[1]
    if act == "set":
        await _set_mode(uid, parts[2])
        await cb.answer("Save ho gaya")
        try:
            await cb.message.edit_reply_markup(_settings_kb(parts[2]))
        except Exception:
            pass
        return
    st = _U.get(uid)
    ep = _find(st, int(parts[2])) if st else None
    if ep is None:
        await cb.answer("Ye episode ab line mein nahi hai.", show_alert=True)
        return
    if act == "mode":
        ep["mode"] = parts[3]
        if ep["sess"]:
            ep["sess"]["mode"] = parts[3]
        await cb.answer(_MODES[parts[3]])
        if ep["closed"]:
            try:
                await cb.message.edit_reply_markup(None)
            except Exception:
                pass
        else:
            await _card(bot, ep)
        _save()
        _kick(bot, uid)
    elif act == "done":
        await cb.answer("Done")
        await _close(bot, uid, ep)
    elif act == "drop":
        running = st["job"] if st["eps"] and st["eps"][0] is ep else None
        st["eps"].remove(ep)
        await cb.answer("Hata diya")
        if running is not None:
            await running.cancel()                          # worker khud saaf karega
        else:
            _wipe(ep)
        try:
            await cb.message.edit(f"✖️ Episode {_ep_title(ep)} hata diya.", parse_mode=ParseMode.HTML)
        except Exception:
            pass
        _save()
        _kick(bot, uid)
