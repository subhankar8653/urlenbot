"""
auto_monitor.py  v2
====================
RTI Channel Auto-Monitor System

Flow:
  1. Tum MONITOR_CHANNEL pe RTI ka post forward karte ho
     (e.g. "Episode 34-36 Added! https://rareanimes.buzz/...")
  2. Bot detect karta hai → URL + episode range nikalta hai
  3. Anime name match karta hai /add_anime list se
  4. Har episode ke liye — Quality Poller shuru:
       - Swift URL pe jaata hai, jo qualities available hain unhe download + upload
       - 360p mila → upload | 720p mila → upload | 1080p mila → upload
       - (Swift ki tarah ek saath — jo available hai woh)
       - 60s baad dobara check — jo quality abhi tak nahi aayi usse phir try karo
       - Max 30 min tak monitor karta rahega
       - 30 min baad jo missing raha → failure message
  5. Custom pic (existing custompic.py se auto-apply) + auto caption

Commands:
  /add_anime            → 4-step button-driven flow — channel, naam
                          (auto/manual), poster (auto/custom), audio
                          (ORG/FanDub) + quick interval/link. Anime +
                          monitor + update-post + schedule sab EK saath
                          set ho jaate hain.
  /cancel_add_anime     → Beech mein /add_anime cancel karo
  /list_anime           → Kya set hai dekho
  /del_anime [number]   → Remove karo
  /set_monitor          → Monitor channel set karo (forward reply ya ID)
  /monitor_status       → System health + bot access + received-updates check
  /monitor_debug on|off → Har monitor post ka verdict DM mein
  /check_post           → Forwarded post pe reply: dry-run verdict
  /monitor_blacklist    → Blacklist panel (alias /mbl) — jis post ke text mein blacklisted
                          word ho, wo post auto-upload NAHI hoti. Add / Remove buttons.
"""

import asyncio
import functools
import glob
import html
import logging
import os
import re
import shutil
import time

from pyrogram import Client, filters, StopPropagation, ContinuePropagation
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from pyrogram.enums import ParseMode

from .. import LOGGER, app, owner, sudo_users, download_dir, log
from ..utils import job_ctl
from ..utils.database.access_db import db
from ..utils.anime_api import fetch_anime_details
from ..utils.helper import check_chat
from ..utils import caption_style
from ..utils.community import get_community_tag

# ─────────────────────────────────────────────
#  Lazy imports (avoid circular on startup)
# ─────────────────────────────────────────────
def _get_rti_fns():
    from .rti_downloader import get_watchmult_link, get_argon_link, argon_to_swift
    return get_watchmult_link, get_argon_link, argon_to_swift

def _get_rti_latest_fn():
    from .rti_downloader import get_latest_episode
    return get_latest_episode

def _get_schedule_fn():
    from .schedule_notify import send_schedule_notification
    return send_schedule_notification

def _get_update_post_fns():
    from .update_channel import _get_post_map, _save_post_map
    return _get_post_map, _save_post_map

def _get_schedule_list_fns():
    from .schedule_notify import _get_schedule_list, _save_schedule_list
    return _get_schedule_list, _save_schedule_list

def _get_upload_control_fns():
    from .upload_control import (
        mark_active, unmark_active, should_stop,
        is_season_cancelled, is_episode_cancelled,
        consume_season_cancel, consume_episode_cancel,
    )
    return (mark_active, unmark_active, should_stop, is_season_cancelled,
            is_episode_cancelled, consume_season_cancel, consume_episode_cancel)

# ─────────────────────────────────────────────
#  Constants
# ─────────────────────────────────────────────
# Quality poll schedule (baki qualities — jaise 1080p — website pe aane ka intezaar):
#   Check #1 turant. Nahi mila to har agle check se PEHLE itna ruko (seconds):
#       15s → 20s → 30s            (3 jaldi-jaldi retries)
#       35s  × 15 checks
#       120s × 10 checks           (2 min)
#       300s ×  2 checks           (5 min)
#   Total = 1 + 30 = 31 checks (~40 min wait) → uske baad auto-cancel
#   (🔄 Re-check button dabane par turant extra check — yeh 31 checks mein nahi gina jaata)
POLL_WAITS = [15, 20, 30] + [35] * 15 + [120] * 10 + [300] * 2
POLL_TOTAL_ATTEMPTS = 1 + len(POLL_WAITS)

# Page pe episode ki row mili, par abhi sirf "Hindi Sub" / "Eng Sub" / koi aur language hai
# (Hindi DUB abhi website pe update nahi hua) => 30s ruko, dobara check karo, 5 baar.
# 5 baar ke baad bhi Hindi DUB nahi aaya => us episode ka process cancel.
SUB_WAIT_ATTEMPTS = 5
SUB_WAIT_SECS = 30

# Channel pe dikhne wale AutoMonitor card mein SIRF progress bar (download / upload).
# Source / link / scan / poll jaisi koi cheez nahi. Wait ke dauraan ek hi neutral line.
_WAIT_TXT = "⏳ Please wait..."
CARD_SHOW_COUNTDOWN = False      # True => wait ke dauraan "⏳ Next check: Ns" dikhega
TARGET_QUALITIES   = ["360p", "720p", "1080p"]   # inhe dhundna hai
_ALL_QUALITIES     = {"360p", "480p", "720p", "1080p"}

# ─────────────────────────────────────────────
#  DB Helpers — owner ke user doc mein store hota hai
# ─────────────────────────────────────────────
async def _owner_id() -> int | None:
    return owner[0] if owner else None


async def _get_anime_list() -> list:
    oid = await _owner_id()
    if not oid:
        return []
    user = await db._get_user(oid)
    return user.get('anime_monitor_list', [])


async def _save_anime_list(anime_list: list):
    oid = await _owner_id()
    if not oid:
        return
    await db.col.update_one({'id': oid}, {'$set': {'anime_monitor_list': anime_list}}, upsert=True)


DEFAULT_MONITOR_CHANNEL_ID = -1003950952828


async def _get_monitor_channel() -> int | None:
    """
    Monitor channel ID lo. Agar owner ne /set_monitor se kabhi apna
    channel set nahi kiya, toh DEFAULT_MONITOR_CHANNEL_ID use hota hai
    (pehle se hi ek channel monitor ke liye ready rehta hai).
    """
    oid = await _owner_id()
    if not oid:
        return DEFAULT_MONITOR_CHANNEL_ID
    user = await db._get_user(oid)
    val = user.get('monitor_channel_id')
    return int(val) if val else DEFAULT_MONITOR_CHANNEL_ID


async def _save_monitor_channel(channel_id: int):
    oid = await _owner_id()
    if not oid:
        return
    await db.col.update_one({'id': oid}, {'$set': {'monitor_channel_id': channel_id}}, upsert=True)


# ─────────────────────────────────────────────
#  AutoMonitor ON / OFF  (/automonitor on|off|status)
#  OFF hone par monitor channel mein link/post aaye to bot KUCH nahi karta
#  (na download, na upload, na progress card).  Default = ON (purana behaviour).
#  Direct File Channel (/set_direct) is switch se alag hai — woh hamesha chalta hai.
# ─────────────────────────────────────────────
_AM_CACHE = {"ts": 0.0, "val": True}


async def _am_enabled() -> bool:
    now = time.time()
    if now - _AM_CACHE["ts"] < 5:
        return _AM_CACHE["val"]
    oid = await _owner_id()
    val = True
    if oid:
        try:
            user = await db._get_user(oid)
            val = bool(user.get('auto_monitor_enabled', True))
        except Exception as e:
            LOGGER.warning(f"[AutoMonitor] enabled-flag read fail: {e!r}")
            return _AM_CACHE["val"]
    _AM_CACHE.update(ts=now, val=val)
    return val


async def _am_set_enabled(val: bool):
    oid = await _owner_id()
    if oid:
        await db.col.update_one({'id': oid}, {'$set': {'auto_monitor_enabled': bool(val)}}, upsert=True)
    _AM_CACHE.update(ts=time.time(), val=bool(val))


def _is_authorized(user_id: int) -> bool:
    return user_id in owner or user_id in sudo_users


# ─────────────────────────────────────────────
#  Monitor Blacklist — post ke text/caption mein blacklisted word mila
#  to wo post auto-upload NAHI hoti. Owner ke doc mein 'monitor_blacklist'.
#  (NOTE: /blacklist command pehle se caption-words ke liye hai (url_upload.py),
#   isliye yeh /monitor_blacklist (alias /mbl) hai.)
# ─────────────────────────────────────────────
MBL_MAX_WORDS = 200
MBL_MAX_LEN = 60


async def _get_monitor_blacklist() -> list:
    try:
        oid = await _owner_id()
        if not oid:
            return []
        user = await db._get_user(oid)
        words = user.get('monitor_blacklist', []) or []
        return [w for w in words if isinstance(w, str) and w.strip()]
    except Exception as e:
        LOGGER.warning(f"[AutoMonitor] blacklist load fail: {e}")
        return []


async def _save_monitor_blacklist(words: list):
    oid = await _owner_id()
    if not oid:
        return
    await db.col.update_one({'id': oid}, {'$set': {'monitor_blacklist': words}}, upsert=True)


def _blacklist_hit(text: str, words: list) -> str | None:
    """Post text mein koi blacklisted word mile to wahi word return karo (case-insensitive).
    Plain word: seedha substring ("multi" -> "Multi Audio" bhi pakad leta hai).
    Agar word mein space/dash jaisa symbol ho ("multi audio") to symbols ignore karke bhi match."""
    if not text or not words:
        return None
    low = text.lower()
    norm = _normalize(text)
    for w in words:
        wl = (w or "").strip().lower()
        if not wl:
            continue
        if wl in low:
            return w
        wn = _normalize(wl)
        if wn and wn != wl and wn in norm:
            return w
    return None


def _split_blacklist_input(raw: str) -> list:
    """'multi | dual audio, camrip' -> ['multi', 'dual audio', 'camrip']"""
    out = []
    for part in re.split(r'[|,\n]+', raw or ""):
        w = re.sub(r'\s+', ' ', part).strip()
        if w and w.lower() not in (x.lower() for x in out):
            out.append(w[:MBL_MAX_LEN])
    return out


# ─────────────────────────────────────────────
#  Text Parsing Helpers
# ─────────────────────────────────────────────
def _normalize(text: str) -> str:
    return re.sub(r'[^a-z0-9]', '', text.lower())


def _find_matching_anime(text: str, anime_list: list) -> dict | None:
    """Post text se anime dhundo (sabse lamba naam jeetta hai).
    Match sirf SHABD-SEEMA pe maana jaata hai — naam kisi shabd ke beech se shuru/khatam nahi hona chahiye.
    Pehle ye normal substring match tha, isliye chhota naam doosre shabd ke andar ghus jaata tha
    (jaise saved 'Ranma' ka 'Ranmaru no Kiseki' ki post pe match hoke galat channel mein upload).
    'Re:Zero' = 'ReZero' = 'Re Zero' (space/symbol ignore) pehle jaisa hi chalta hai."""
    toks = re.findall(r'[a-z0-9]+', (text or '').lower())
    concat, starts, ends, pos = "", set(), set(), 0
    for t in toks:
        starts.add(pos)
        pos += len(t)
        ends.add(pos)
        concat += t
    best, best_len = None, 0
    for entry in anime_list:
        name_norm = _normalize(entry.get('anime_name', ''))
        if not name_norm or len(name_norm) <= best_len:
            continue
        i = concat.find(name_norm)
        while i != -1:
            if i in starts and (i + len(name_norm)) in ends:
                best, best_len = entry, len(name_norm)
                break
            i = concat.find(name_norm, i + 1)
    return best


_MAX_EP_RANGE = 60      # ek post mein itne se zyada episodes ka range galat parse hai (jaise "Episode 5 - 1080p")


def _sane_range(a: int, b: int):
    """Range tabhi maano jab start<=end aur range chhota ho; warna sirf pehla episode."""
    if b < a or (b - a) >= _MAX_EP_RANGE:
        return a, a
    return a, b


def _extract_episodes(text: str) -> tuple[int, int] | None:
    # Pehle fix: "ep" ab sirf poora shabd (word boundary) — pehle "Step 2", "Deep 3" ko bhi episode maan leta tha.
    # Dusra fix: "Episode 5 - 1080p" / "Ep 5 – 720p" ab range (5-1080) nahi maana jaata (quality hai).
    # Teesra fix: ulta ya bahut bada range (jaise 5-1080) pe sirf pehla episode.
    _num2 = r'(\d+)(?!\d*\s?[pPkK]\b)'            # second number ke baad "p"/"k" ho to wo quality hai
    # "EPISODE 4-13 + ZIP PACK ADDED!" / "Episode 34-36" / "Ep 34 - 36" / "EP 34-36"
    m = re.search(r'\bepisodes?\s*(\d+)\s*[-\u2013]\s*' + _num2, text, re.IGNORECASE)
    if m:
        return _sane_range(int(m.group(1)), int(m.group(2)))
    # Ep/Episode + "to" ya dash range
    m = re.search(r'\bep(?:isode)?s?\.?\s*(\d+)\s*(?:[-\u2013]|\bto\b)\s*' + _num2, text, re.IGNORECASE)
    if m:
        return _sane_range(int(m.group(1)), int(m.group(2)))
    # Single "Episode 5" / "EP 2" / "ep 2" — pehla episode (Hindi ep pehle likhne ki convention:
    #  "EP 2 HINDI DUB + EP 4 HINDI SUB ADDED!" -> Ep 2)
    m = re.search(r'\bep(?:isode)?s?\.?\s*(\d+)', text, re.IGNORECASE)
    if m:
        ep = int(m.group(1))
        return ep, ep
    # "34-36 Added" / "34-36 + ZIP PACK ADDED"
    m = re.search(r'(\d+)\s*[-\u2013]\s*(\d+)[^\n]*added', text, re.IGNORECASE)
    if m:
        return _sane_range(int(m.group(1)), int(m.group(2)))
    return None


def _extract_url(text: str) -> str | None:
    m = re.search(r'https?://[^\s]+', text)
    return m.group(0) if m else None


# ─────────────────────────────────────────────
#  OLD Format — Language + Alt-Dub Guard
#  ─────────────────────────────────────────────
#  Yeh channel SIRF Hindi ke liye hai. Do cases mein OLD-format post
#  ko SKIP karna hai — chahe URL + episode number match ho jaaye:
#
#  1. Title mein koi specific non-Hindi language ka naam explicitly
#     likha ho (Tamil, Telugu, English, Malayalam, Kannada, Bengali,
#     Marathi, Punjabi, Gujarati, Urdu) AUR "Hindi" word kahin bhi
#     na ho.
#       "Episode 4 Tamil-Telugu Added!"          -> SKIP (Hindi nahi hai)
#       "Episode 4 Hindi-Tamil-Telugu Added!"    -> ALLOW (Hindi hai)
#       "Episode 4 Added!"                       -> ALLOW (koi language
#                                                    naam hi nahi, default
#                                                    Hindi maana jaata hai)
#
#  2. "Added!" ke turant baad ek "(...)" bracket ho jisme kuch likha ho
#     — yeh ek ALTERNATE/SECOND dub source ko batata hai
#     (e.g. "Episode 2 Added! (AnimeTimes DUB)"), jo already handle ho
#     chuke episode ka duplicate/alt release hota hai. Aise posts skip.
#
#  IMPORTANT: dono check sirf URL SE PEHLE wale "title" segment pe
#  lagte hain, poore text pe nahi — kyunki RTI ke URLs mein hamesha
#  "/hindi/...-hindi-dubbed-..." jaisa path hota hai (site ka apna
#  naming convention), jo warna har baar false-positive "Hindi mila"
#  de deta chahe title mein Hindi ka naam-o-nishaan na ho.
_NON_HINDI_LANG_RE = re.compile(
    r'\b(tamil|telugu|malayalam|kannada|bengali|marathi|punjabi|gujarati|urdu|english)\b',
    re.IGNORECASE
)
_HINDI_WORD_RE     = re.compile(r'\bhindi\b', re.IGNORECASE)
_ADDED_BRACKET_RE  = re.compile(r'added\s*!?\s*\(([^)]+)\)', re.IGNORECASE)


def _old_format_title_segment(text: str, url: str | None) -> str:
    """URL se pehle wala hissa nikaalo — language/bracket checks isi
    pe lagane hain, URL ke andar ke words (jaise '/hindi/') pe nahi."""
    if url:
        idx = text.find(url)
        if idx != -1:
            return text[:idx]
    return text


def _old_format_should_skip(text: str, url: str | None) -> str | None:
    """OLD-format post ko skip karne ki wajah return karta hai (logging
    ke liye), ya None agar post process karna theek hai."""
    title_seg = _old_format_title_segment(text, url)

    # ── Sirf non-Hindi language(s) named, Hindi kahin nahi ──
    if _NON_HINDI_LANG_RE.search(title_seg) and not _HINDI_WORD_RE.search(title_seg):
        return f"non-Hindi language post (no 'Hindi' in title): {title_seg.strip()[:80]}"

    # ── "Added! (kuch bhi)" — alt/second dub source ──
    m = _ADDED_BRACKET_RE.search(title_seg)
    if m:
        return f"alt-dub bracket detected ({m.group(1).strip()}): {title_seg.strip()[:80]}"

    return None


# ─────────────────────────────────────────────
#  Season intro + Border  (channel post decoration)
#  ─────────────────────────────────────────────
#  Season ke pehle episode (Ep 1) se pehle:
#     TMDB details post  →  border  →  season sticker
#  Har episode ki SAARI qualities upload hone ke baad:  border
#  Border (/border) aur season stickers (/season_sticker) wahi hain jo
#  /bot_upload use karta hai — set nahi hain to chupchap skip hota hai.
# ─────────────────────────────────────────────
def _season_hint_from_text(*texts) -> int | None:
    """Post/page title se season number nikalo (\"Season 2\", \"2nd Season\", \"S2\")."""
    for t in texts:
        if not t:
            continue
        m = (re.search(r'\bseason\s*0*(\d{1,2})\b', t, re.IGNORECASE)
             or re.search(r'\b(\d{1,2})(?:st|nd|rd|th)\s+season\b', t, re.IGNORECASE)
             or re.search(r'\bS0*(\d{1,2})(?:\s*E\d+)?\b', t))
        if m:
            try:
                n = int(m.group(1))
                if 0 < n < 50:
                    return n
            except ValueError:
                pass
    return None


async def _get_deco():
    """(border, season_stickers) — owner/sudo users mein se jis ne set kiya ho."""
    from .. import owner as _O, sudo_users as _S
    border, stickers = None, []
    seen = set()
    for uid in list(_O) + list(_S):
        if uid in seen:
            continue
        seen.add(uid)
        try:
            if border is None:
                border = await db.get_bot_border(uid)
            if not stickers:
                stickers = await db.get_season_stickers(uid) or []
        except Exception:
            continue
    return border, stickers


async def _send_deco_item(client: Client, chat_id: int, item: dict):
    if (item or {}).get("type") == "sticker":
        m = await client.send_sticker(chat_id, item["file_id"])
    else:
        m = await client.send_photo(chat_id, item["file_id"])
    job_ctl.track_msg(m)      # 🗑 Delete uploads ke liye
    return m


async def _send_border(client: Client, channel_id: int):
    try:
        border, _ = await _get_deco()
        if border:
            await _send_deco_item(client, channel_id, border)
    except Exception as e:
        LOGGER.error(f"[Deco] Border send failed: {e}")


async def _send_season_intro(client: Client, channel_id: int, anime_name: str, season: int):
    """TMDB details post → border → season sticker (is order mein)."""
    from ..utils.anime_api import fetch_season_post_info
    entry = {}
    try:
        from .update_channel import _get_post_map
        pm = await _get_post_map()
        entry = pm.get(anime_name.lower().strip()) or {}
        if not entry:
            nk = _normalize(anime_name)
            for k, v in pm.items():
                if _normalize(k) == nk:
                    entry = v
                    break
    except Exception:
        entry = {}

    info = None
    try:
        info = await fetch_season_post_info(anime_name, season)
    except Exception as e:
        LOGGER.warning(f"[Deco] season info fetch failed: {e}")
    info = info or {}

    name = entry.get("display_name") or info.get("title") or anime_name
    genres = entry.get("genres") or info.get("genres") or ""
    lines = [f"🎬 <b>{html.escape(name)}</b> — Season {season}", ""]
    if info.get("status"):
        lines.append(f"📡 <b>Status:</b> {html.escape(info['status'])}")
    if info.get("season_eps"):
        lines.append(f"🎞 <b>Episodes:</b> {info['season_eps']}")
    if info.get("year"):
        lines.append(f"📅 <b>Year:</b> {html.escape(str(info['year']))}")
    if info.get("rating"):
        lines.append(f"⭐ <b>Rating:</b> {info['rating']}/10")
    if genres:
        lines.append(f"🎭 <b>Genres:</b> {html.escape(genres)}")
    if entry.get("audio"):
        lines.append(f"🎙 <b>Audio:</b> {html.escape(entry['audio'])}")
    ov = (info.get("overview") or "").strip()
    if ov:
        if len(ov) > 380:
            ov = ov[:377].rstrip() + "..."
        lines += ["", f"📖 {html.escape(ov)}"]
    caption = "\n".join(lines)[:1000]

    image = entry.get("image") or info.get("image") or info.get("poster")
    try:
        if image:
            try:
                job_ctl.track_msg(await client.send_photo(channel_id, image, caption=caption, parse_mode=ParseMode.HTML))
            except Exception as e:
                LOGGER.warning(f"[Deco] details photo failed ({e}); text bhej raha hoon")
                job_ctl.track_msg(await client.send_message(channel_id, caption, parse_mode=ParseMode.HTML))
        else:
            job_ctl.track_msg(await client.send_message(channel_id, caption, parse_mode=ParseMode.HTML))
    except Exception as e:
        LOGGER.error(f"[Deco] details post failed: {e}")

    border, stickers = await _get_deco()
    if border:
        try:
            await _send_deco_item(client, channel_id, border)
        except Exception as e:
            LOGGER.error(f"[Deco] intro border failed: {e}")
    if 1 <= season <= len(stickers) and (stickers[season - 1] or {}).get("file_id"):
        try:
            await _send_deco_item(client, channel_id, stickers[season - 1])
        except Exception as e:
            LOGGER.error(f"[Deco] season sticker failed: {e}")
    else:
        LOGGER.info(f"[Deco] Season {season} ka sticker set nahi ({len(stickers)} saved) — skip")


# ─────────────────────────────────────────────
#  Core: AutoMonitor Swift Runner
#
#  Swift URL milne ke baad — bilkul /swift ki
#  tarah download + upload karo, channel pe
#  send karo, update_post trigger karo.
# ─────────────────────────────────────────────
def _ist_now() -> str:
    return time.strftime("%H:%M:%S", time.gmtime(time.time() + 19800))


_BAR_LINE_RE = re.compile(r"^.*\d+(?:\.\d+)?\s*%.*$", re.M)


def _bar_line(text: str) -> str:
    """Upload card text se sirf progress-bar wali line (bar + %) nikalo."""
    m = _BAR_LINE_RE.search(text or "")
    return m.group(0).strip() if m else ""


class _ChannelLive:
    """
    Jis channel pe file upload hogi, wahan ek live message: SIRF Download + Upload progress bar
    (aur kuch nahi). Kaam khatam / cancel hote hi message delete ho jaata hai.
    """
    def __init__(self, client, chat_id):
        self.client = client
        self.chat_id = chat_id
        self.msg = None
        self.last = ""
        self.dead = False          # bot channel mein post nahi kar sakta => chupchaap band

    async def update(self, text: str):
        if self.dead or not text or text == self.last:
            return
        try:
            if self.msg is None:
                self.msg = await self.client.send_message(
                    self.chat_id, text, disable_notification=True)
            else:
                await self.msg.edit(text)
            self.last = text
        except Exception as e:
            es = str(e)
            if "MESSAGE_NOT_MODIFIED" in es:
                self.last = text
            elif "FLOOD" in es.upper() or "wait of" in es:
                pass
            elif "MESSAGE_ID_INVALID" in es or "MESSAGE_DELETE" in es:
                self.msg = None
            else:
                LOGGER.warning(f"[AutoMonitor] channel live msg off ({self.chat_id}): {e}")
                self.dead = True

    async def clear(self):
        m, self.msg, self.last = self.msg, None, ""
        if m is not None:
            try:
                await m.delete()
            except Exception:
                pass


async def _episode_quality_poller(
    client: Client,
    log_message: Message,
    swift_url: str,
    episode_num: int,
    anime_name: str,
    channel_id: int,
    owner_id: int,
    matched_entry: dict = None,
    start_ep: int = None,
    end_ep: int = None,
    update_post_sent: list = None,
    update_post_mode: str = "auto",
    season_intro: list = None,
    season_hint: int = None,
    stats: dict = None,
    page_url: str = None,
    target_qualities: set = None,
    source=None,
    fb_page_url: str = None,
    only_qualities: set = None,
) -> bool:
    """Wrapper: card pe '🔄 Re-check' button lagata hai (poll chalte waqt), phir asli poller chalata hai."""
    _job = job_ctl.CURRENT.get()
    ev = asyncio.Event()
    _live = _ChannelLive(client, channel_id)      # destination channel pe live download/upload bar
    if _job is not None:
        _job.recheck_ev = ev
        _job.can_recheck = True       # markup() agli card-edit pe Cancel/Delete ke NICHE button laga dega
        _job.cleanups.append(_live.clear)
    try:
        return await _episode_quality_poller_impl(
            client, log_message, swift_url, episode_num, anime_name, channel_id, owner_id,
            matched_entry=matched_entry, start_ep=start_ep, end_ep=end_ep,
            update_post_sent=update_post_sent, update_post_mode=update_post_mode,
            season_intro=season_intro, season_hint=season_hint, stats=stats,
            page_url=page_url, target_qualities=target_qualities, _recheck_ev=ev, _live=_live,
            source=source, fb_page_url=fb_page_url, only_qualities=only_qualities,
        )
    finally:
        try:
            await _live.clear()
        except BaseException:
            pass
        if _job is not None:
            _job.can_recheck = False
            _job.recheck_ev = None


async def _retry_episode_poll(client, message, page_url, ep_num, anime_name, channel_id, owner_id,
                              matched, remaining_qs, start_ep, end_ep, update_post_sent,
                              season_hint, season_intro, community):
    """
    Timeout ke baad 🔄 Re-check dabane par: sirf BAKI qualities ke liye Swift URL dobara
    nikaalo aur naya poll-cycle chalao (jo upload ho chuka woh dobara nahi hota).
    """
    _jb = job_ctl.CURRENT.get()
    if _jb is not None:
        _jb.meta["community"] = community
        _jb.meta["anime"] = anime_name
        _chs = _jb.meta.setdefault("channels", [])
        if channel_id not in _chs:
            _chs.append(channel_id)
        _jb.header = f"📺 **Ep {ep_num}** • 🔄 Re-check"
        _jb.meta["rc_note"] = f"🔄 Re-check ho raha hai... ({_ist_now()} IST)"
    _ak = (channel_id, ep_num)
    if _ak in _ACTIVE_EPS:
        await job_ctl.stage_msg(message, f"♻️ Ep `{ep_num}` pe doosri run pehle se chal rahi hai — skip.")
        return False
    _ACTIVE_EPS.add(_ak)
    try:
        prep = await job_ctl.stage_msg(message, "🔄 Re-check: naya download link dhoondh raha hoon...")
        swift_url = None
        for _i in range(3):
            swift_url = await _get_swift_url_for_episode(page_url, ep_num, prep)
            if swift_url:
                break
            await asyncio.sleep(10)
        if not swift_url:
            await prep.edit(f"❌ Ep `{ep_num}` — abhi available nahi. Thodi der baad 🔄 Re-check dabao.")
            return False
        return await _episode_quality_poller(
            client, message, swift_url, ep_num, anime_name, channel_id, owner_id,
            matched_entry=matched, start_ep=start_ep, end_ep=end_ep,
            update_post_sent=update_post_sent, season_intro=season_intro,
            season_hint=season_hint, stats={}, page_url=page_url,
            target_qualities=set(remaining_qs),
        )
    finally:
        _ACTIVE_EPS.discard(_ak)


async def _episode_quality_poller_impl(
    client: Client,
    log_message: Message,
    swift_url: str,
    episode_num: int,
    anime_name: str,
    channel_id: int,
    owner_id: int,
    matched_entry: dict = None,
    start_ep: int = None,
    end_ep: int = None,
    update_post_sent: list = None,
    update_post_mode: str = "auto",
    season_intro: list = None,
    season_hint: int = None,
    stats: dict = None,
    page_url: str = None,
    target_qualities: set = None,
    _recheck_ev: asyncio.Event = None,
    _live: "_ChannelLive" = None,
    source=None,
    fb_page_url: str = None,
    only_qualities: set = None,
) -> bool:
    """
    only_qualities: /rti selector ki Quality row (360p/720p/1080p) — diya ho to SIRF wahi quality
                    download+upload hogi (baaki skip). None = purana behaviour (saari qualities).
    update_post_mode: "auto" (global /updatechannel toggle follow kare — /Rtic aur
                      auto-monitor), "force" (toggle ignore, hamesha bhejo — /rti
                      selector ka Update Post ON), "off" (kabhi na bhejo).
    Swift URL milne ke baad:
      - 1 Chrome session → teeno downloads parallel shuru
      - Jaise hi koi file complete ho → uska upload ready
      - 50% chain: 360p 50% hone ke baad hi 720p upload shuru,
                   720p 50% hone ke baad hi 1080p upload shuru
      - Sab kuch async — download aur upload overlap karte hain
    Returns True agar kam se kam 1 quality successfully upload hui, else False.
    """
    if matched_entry is None:
        matched_entry = {}

    from .swift_downloader import (
        _upload_one_file, _sort_by_size, _quality_from, QUALITY_ORDER
    )

    start_time = time.time()
    loop = asyncio.get_event_loop()

    # ── Delete old bot messages from channel ──
    async def _delete_old_bot_msgs(ch_id: int):
        try:
            from ..utils.old_msgs import purge_old_bot_msgs
            await purge_old_bot_msgs(client, ch_id)   # DB ids + channel scan (restart-proof)
        except Exception as _e:
            LOGGER.warning(f"[AutoMonitor] _delete_old_bot_msgs error: {_e}")

    # ── Bot Mode check ── (ProxyMsg banane se PEHLE karna zaroori hai,
    # warna _bot_mode_active use-before-assign error aata hai)
    _upload_mode    = await _get_upload_mode_for_owner()
    _bot_mode_active = (_upload_mode == 'bot_mode')
    _bot_post_mgr: _BotModePostManager | None = None
    if _bot_mode_active:
        _bot_post_mgr = _BotModePostManager(client, channel_id, anime_name, episode_num)
        LOGGER.info(f"[AutoMonitor] Ep {episode_num}: BOT MODE active")

    # ── ProxyMsg — upload target pe jaaye ──
    # file_mode: channel_id pe directly upload
    # bot_mode: log channel pe upload (taaki sent_msg.link mil sake for buttons)
    class _ProxyMsg:
        def __init__(self, original_msg, uid, upload_chat_id):
            self._msg = original_msg
            self.from_user = type('U', (), {'id': uid})()
            self.chat = type('C', (), {'id': upload_chat_id})()
            self.id = original_msg.id

        async def reply(self, *args, **kwargs):
            return await self._msg.reply(*args, **kwargs)

        async def reply_video(self, video, **kwargs):
            return await app.send_video(chat_id=self.chat.id, video=video, **kwargs)

        async def reply_document(self, document, **kwargs):
            return await app.send_document(chat_id=self.chat.id, document=document, **kwargs)

        async def reply_audio(self, audio, **kwargs):
            return await app.send_audio(chat_id=self.chat.id, audio=audio, **kwargs)

    # bot_mode: proxy_msg.chat.id = LOG_CHANNEL (file wahan upload hogi)
    # file_mode: proxy_msg.chat.id = channel_id (seedha channel pe)
    if _bot_mode_active:
        from .. import log as _LOG_CH
        proxy_msg = _ProxyMsg(log_message, owner_id, _LOG_CH)
    else:
        proxy_msg = _ProxyMsg(log_message, owner_id, channel_id)

    _job = job_ctl.CURRENT.get()
    if _job is not None:
        _job.meta["swift_link"] = swift_url      # 🔄 Re-check pe card pe sirf yeh link dikhta hai
        _job.meta["phase"] = "checking"
    status_msg = await job_ctl.stage_msg(log_message, _WAIT_TXT)

    mark_active, unmark_active, should_stop, _, _, _, _ = _get_upload_control_fns()
    mark_active(anime_name, episode_num, status_msg)
    if _job is not None:
        async def _unmark_on_cancel(_a=anime_name, _e=episode_num):
            try:
                unmark_active(_a, _e)
            except Exception:
                pass
        _job.cleanups.append(_unmark_on_cancel)

    async def _mark_cancelled():
        try:
            await status_msg.edit(
                f"🛑 **Cancelled!** | Ep `{episode_num}`\n\n"
                f"User ne is episode ka process rok diya."
            )
        except Exception:
            pass
        LOGGER.info(f"[AutoMonitor] Ep {episode_num} '{anime_name}': cancelled by user.")

    # ──────────────────────────────────────────────────────
    #  Direct Poll Mode — Chrome attempt skip, seedha scrape
    # ──────────────────────────────────────────────────────
    from .swift_downloader import (
        _scrape_and_download, _upload_one_file, _sort_by_size, _quality_from, QUALITY_ORDER
    )

    # Poll schedule module-level constants se aata hai (POLL_* upar dekho):
    #   15 × 45s (⚡ Fast) → 10 × 120s (🐢 Slow) → nahi mila to auto-cancel
    TARGET_QUALITIES_SET = (set(target_qualities) if target_qualities
                            else set(getattr(source, "qualities", None) or TARGET_QUALITIES))
    if only_qualities:      # user ne ek quality chuni (jaise sirf 360p) — baaki sab ignore
        TARGET_QUALITIES_SET = {str(q).lower() for q in only_qualities}

    remaining = set(TARGET_QUALITIES_SET)
    poll_start = time.time()
    poll_attempt = 0            # sirf AUTO checks (max POLL_TOTAL_ATTEMPTS)
    manual_polls = 0            # 🔄 Re-check button se hue extra checks (limit mein nahi gine jaate)
    woke_manual = False
    _old_msgs_deleted_poll = False
    _is_retry_job = target_qualities is not None     # timeout ke baad Re-check wala naya job

    def _qline() -> str:
        _ord = {"360p": 0, "480p": 1, "720p": 2, "1080p": 3}
        return " • ".join(
            f"{'✅' if q not in remaining else '⏳'} {q}"
            for q in sorted(TARGET_QUALITIES_SET, key=lambda x: _ord.get(x, 9)))

    def _chk() -> str:
        _m = f" +{manual_polls}🔄" if manual_polls else ""
        return f"🔎 Check {max(poll_attempt, 1)}/{POLL_TOTAL_ATTEMPTS}{_m} • {_qline()}"

    def _set_meta(**kw):
        if _job is not None:
            _job.meta.update(kw)

    def _rc(text: str):
        """Re-check ka note (card pe) — sirf tab jab re-check chal raha ho."""
        if _job is not None:
            _job.meta["rc_note"] = text
            _job.touch(force=True)

    async def _wait_next(deadline: float, tag: str) -> bool:
        """Agle check tak intezaar (countdown ke saath). True = 🔄 Re-check button dabaya gaya.
        Deadline POLL START se naapi jaati hai — isliye upload mein jitna time laga woh
        intezaar se kat jaata hai (pehle upload ke BAAD poora interval aur sona padta tha)."""
        while True:
            if should_stop(anime_name, episode_num):
                return False            # loop ke top pe cancel handle hoga
            if _recheck_ev is not None and _recheck_ev.is_set():
                _recheck_ev.clear()
                return True
            left = deadline - time.time()
            if left <= 0:
                return False
            _set_meta(phase="waiting")
            try:
                await status_msg.edit(
                    f"{_qline()}\n"
                    f"⏳ Agla check **{int(left)}s** mein • check {poll_attempt}/{POLL_TOTAL_ATTEMPTS} ho chuka\n"
                    f"🔄 Abhi check karna ho to neeche Re-check dabao"
                )
            except Exception:
                pass
            if _recheck_ev is None:
                await asyncio.sleep(min(left, 10))
                continue
            try:
                await asyncio.wait_for(_recheck_ev.wait(), timeout=min(left, 10))
            except asyncio.TimeoutError:
                pass

    while remaining:
        if should_stop(anime_name, episode_num):
            await _mark_cancelled()
            unmark_active(anime_name, episode_num)
            return False

        _is_manual = woke_manual
        if woke_manual:
            manual_polls += 1
        else:
            poll_attempt += 1
            if poll_attempt > POLL_TOTAL_ATTEMPTS:
                break               # saare auto checks ho gaye — ab auto-cancel
        woke_manual = False

        # Is check ke baad (agar kuch baaki raha) agla check kitni der mein: POLL_WAITS[k-1]
        #   check1→15s, check2→20s, check3→30s, check4..18→35s, check19..28→120s, check29..30→300s
        interval = POLL_WAITS[min(max(poll_attempt, 1) - 1, len(POLL_WAITS) - 1)]
        poll_began = time.time()
        _next_tag = f"({poll_attempt}/{POLL_TOTAL_ATTEMPTS})"

        _set_meta(phase="checking")
        if _is_manual or _is_retry_job:
            _rc(f"🔄 Re-check chal raha hai... ({_ist_now()} IST)")
        try:
            await status_msg.edit(f"{_chk()}\n🔎 Qualities dhoondh raha hoon...")
        except Exception:
            pass

        poll_session_id = f"monitor_ep{episode_num}_poll{poll_attempt}_{int(time.time())}"
        poll_dl_dir = os.path.join(download_dir, poll_session_id)
        os.makedirs(poll_dl_dir, exist_ok=True)

        # Jo qualities pehle upload ho chuki hain unhe dobara download nahi karna (time bachta hai)
        _poll_prog = {"phase": "scan", "dls": {}, "skip_q": (_ALL_QUALITIES - remaining), "done_q": set()}
        if _job is not None:
            _job.dirs.add(poll_dl_dir)
            _poll_prog["cancel"] = _job.cancel_ev
            _poll_prog["job"] = _job
            _job.progresses.append(_poll_prog)
        # ══════════ PIPELINE (bilkul /rti jaisa): file download hote hi UPLOAD shuru ══════════
        # Pehle: _scrape_and_download poori tarah (saari qualities) khatam hone ke baad hi upload
        # shuru hota tha => 1080p ka wait karte karte 360p bhi atka rehta tha ("bahut der stuck").
        # Ab: har file jaise hi ready ho, turant upload; uploader client download ke SAATH connect.
        from .swift_downloader import (
            _preconnect_uploaders, _close_uploaders, _OrderedGate, _new_status as _ns,
            _PARALLEL_UPLOAD, _prewarm_all_custompics, _drop_pre_task,
        )
        import threading as _thr

        class _OrEvent:
            """Job cancel YA is episode ka local cancel — dono pe scrape thread ruk jaye."""
            def __init__(self, *evs):
                self._evs = [e for e in evs if e is not None]

            def is_set(self):
                return any(e.is_set() for e in self._evs)

        _local_cancel = _thr.Event()
        _poll_prog["cancel"] = _OrEvent(_job.cancel_ev if _job is not None else None, _local_cancel)

        file_q: asyncio.Queue = asyncio.Queue()

        def _on_file(path, _q):                      # download thread se aata hai
            loop.call_soon_threadsafe(file_q.put_nowait, (path, _q))

        _use_gate = bool(_PARALLEL_UPLOAD and not _bot_mode_active)
        _poll_ucs: list = []
        _pre_task = None
        asyncio.ensure_future(_prewarm_all_custompics(proxy_msg.from_user.id))
        if _use_gate:
            _pre_task = asyncio.ensure_future(_preconnect_uploaders(proxy_msg.from_user.id, 3))
            if _job is not None:
                _job.cleanups.append(functools.partial(_drop_pre_task, _pre_task))

        if source is None:
            scrape_fut = loop.run_in_executor(
                None, functools.partial(
                    _scrape_and_download, swift_url, poll_dl_dir, None, None,
                    fast=True, progress=_poll_prog, on_file=_on_file,
                )
            )
        else:
            # Alag source (ADH monitor): source(dl_dir, on_file, prog, remaining) -> {"files": [...], "error": ...}
            # prog["cancel"] = job/episode cancel, prog["done_q"] = jo qualities channel mein pehle se hain,
            # prog["live_txt"] = channel pe dikhne wali download line.
            scrape_fut = job_ctl.track_task(asyncio.ensure_future(
                source(poll_dl_dir, _on_file, _poll_prog, set(remaining))))

        # Download ka live status (pehle sirf "scan ho raha hai" dikhta tha => stuck jaisa lagta tha)
        _live_txt = {"dl": ""}            # destination channel ke liye download bar
        _poll_prog["live_txt"] = _live_txt
        _live_ups: dict = {}              # quality -> upload slot (uska bar channel pe dikhega)

        def _tmx() -> str:        # scan ka time-breakdown (⏱) — kahan kitna waqt gaya
            _t = _poll_prog.get("timing_txt")
            return f"\n⏱ {_t}" if _t else ""

        async def _dl_status_updater():
            # Card pe SIRF download progress bar (source / link / scan kuch nahi)
            from ..utils.display_progress import _make_bar, humanbytes, TimeFormatter
            _t0 = time.time()
            _lb, _lt = 0, _t0
            while True:
                await asyncio.sleep(2)
                try:
                    dls = list(_poll_prog.get("dls", {}).values())
                    if not dls:
                        if _live_txt["dl"]:      # download ho chuka — channel pe 100% bar rehne do
                            _live_txt["dl"] = f"⬇️ **Downloading**\n`{_make_bar(100)}` **100.0%**"
                            continue
                        await status_msg.edit(
                            f"{_chk()}\n🔎 {_poll_prog.get('step') or 'Qualities scan ho rahi hain...'}\n"
                            f"⏱ {int(time.time() - _t0)}s")
                        continue
                    live, fin, total = 0, 0, 0
                    for d in dls:
                        try:
                            live += int(d.get_dl_size())
                            if d.isFinished():
                                fin += 1
                        except Exception:
                            pass
                        try:
                            total += int(d.get_final_filesize() or 0)
                        except Exception:
                            pass
                    now = time.time()
                    spd = max(live - _lb, 0) / max(now - _lt, 0.001)
                    _lb, _lt = live, now
                    if total > 0:
                        pct = min(live * 100 / total, 100.0)
                        eta = (total - live) / spd if spd > 0 else 0
                        _live_txt["dl"] = f"⬇️ **Downloading**\n`{_make_bar(pct)}` **{pct:.1f}%**"
                        await status_msg.edit(
                            f"{_chk()}{_tmx()}\n"
                            f"⬇️ **Downloading**\n"
                            f"`{_make_bar(pct)}` **{pct:.1f}%**\n"
                            f"📦 `{humanbytes(live)}` / `{humanbytes(total)}`\n"
                            f"🚀 `{humanbytes(spd)}/s` • ⏳ `{TimeFormatter(eta) if spd > 0 else '...'}`"
                        )
                    else:
                        _live_txt["dl"] = "⬇️ **Downloading**"
                        await status_msg.edit(
                            f"{_chk()}{_tmx()}\n"
                            f"⬇️ **Downloading**\n"
                            f"📦 `{humanbytes(live)}` • 🚀 `{humanbytes(spd)}/s`"
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass

        up_tasks: dict = {}                 # path -> upload task
        started_q: set = set()              # jin qualities ka upload shuru ho chuka
        _claimed: dict = {}                 # quality -> season  (episode_guard in-flight claim)
        _st = {"gate": None, "prepared": False, "dup": None, "prev_half": None}
        _prep_lock = asyncio.Lock()
        _dup_lock = asyncio.Lock()

        async def _dup_check(q, fp):
            """(season, is_duplicate) — channel mein ye season-episode-quality pehle se hai?"""
            async with _dup_lock:
                try:
                    from ..utils import episode_guard as _eg
                    from ..utils.auto_caption import extract_anime_info as _eai_g
                    if _st["dup"] is None:
                        _gs = None
                        try:
                            _, _gs, _ = _eai_g(os.path.basename(fp), {})
                        except Exception:
                            _gs = None
                        _gs = _gs or 1
                        _wanted = sorted(set(remaining) | {q})
                        _pres, _noq, _ = await _eg.present_qualities(
                            client, channel_id, owner_id, _gs, episode_num, _wanted)
                        _all = _noq or _eg.is_complete(channel_id, _gs, episode_num)   # Direct channel ne poora kar diya
                        _st["dup"] = (_gs, set(_wanted) if _all else set(_pres))
                    _gs, _dups = _st["dup"]
                    return _gs, (q in _dups)
                except Exception as _ge:
                    LOGGER.warning(f"[AutoMonitor] dup-guard error (upload chalne diya): {_ge!r}")
                    return 1, False

        async def _prepare(first_fp):
            """Pehli file aane par ek baar: uploader client, gate, purane msgs delete, season intro."""
            nonlocal _old_msgs_deleted_poll
            async with _prep_lock:
                if _st["prepared"]:
                    return
                _st["prepared"] = True
                if _pre_task is not None:
                    try:
                        _poll_ucs.extend(
                            u for u in await asyncio.wait_for(asyncio.shield(_pre_task), timeout=45) if u)
                    except Exception as _pe:
                        LOGGER.warning(f"[AutoMonitor] preconnect wait failed: {_pe!r}")
                    if _job is not None and _poll_ucs:
                        _job.cleanups.append(functools.partial(_close_uploaders, _poll_ucs))
                _dups = (_st["dup"][1] if _st["dup"] else set())
                _exp = [q_ for q_ in (_poll_prog.get("expected") or []) if q_ in remaining and q_ not in _dups]
                if _use_gate and len(_exp) > 1:
                    _st["gate"] = _OrderedGate(_exp)
                    LOGGER.info(f"[AutoMonitor] Pipeline upload ON, expected={_exp}")
                if not _old_msgs_deleted_poll:
                    _old_msgs_deleted_poll = True
                    await _delete_old_bot_msgs(channel_id)
                # Season ka pehla episode: details post → border → season sticker (ek baar)
                if (season_intro is not None and not season_intro[0]
                        and start_ep == 1 and episode_num == 1):
                    season_intro[0] = True
                    try:
                        from ..utils.auto_caption import extract_anime_info as _eai_s
                        _sn = None
                        try:
                            _, _sn, _ = _eai_s(os.path.basename(first_fp), {})
                        except Exception:
                            _sn = None
                        try:
                            _sn = int(_sn) if _sn else None
                        except (TypeError, ValueError):
                            _sn = None
                        _sn = _sn or season_hint or 1
                        from ..utils import episode_guard as _egi      # RTI + ADH dono se ek hi baar
                        if _egi.once(("season_intro", channel_id, _sn)):
                            await _send_season_intro(client, channel_id, anime_name, _sn)
                    except Exception as _ie:
                        LOGGER.error(f"[Deco] season intro error: {_ie}")

        async def _upload_task(filepath, q, half_ev, prev_half):
            gate = _st["gate"]
            if gate is not None:
                gate.ensure(q)
            elif prev_half is not None:
                try:   # gate nahi (bot mode / single): pichhli file 50% ho tab shuru (purana stagger)
                    await asyncio.wait_for(prev_half.wait(), timeout=40 * 60)
                except asyncio.TimeoutError:
                    pass
            try:
                um = await _ns(log_message, f"📤 **Uploading `{q}`** — Ep `{episode_num}`...", q)
            except Exception:
                um = status_msg
            _live_ups[q] = um
            success, sent_msg, quality = False, None, q
            try:
                success, sent_msg, quality = await _upload_one_file(
                    client, proxy_msg, um, filepath, poll_dl_dir, encode=False,
                    on_half=half_ev,
                    skip_forward=_bot_mode_active,
                    gate=gate,
                    uploader_client=(_poll_ucs[0] if (gate is not None and _poll_ucs) else None),
                    brand_tracks=(source is not None),
                )
            finally:
                _live_ups.pop(q, None)
                half_ev.set()
                if gate is not None:
                    gate.done(q)
                try:   # in-flight claim chhodo (record_upload ke baad registry sambhal leti hai)
                    from ..utils import episode_guard as _egrel
                    if q in _claimed:
                        _egrel.release(channel_id, _claimed.pop(q), episode_num, q)
                except Exception:
                    pass
            try:
                from ..utils.display_progress import finish_progress_msg as _fpm
                await _fpm(um)          # late progress-edit roko + delete (FloodWait retry) — bar atka nahi rahega
            except Exception:
                pass
            if success and sent_msg is not None:
                try:   # 🗑 Delete button ke liye: channel pe jo post hua uska hisaab
                    if getattr(getattr(sent_msg, "chat", None), "id", None) == channel_id:
                        job_ctl.track_msg(sent_msg)
                except Exception:
                    pass
                try:   # duplicate guard: abhi upload hua, cache/registry mein daalo
                    from ..utils import episode_guard as _egr
                    from ..utils.auto_caption import extract_anime_info as _eai_r
                    _rs = None
                    try:
                        _, _rs, _ = _eai_r(os.path.basename(filepath), {})
                    except Exception:
                        _rs = None
                    _egr.record_upload(channel_id, _rs or 1, episode_num, quality)
                except Exception:
                    pass
                if stats is not None:
                    stats["uploaded"] = stats.get("uploaded", 0) + 1
                try:                                   # daily limit counter (/daily_limit)
                    from . import upload_controls as _uctl
                    await _uctl.add_uploaded(1)
                except Exception:
                    pass
            if success and sent_msg and quality in ("360p", "480p"):
                is_first_ep = (start_ep is not None and episode_num == start_ep)
                already_sent = (update_post_sent is not None and update_post_sent[0])
                if is_first_ep and not already_sent:
                    try:   # RTI + ADH dono monitor ek hi episode pe chalein to update post ek hi baar jaye
                        from ..utils import episode_guard as _egu
                        if not _egu.once(("update_post", channel_id, episode_num, end_ep or episode_num)):
                            already_sent = True
                            if update_post_sent is not None:
                                update_post_sent[0] = True
                    except Exception:
                        pass
                if is_first_ep and not already_sent:
                    try:
                        from .update_channel import send_update_post
                        from ..utils.auto_caption import extract_anime_info as _eai
                        _season = None
                        try:
                            _, _season, _ = _eai(os.path.basename(filepath), {})
                        except Exception:
                            pass
                        _ep_end = end_ep if end_ep else episode_num
                        if update_post_mode != "off":
                            _ups = await send_update_post(
                                client, anime_name=anime_name, season=_season,
                                episode_start=episode_num, episode_end=_ep_end,
                                force=(update_post_mode == "force"),
                            )
                            for _p in (_ups or []):      # 🗑 Delete button: update post bhi delete ho
                                try:
                                    job_ctl.track_id(_p["channel_id"], _p["message_id"])
                                except Exception:
                                    pass
                        if update_post_sent is not None:
                            update_post_sent[0] = True
                    except Exception as _ue:
                        LOGGER.error(f"[AutoMonitor] Update post error: {_ue}")
            if success and sent_msg and _bot_mode_active and _bot_post_mgr:
                try:
                    _deep_link = await _get_suhani_bot_link(sent_msg)
                    if _deep_link:
                        _bm_season = None
                        _bm_lang = None
                        if quality == "360p":
                            try:
                                from ..utils.auto_caption import extract_anime_info as _eai2, detect_language_from_filename as _dlf
                                _, _bm_season, _ = _eai2(os.path.basename(filepath), {})
                                _langs = _dlf(os.path.basename(filepath))
                                _bm_lang = " + ".join(_langs) if _langs else "Hindi"
                            except Exception:
                                pass
                        await _bot_post_mgr.add_quality(quality, _deep_link, season=_bm_season, language=_bm_lang)
                        if _bot_post_mgr.post_msg_id:
                            job_ctl.track_id(channel_id, _bot_post_mgr.post_msg_id)
                    else:
                        LOGGER.warning(f"[BotMode] No link for {quality}")
                except Exception as _bme:
                    LOGGER.error(f"[BotMode] add_quality error: {_bme}")
            return success, sent_msg, quality

        async def _start(path):
            if _poll_prog.get("original_only") and path not in up_tasks and not started_q:
                # Page pe sirf Original hai: yahi ek file poora episode hai — baki qualities ka intezaar nahi
                from .swift_downloader import _label_original
                if os.path.isfile(path):
                    path = _label_original(path)
                    _oq = _quality_from(os.path.basename(path))
                    TARGET_QUALITIES_SET.clear()
                    TARGET_QUALITIES_SET.add(_oq)
                    remaining.clear()
                    remaining.add(_oq)
            q = _quality_from(os.path.basename(path))
            if path in up_tasks or q in started_q:
                return          # same quality dobara nahi (upload ke baad rename se naya naam aata hai)
            if q not in remaining:
                try:
                    if os.path.isfile(path):
                        os.remove(path)
                except Exception:
                    pass
                return
            # FIX: kachra file (error page / adhoori, <1MB) kabhi upload na ho — quality remaining rahegi, agla check dobara try karega
            try:
                if os.path.isfile(path) and os.path.getsize(path) < 1024 * 1024:
                    LOGGER.warning(f"[AutoMonitor] {os.path.basename(path)} sirf {os.path.getsize(path)} bytes — video nahi, upload skip")
                    os.remove(path)
                    return
            except Exception:
                pass
            # FIX (ORDER): 360p -> 720p -> 1080p. Agar koi LOW target quality abhi bhi baaki hai (upload nahi hui) aur
            # is page par abhi aayi hi nahi (jaise 720p ka link der se lagta hai), to ooncha quality (1080p) abhi nahi.
            # File hata do (quality 'remaining' mein rehti hai) — agle check mein 720p ke saath aayegi aur gate order se bhejega.
            # Aakhri attempt par rok nahi (720p kabhi na aaye to 1080p phir bhi jaaye).
            try:
                _qo = QUALITY_ORDER if isinstance(QUALITY_ORDER, dict) else {k: i for i, k in enumerate(QUALITY_ORDER)}
                _exp_now = set(_poll_prog.get("expected") or [])
                _lower_wait = [lq for lq in TARGET_QUALITIES
                               if _qo.get(lq, 99) < _qo.get(q, 99)
                               and lq in remaining and lq not in started_q
                               and lq not in _exp_now
                               and lq not in ((_st["dup"][1]) if _st.get("dup") else set())]
                if _lower_wait and not _is_manual and not _is_retry_job and 0 < poll_attempt < POLL_TOTAL_ATTEMPTS:
                    LOGGER.info(f"[AutoMonitor] ⏳ {q} ruka — {','.join(_lower_wait)} abhi page par nahi aayi "
                                f"(order 360→720→1080), agle check mein")
                    try:
                        if os.path.isfile(path):
                            os.remove(path)
                    except Exception:
                        pass
                    return
            except Exception as _oe:
                LOGGER.warning(f"[AutoMonitor] order-hold check error (ignore): {_oe!r}")
            _gs, _is_dup = await _dup_check(q, path)
            if not _is_dup:
                try:
                    from ..utils import episode_guard as _egc
                    if _egc.claim(channel_id, _gs, episode_num, q):
                        _claimed[q] = _gs
                    else:
                        _is_dup = True      # Direct channel (ya koi aur) isi quality ko abhi upload kar raha hai
                except Exception:
                    pass
            if _is_dup:
                remaining.discard(q)
                started_q.add(q)
                try:
                    os.remove(path)
                except Exception:
                    pass
                if stats is not None:
                    stats.setdefault("dups", set()).add(q)
                if _st["gate"] is not None:
                    _st["gate"].done(q)
                LOGGER.info(f"[AutoMonitor] ⏭️ S{_gs:02d}E{episode_num:02d} {q} channel mein pehle se — skip")
                try:
                    await status_msg.edit(
                        f"🎌 **AutoMonitor** | Ep `{episode_num}`\n\n"
                        f"⏭️ Channel mein pehle se hai (S{_gs:02d}): `{q}` — skip"
                    )
                except Exception:
                    pass
                return
            started_q.add(q)
            await _prepare(path)
            _half = asyncio.Event()
            _prev = _st["prev_half"]
            _st["prev_half"] = _half
            LOGGER.info(f"[AutoMonitor] ▶ upload start (download baaki ho sakta hai): {os.path.basename(path)}")
            up_tasks[path] = job_ctl.track_task(asyncio.ensure_future(_upload_task(path, q, _half, _prev)))

        async def _chan_live_loop():
            """Destination channel pe sirf download + upload bar (har ~5s)."""
            _empty = 0
            while True:
                await asyncio.sleep(3)
                try:
                    parts = []
                    if _live_txt["dl"]:
                        parts.append(_live_txt["dl"])
                    for _lq, _lum in sorted(_live_ups.items()):
                        _bl = _bar_line(getattr(_lum, "text", "") or "")
                        if _bl:
                            parts.append(f"📤 **Uploading {_lq}**\n{_bl}")
                    if parts:
                        _empty = 0
                        await _live.update("\n\n".join(parts))
                    else:
                        _empty += 1
                        if _empty >= 2:
                            await _live.clear()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass

        async def _cl_stop():
            _cl_task.cancel()
            try:
                await _cl_task
            except BaseException:
                pass
            _live_txt["dl"] = ""
            _live_ups.clear()
            await _live.clear()

        _dl_upd = asyncio.ensure_future(_dl_status_updater() if source is None else asyncio.sleep(0))
        _cl_task = asyncio.ensure_future(_chan_live_loop() if _live is not None else asyncio.sleep(0))
        if _job is not None:
            _job.tasks.add(_dl_upd)
            _job.tasks.add(_cl_task)
        poll_result = {"files": [], "error": None}
        _cancelled_mid = False

        # ══════════ MIRROR FALLBACK: Swift pe 1080p nahi (360p/720p aa gaye) ══════════
        # RTI page ke Mega / HubCloud / WatchNow / DLBeta mein se jo sabse tez ho usse 1080p download
        # (fail pe agla server — rti_fallback.py). Download khatam hote hi normal upload pipeline mein.
        _fb_page = fb_page_url or page_url
        _fb_on = False
        _fb_qs: tuple = ()
        if _fb_page and source is None and episode_num:
            try:
                from . import rti_fallback as _rtifb
                if _rtifb.enabled():
                    _fb_qs = tuple(_rtifb.fallback_qualities())
                    _fb_on = True
            except Exception as _fe:
                LOGGER.warning(f"[AutoMonitor] rti_fallback load fail: {_fe!r}")
        fb_tasks: dict = {}               # quality -> asyncio task

        def _fb_missing_on_swift() -> list:
            """Fallback-qualities jo abhi baaki hain aur Swift page ke links mein nahi hain."""
            if not _fb_on or _poll_prog.get("original_only"):
                return []
            want = [q for q in _fb_qs if q in remaining and q not in started_q and q not in fb_tasks]
            if not want:
                return []
            exp = _poll_prog.get("expected")
            if exp:                                   # Swift page live — uske links jo hain wahi
                return [q for q in want if q not in exp]
            if scrape_fut.done():
                try:
                    _r = scrape_fut.result() or {}
                except BaseException:
                    return []
                if _r.get("nothing_new"):             # sirf already-uploaded mile => baaki Swift pe hai hi nahi
                    return want
                if _r.get("files") or _r.get("qualities"):
                    return [q for q in want if q not in (_r.get("qualities") or [])]
            return []

        async def _fb_run(_q: str):
            try:
                _fp = await _rtifb.fetch_missing(
                    _fb_page, episode_num, _q, poll_dl_dir, prog=_poll_prog,
                    note=lambda t: LOGGER.info(f"[AutoMonitor] Ep {episode_num} {t}"))
            except asyncio.CancelledError:
                raise
            except Exception as _fe2:
                LOGGER.error(f"[AutoMonitor] mirror fallback {_q} error: {_fe2!r}")
                return None
            if _fp and not should_stop(anime_name, episode_num):
                await _start(_fp)
            return _fp

        def _fb_kick():
            for _q in _fb_missing_on_swift():
                LOGGER.info(f"[AutoMonitor] Ep {episode_num}: {_q} Swift pe nahi — mirror fallback shuru")
                fb_tasks[_q] = job_ctl.track_task(asyncio.ensure_future(_fb_run(_q)))

        def _fb_pending() -> bool:
            return any(not t.done() for t in fb_tasks.values())

        try:
            # pump: jaise-jaise files ready hon, upload start karo
            _getter = None
            while True:
                if should_stop(anime_name, episode_num):
                    _cancelled_mid = True
                    _local_cancel.set()
                    break
                _fb_kick()
                if _getter is None:
                    _getter = asyncio.ensure_future(file_q.get())
                # nayi file / scrape khatam / mirror fallback khatam — jo pehle ho, turant jaag jao
                _ws = {_getter}
                if not scrape_fut.done():
                    _ws.add(scrape_fut)
                _ws.update(t for t in fb_tasks.values() if not t.done())
                await asyncio.wait(_ws, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
                if _getter.done():
                    _path, _qq = _getter.result()
                    _getter = None
                    await _start(_path)
                    continue
                if scrape_fut.done():
                    _fb_kick()
                    if _fb_pending():
                        continue
                    _getter.cancel()
                    break
            if _getter is not None and not _getter.done():
                _getter.cancel()
            for _t in fb_tasks.values():          # cancel/exit pe fallback download bhi rokna
                if not _t.done():
                    _t.cancel()
            try:
                poll_result = await scrape_fut
            except Exception as e:
                LOGGER.error(f"[AutoMonitor] Poll Ep {episode_num} attempt {poll_attempt} error: {e}")
                poll_result = {"files": [], "error": str(e)}
        finally:
            _dl_upd.cancel()
            try:
                await _dl_upd
            except BaseException:
                pass
            if _live_txt["dl"]:   # upload ke dauraan channel pe download ka 100% bar bhi dikhe
                from ..utils.display_progress import _make_bar as _mb_f
                _live_txt["dl"] = f"⬇️ **Downloading**\n`{_mb_f(100)}` **100.0%**"

        if _cancelled_mid:
            await _cl_stop()
            for _t in up_tasks.values():
                _t.cancel()
            await asyncio.gather(*up_tasks.values(), return_exceptions=True)
            await _close_uploaders(_poll_ucs)
            if _pre_task is not None and not _poll_ucs:
                await _drop_pre_task(_pre_task)
            shutil.rmtree(poll_dl_dir, ignore_errors=True)
            await _mark_cancelled()
            unmark_active(anime_name, episode_num)
            return False

        # Jo file callback se miss ho gayi (safety) — ab start karo
        for _f in _sort_by_size(poll_result.get("files", []) or []):
            await _start(_f)

        # Source ne bataya: ye qualities channel mein pehle se hain (RTI/ADH/Direct ne daal di) — complete maano
        for _dq in list(_poll_prog.get("done_q") or ()):
            if _dq in remaining:
                remaining.discard(_dq)
                started_q.add(_dq)
                if stats is not None:
                    stats.setdefault("dups", set()).add(_dq)

        # Jo quality kabhi aayi hi nahi (download fail) — uske peeche wale na atkein
        _g = _st["gate"]
        if _g is not None:
            for _q_ in list(_g._order):
                if _q_ not in started_q:
                    _g.done(_q_)

        if not up_tasks:
            await _cl_stop()
            if _pre_task is not None and not _poll_ucs:
                await _drop_pre_task(_pre_task)
            shutil.rmtree(poll_dl_dir, ignore_errors=True)
            if _is_manual or _is_retry_job:
                _rc(f"ℹ️ Re-check ({_ist_now()} IST): abhi kuch naya nahi mila • {_qline()}")
            if remaining and poll_attempt < POLL_TOTAL_ATTEMPTS:
                woke_manual = await _wait_next(poll_began + interval, _next_tag)
            continue

        try:
            await status_msg.edit("")      # stage line saaf — ab sirf upload progress bars dikhenge
        except Exception:
            pass

        poll_results = await asyncio.gather(*up_tasks.values(), return_exceptions=True)
        await _cl_stop()

        try:
            await _close_uploaders(_poll_ucs)
        except Exception:
            pass

        for r in poll_results:
            if isinstance(r, Exception):
                LOGGER.error(f"[AutoMonitor] Upload task exception: {r!r}")
                continue
            success, sent_msg, quality = r
            if success:
                remaining.discard(quality)

        shutil.rmtree(poll_dl_dir, ignore_errors=True)
        if _is_manual or _is_retry_job:
            _rc(f"✅ Re-check pura ({_ist_now()} IST) • {_qline()}")

        if remaining and poll_attempt < POLL_TOTAL_ATTEMPTS:
            woke_manual = await _wait_next(poll_began + interval, _next_tag)

    # Poll loop khatam
    poll_elapsed = int((time.time() - poll_start) / 60)
    uploaded_qualities = sorted(
        TARGET_QUALITIES_SET - remaining,
        key=lambda q: ["360p", "480p", "720p", "1080p"].index(q) if q in ["360p", "480p", "720p", "1080p"] else 99
    )

    if not remaining:
        try:
            await status_msg.edit(
                f"🎉 **Complete!** | Ep `{episode_num}`\n\n"
                f"✅ Uploaded: `{' → '.join(uploaded_qualities)}`\n"
                f"⏱️ Time: `{poll_elapsed}m`"
                + (f"\n⏭️ Pehle se channel mein tha: `{' | '.join(sorted(stats['dups']))}`"
                   if stats and stats.get("dups") else "")
            )
        except Exception:
            pass
    else:
        missing_str = ' | '.join(sorted(remaining))
        # ── AUTO-CANCEL: POLL_TOTAL_ATTEMPTS checks ke baad bhi nahi mili ──
        _can_retry = False
        _jb_t = job_ctl.CURRENT.get()
        if _jb_t is not None and page_url:
            try:   # 🔄 Re-check button baad mein bhi kaam kare (sirf baaki qualities ke liye)
                _jb_t.recheck_items.append(functools.partial(
                    _retry_episode_poll, client, log_message, page_url, episode_num, anime_name,
                    channel_id, owner_id, matched_entry, set(remaining), start_ep, end_ep,
                    update_post_sent, season_hint, season_intro, (_jb_t.meta or {}).get("community", ""),
                ))
                job_ctl.register_recheck(_jb_t)
                _can_retry = True
            except Exception as _re:
                LOGGER.warning(f"[AutoMonitor] recheck register failed: {_re!r}")
        try:
            await status_msg.edit(
                f"🛑 **Auto-cancelled (timeout)!** | Ep `{episode_num}`\n\n"
                f"❌ `{POLL_TOTAL_ATTEMPTS}` checks (~{poll_elapsed}m) ke baad bhi nahi mili: `{missing_str}`\n"
                f"✅ Jo mili: `{' | '.join(uploaded_qualities) or '—'}`\n\n"
                + ("Thodi der baad neeche 🔄 Re-check dabao." if _can_retry
                   else "Baad mein dobara check karna.")
            )
        except Exception:
            pass

    LOGGER.info(f"[AutoMonitor] Ep {episode_num}: done in {poll_elapsed}m — {uploaded_qualities}")
    unmark_active(anime_name, episode_num)
    _real_up = (stats.get("uploaded", 0) > 0) if stats is not None else bool(uploaded_qualities)

    # ── FIX: Update post sirf 360p/480p upload hone par jaata tha. 360p fail ya pehle se channel mein
    #    (dup-skip) ho aur 720p/1080p upload ho jaye to update post kabhi nahi jaata tha.
    #    Ab episode khatam hone par agar abhi tak nahi gaya (aur kuch upload hua) to yahan bhej do.
    try:
        if (_real_up and update_post_mode != "off" and update_post_sent is not None
                and not update_post_sent[0] and start_ep is not None and episode_num == start_ep):
            update_post_sent[0] = True
            from ..utils import episode_guard as _egu2
            if _egu2.once(("update_post", channel_id, episode_num, end_ep or episode_num)):
                from .update_channel import send_update_post
                _ups2 = await send_update_post(
                    client, anime_name=anime_name, season=season_hint,
                    episode_start=episode_num, episode_end=(end_ep if end_ep else episode_num),
                    force=(update_post_mode == "force"),
                )
                for _p2 in (_ups2 or []):
                    try:
                        job_ctl.track_id(_p2["channel_id"], _p2["message_id"])
                    except Exception:
                        pass
                LOGGER.info(f"[AutoMonitor] Ep {episode_num}: update post (fallback — 360p se nahi gaya tha) bhej diya")
    except Exception as _ufe:
        LOGGER.error(f"[AutoMonitor] Update post fallback error: {_ufe}")

    if _real_up and target_qualities is None:
        # Episode ki saari qualities ke baad border line (duplicate-skip pe nahi)
        # (Re-check run mein border dobara nahi — pehle hi ja chuka hota hai)
        from ..utils import episode_guard as _egb      # RTI + ADH dono source se ek hi border
        if _egb.once(("border", channel_id, episode_num)):
            await _send_border(client, channel_id)
    return len(uploaded_qualities) > 0


# ─────────────────────────────────────────────
#  Bot Mode Helpers
# ─────────────────────────────────────────────

async def _get_upload_mode_for_owner() -> str:
    """
    Kisi bhi owner/sudo user ne 'bot_mode' set kiya hai to wahi use karo.
    (owner[0] use karna unreliable hai — kyunki OWNER_ID multiple ids
    ho sakta hai aur set() order guarantee nahi karta)
    """
    try:
        from .upload_mode_plugin import get_upload_mode
        from .. import owner as _OWNERS, sudo_users as _SUDOS
        for _uid in list(_OWNERS) + list(_SUDOS):
            try:
                _mode = await get_upload_mode(_uid)
                if _mode == 'bot_mode':
                    return 'bot_mode'
            except Exception:
                continue
        return 'file_mode'
    except Exception:
        return 'file_mode'



async def _get_suhani_bot_link(log_channel_msg, timeout: int = 30) -> str | None:
    """
    Log channel pe upload ke baad dusra bot 'Link Ready!' message bhejta hai
    — wo message hamesha uploaded video ke turant baad (msg_id + 1) hota hai,
    aur 1-3 second ke andar ban jaata hai.
    Us message se https://t.me/Get_Suhani_bot?start=... URL uthao.

    log_channel_msg = woh message jo log channel pe upload hua (sent_msg)
    timeout = kitne seconds tak wait karo (default 30s)
    """
    if not log_channel_msg:
        return None

    import re as _re
    from .. import log as _LOG_CHANNEL_ID

    target_id = log_channel_msg.id + 1
    LOGGER.info(f"[BotMode] Polling for Link Ready at msg_id={target_id}")

    start_time = asyncio.get_event_loop().time()

    while asyncio.get_event_loop().time() - start_time < timeout:
        try:
            # target_id aur uske aas-paas ke 2-3 messages bhi check karo
            # (agar koi extra message beech mein aa jaye)
            for tid in (target_id, target_id + 1, target_id + 2):
                try:
                    msgs = await app.get_messages(_LOG_CHANNEL_ID, tid)
                    if not msgs:
                        continue
                    msg_list = msgs if isinstance(msgs, list) else [msgs]
                    for m in msg_list:
                        if not m or not m.text:
                            continue
                        text = m.text or ""
                        if "t.me/Get_Suhani_bot" in text:
                            match = _re.search(r'https://t\.me/Get_Suhani_bot\?start=\S+', text)
                            if match:
                                url = match.group(0).strip()
                                LOGGER.info(f"[BotMode] ✅ Link Ready found at msg_id={tid}: {url[:60]}")
                                return url
                except Exception:
                    pass
        except Exception as _e:
            LOGGER.warning(f"[BotMode] poll error: {_e}")

        await asyncio.sleep(1.5)

    LOGGER.warning(f"[BotMode] ⏰ Link Ready timeout ({timeout}s) for msg_id={target_id}")
    return None





class _BotModePostManager:
    """
    Ek episode ke liye channel pe ek post manage karo.
    Pehli quality → nayi post. Agle quality → same post edit.

    Progressive flow (360p → 720p → 1080p):
      - 360p upload:  [➲ 360p] [⏳ 720p uploading...]  [⏳ 1080p uploading...]
      - 720p upload:  [➲ 360p] [➲ 720p]               [⏳ 1080p uploading...]
      - 1080p upload: [➲ 360p] [➲ 720p]               [➲ 1080p]
    """

    # Sirf ye 3 qualities is bot mein upload hoti hain
    UPLOAD_QUALITIES = ["360p", "720p", "1080p"]
    # Full order (agar kabhi 480p bhi aaye to sahi jagah pe aaye)
    QUALITY_ORDER    = ["360p", "480p", "720p", "1080p"]

    def __init__(self, client, channel_id: int, anime_name: str, episode_num: int):
        self.client      = client
        self.channel_id  = channel_id
        self.anime_name  = anime_name
        self.episode_num = episode_num
        self.season_num: int | None = None    # add_quality(season=...) se set hoga
        self.language_str: str = "Hindi"      # add_quality(language=...) se set hoga
        self.post_msg_id: int | None = None
        self._buttons: dict[str, str] = {}    # quality → deep_link_url (ready ones)
        self._lock       = asyncio.Lock()
        self._genres_cache: str | None = None  # lazy, ek baar lookup karke cache

    # ── Caption ──────────────────────────────────────────────────────────
    async def _lookup_genres(self) -> str:
        if self._genres_cache is not None:
            return self._genres_cache
        self._genres_cache = await caption_style.lookup_genres(self.anime_name)
        return self._genres_cache

    async def _build_caption(self) -> str:
        """GLOBAL /caption_style setting yahan bhi lagti hai — pehle yeh
        hamesha hardcoded plain caption banata tha, isliye auto-monitor
        (auto upload) posts pe style kabhi nahi lagta tha, chahe /caption_style
        se koi bhi style apply ki gayi ho. Ab EpisodePostManager
        (bot_upload_engine.py) jaisa hi engine use karta hai."""
        s = f"{self.season_num:02d}" if self.season_num else "01"
        e = f"{self.episode_num:02d}" if self.episode_num else "??"
        lang = self.language_str or "Hindi"
        default_caption = f"<b>➲ Season {s} Episode {e} {lang}</b>"

        style_id = caption_style.get_current_style_id()
        if style_id == caption_style.DEFAULT_STYLE_ID:
            return default_caption

        quality_list = [q for q in self.UPLOAD_QUALITIES if q in self._buttons]
        quality_str = ", ".join(quality_list) if quality_list else "—"
        genres = await self._lookup_genres()
        try:
            main_channel = await get_community_tag(all_names=True)
        except Exception:
            main_channel = "@SBANIME"

        data = {
            "anime_name": self.anime_name,
            "season": self.season_num or 1,
            "episode": self.episode_num or 0,
            "quality": quality_str,
            "audio": lang,
            "genres": genres,
            "main_channel": main_channel,
        }
        try:
            return caption_style.render_caption_html(style_id, data)
        except Exception as ex:
            LOGGER.warning(f"[BotMode] Styled caption failed, falling back to default: {ex}")
            return default_caption

    # ── Keyboard ─────────────────────────────────────────────────────────
    def _build_keyboard(self) -> InlineKeyboardMarkup | None:
        """
        Ready qualities → url button (➲ 360p)
        Pending qualities → callback popup button (⏳ 720p uploading...)
        Pending = upload nahi hua abhi tak (not in self._buttons)
        """
        _Q_EMOJI = {"360p": "🟢", "480p": "🔵", "720p": "🟡", "1080p": "🔴"}
        row = []
        for q in self.QUALITY_ORDER:
            if q not in self.UPLOAD_QUALITIES:
                continue  # 480p skip

            if q in self._buttons:
                # Ready button
                em = _Q_EMOJI.get(q, "🔵")
                row.append(InlineKeyboardButton(
                    text=f"{em} {q}",
                    url=self._buttons[q],
                ))
            else:
                if self.post_msg_id is not None or self._buttons:
                    row.append(InlineKeyboardButton(
                        text=f"⏳ {q} uploading...",
                        callback_data=f"bm_pending_{q}",
                    ))

        return InlineKeyboardMarkup([row]) if row else None

    # ── Add quality ───────────────────────────────────────────────────────
    async def add_quality(self, quality: str, deep_link_url: str, season: int | None = None, language: str | None = None):
        """Quality ka button add/update karo — pehli baar post banao, baad mein edit."""
        async with self._lock:
            if season is not None:
                self.season_num = season
            if language is not None:
                self.language_str = language

            self._buttons[quality] = deep_link_url
            keyboard = self._build_keyboard()
            caption  = await self._build_caption()

            if self.post_msg_id is None:
                # Pehli quality — nayi post banao
                # Pending buttons bhi add karo (baaki jo abhi nahi aayi)
                # _build_keyboard already handles it via post_msg_id check
                # But first post mein post_msg_id=None, so pending won't show yet
                # → manually build with pending for first post
                first_keyboard = self._build_first_keyboard()
                try:
                    sent = await self.client.send_message(
                        chat_id=self.channel_id,
                        text=caption,
                        reply_markup=first_keyboard,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                    self.post_msg_id = sent.id
                    LOGGER.info(
                        f"[BotMode] Post created — {self.anime_name} Ep {self.episode_num} "
                        f"msg_id={sent.id} quality={quality}"
                    )
                except Exception as e:
                    LOGGER.error(f"[BotMode] Post create error: {e}")
            else:
                # Existing post edit karo
                try:
                    await self.client.edit_message_text(
                        chat_id=self.channel_id,
                        message_id=self.post_msg_id,
                        text=caption,
                        reply_markup=keyboard,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                    LOGGER.info(
                        f"[BotMode] Post edited — {self.anime_name} Ep {self.episode_num} "
                        f"msg_id={self.post_msg_id} added={quality}"
                    )
                except Exception as e:
                    LOGGER.error(f"[BotMode] Post edit error: {e}")

    def _build_first_keyboard(self) -> InlineKeyboardMarkup | None:
        """
        Pehli quality ke baad keyboard — ready + saari pending (higher) qualities.
        """
        _Q_EMOJI = {"360p": "🟢", "480p": "🔵", "720p": "🟡", "1080p": "🔴"}
        row = []
        for q in self.QUALITY_ORDER:
            if q not in self.UPLOAD_QUALITIES:
                continue
            if q in self._buttons:
                em = _Q_EMOJI.get(q, "🔵")
                row.append(InlineKeyboardButton(
                    text=f"{em} {q}",
                    url=self._buttons[q],
                ))
            else:
                row.append(InlineKeyboardButton(
                    text=f"⏳ {q} uploading...",
                    callback_data=f"bm_pending_{q}",
                ))
        return InlineKeyboardMarkup([row]) if row else None


async def _forward_to_anime_channel(client: Client, sent_msg, channel_id: int, anime_name: str):
    """Upload hua message anime ke channel pe forward karo."""
    if not channel_id or not sent_msg:
        return
    try:
        await client.copy_message(
            chat_id=channel_id,
            from_chat_id=sent_msg.chat.id,
            message_id=sent_msg.id,
        )
        LOGGER.info(f"[AutoMonitor] Forwarded to channel {channel_id} for {anime_name}")
    except Exception as e:
        LOGGER.error(f"[AutoMonitor] Forward to channel failed: {e}")


# ─────────────────────────────────────────────
#  Episode ko RTI se Swift URL tak le jaao
# ─────────────────────────────────────────────
async def _get_swift_url_for_episode(page_url: str, episode_num: int, status_msg,
                                     wmq_link: str = None, label: str = None,
                                     info: dict = None) -> str | None:
    """info (optional dict) mein status aata hai: ok | wrong_audio | no_link | no_episode | error
    + info["audios"] (page pe kaunse audio labels mile, jaise ['sub'])."""
    get_watchmult_link, get_argon_link, argon_to_swift = _get_rti_fns()
    loop = asyncio.get_event_loop()

    if not wmq_link:
        try:
            await status_msg.edit(f"{label}\n🔎 Episode page se download button dhoondh raha hoon..."
                                  if label else _WAIT_TXT)
        except Exception:
            pass

        # STRICT check: sirf Hindi DUB. "Hindi Sub" / "Eng Sub" / dusri language => link nahi.
        from .rti_downloader import get_watchmult_link_checked
        _chk = await job_ctl.run_in_thread(get_watchmult_link_checked, page_url, episode_num)
        if info is not None:
            info["status"] = _chk.get("status")
            info["audios"] = _chk.get("audios") or []
        wmq_link = _chk.get("link")
        if not wmq_link:
            return None

    try:
        await status_msg.edit(f"{label}\n🌐 Player page se download link nikal raha hoon (10-30s)..."
                              if label else _WAIT_TXT)
    except Exception:
        pass

    argon_link = await job_ctl.run_in_thread(get_argon_link, wmq_link)
    if not argon_link:
        return None

    return argon_to_swift(argon_link)


# ─────────────────────────────────────────────
#  NEW Format Detection — Title/Genre/Audio/Dub template
#  ─────────────────────────────────────────────
#  RTI ne recently ek naya post template shuru kiya hai jahan
#  plain URL text mein nahi hota — balki pehle row ke inline
#  button (Download & Watch) mein hota hai. Structure kuch aisi:
#
#     🔥 Episode 3 Added!
#     ━━━━━━━━━━━━━━━━━━━━━━
#     🎬 Title: Mob Psycho 100 – Season 3
#     🗣 Genre: Action, Comedy, ...
#     🔊 Audio: Hindi | Tamil | Telugu
#     🎙 Dub By: Muse India
#     ━━━━━━━━━━━━━━━━━━━━━━
#
#  Ya tree-style:
#     ├ 📌 Episode 19-21 Added!
#     ├ 🎬 Title: Captain Tsubasa – Season 2
#     ├ 🗣 Genre: Sports, Drama, School, Shounen
#     ├ 🔊 Audio: Hindi
#     ├ 🎙 Dub By: Anime Times
#
#  Purana format (plain "Episode X-Y Added! <url>") bilkul
#  waisa hi chalta rahega — yeh sirf ek NAYA extra detection
#  path hai, purane wale ko kuch nahi hua.
#
#  Sirf HINDI audio wale posts process karne hain — agar
#  "Audio:" line mein Hindi nahi hai (sirf Tamil/Telugu/etc)
#  toh us post ko skip kar do.
# ─────────────────────────────────────────────
#  FIX (Sept 3): Pehle yeh regex episode number ke turant baad literal
#  "added" maangta tha — isliye "Episode 9 Added!" wale posts detect ho
#  jaate the, lekin "Episode 9 Hindi DUB Fixed + ZIP Repacked!" jaise
#  posts (jahan "added" word hi nahi hota, ya kahin aur hota hai) miss ho
#  jaate the. Ab sirf "Episode <num>[-<num>]" match karta hai, chaahe
#  uske baad "Added!" ho, "Fixed + ZIP Repacked!" ho, ya kuch bhi.
_NEW_FMT_EP_RE    = re.compile(r'episode\s*(\d+)(?:\s*[-\u2013]\s*(\d+))?', re.IGNORECASE)
_NEW_FMT_TITLE_RE = re.compile(r'title\s*:\s*(.+)', re.IGNORECASE)
_NEW_FMT_AUDIO_RE = re.compile(r'audio\s*:\s*(.+)', re.IGNORECASE)
#  Dub vs Sub detection — RTI ke posts mein "🎙 Dub By: ..." line hoti
#  hai dubbed releases ke liye, aur "Sub By: ..." (ya similar) subbed
#  releases ke liye. Hindi SUB/subbed posts skip karne hain, sirf Hindi
#  DUB wale process karne hain.
_NEW_FMT_DUBBY_RE = re.compile(r'\bdub\s*by\s*:', re.IGNORECASE)
_NEW_FMT_SUBBY_RE = re.compile(r'\bsub\s*by\s*:', re.IGNORECASE)


def _extract_new_format_url(message: Message) -> str | None:
    """Post ke inline keyboard se pehla valid URL button nikalo
    (usually pehli row ka 'Download & Watch' button)."""
    markup = message.reply_markup
    if not markup or not getattr(markup, 'inline_keyboard', None):
        return None
    for row in markup.inline_keyboard:
        for btn in row:
            btn_url = getattr(btn, 'url', None)
            if btn_url and btn_url.startswith('http'):
                return btn_url
    return None


def _extract_new_format_info(message: Message, text: str) -> tuple[str, tuple[int, int], str] | None:
    """
    Naya Title/Genre/Audio/Dub template detect + parse karo.
    Returns (url, (start_ep, end_ep), match_text) ya None agar
    format match nahi hua / Hindi audio nahi hai / button nahi mila.
    """
    title_m = _NEW_FMT_TITLE_RE.search(text)
    audio_m = _NEW_FMT_AUDIO_RE.search(text)
    ep_m    = _NEW_FMT_EP_RE.search(text)

    if not (title_m and audio_m and ep_m):
        return None

    # ── Sirf Hindi audio wale posts ──
    audio_line = audio_m.group(1)
    if 'hindi' not in audio_line.lower():
        LOGGER.info(f"[AutoMonitor] NEW-format post skip (no Hindi audio): {audio_line.strip()[:60]}")
        return None

    # ── Sirf Hindi DUB wale posts — Sub/Subbed skip karo ──
    # "Sub By:" line mile aur "Dub By:" na mile → yeh ek subbed release
    # hai, isse process nahi karna. Agar "Dub By:" line mil jaaye (jyada
    # reliable signal) toh dub hi maano, chahe kahin "sub" word bhi ho
    # (e.g. "subscribe", "ZIP Repacked" mein nahi hota but future-proofing).
    if _NEW_FMT_SUBBY_RE.search(text) and not _NEW_FMT_DUBBY_RE.search(text):
        LOGGER.info(f"[AutoMonitor] NEW-format post skip (Sub, not Dub): {text[:80]}")
        return None

    # ── URL button se nikalo (text mein URL nahi hota is format mein) ──
    url = _extract_new_format_url(message)
    if not url:
        LOGGER.info("[AutoMonitor] NEW-format post skip (no URL button found)")
        return None

    start_ep = int(ep_m.group(1))
    end_ep   = int(ep_m.group(2)) if ep_m.group(2) else start_ep

    # Matching ke liye sirf Title line use karo — Genre/Dub By text
    # mein galti se koi dusra registered anime name match na ho jaaye
    match_text = title_m.group(1).strip()

    return url, (start_ep, end_ep), match_text


# ─────────────────────────────────────────────
#  Monitor Diagnostics (v3)
#  ─────────────────────────────────────────────
#  Pehle handler har problem pe chupchaap `return` kar deta tha, isliye
#  pata hi nahi chalta tha ki post detect kyun nahi hui. Ab har post ka
#  poora verdict owner ko DM aata hai (kya mila, kya nahi, kyun, fix kya
#  hai) + monitor channel set karne ke buttons.
# ─────────────────────────────────────────────
import difflib
import traceback

_seen_channels: dict = {}        # chat_id -> {title, ts, count, preview}
_processed_posts: dict = {}      # (chat_id, msg_id) -> ts   (duplicate guard)
_last_foreign_notice: dict = {}  # chat_id -> ts             (DM throttle)
_EPISODE_HINT_RE = re.compile(r'\bep(?:isode)?s?\b\s*\d|title\s*:', re.IGNORECASE)


def _fwd_chat(msg):
    """Forwarded message ka source chat — pyrofork ke purane/naye dono attrs."""
    if not msg:
        return None
    c = getattr(msg, 'forward_from_chat', None)
    if c:
        return c
    fo = getattr(msg, 'forward_origin', None)
    return getattr(fo, 'chat', None) if fo else None


async def _get_notify_mode() -> bool:
    """True = HAR post ka verdict bhejo. False = sirf episode-jaise posts ka."""
    oid = await _owner_id()
    if not oid:
        return False
    user = await db._get_user(oid)
    return bool(user.get('monitor_debug_all', False))


async def _get_notify_level() -> str:
    """'off' (DEFAULT: koi DM nahi) | 'fail' (sirf detect-FAIL ka DM) | 'all' (success bhi)."""
    oid = await _owner_id()
    if not oid:
        return 'off'
    user = await db._get_user(oid)
    lvl = user.get('monitor_notify_level', 'off')
    return lvl if lvl in ('fail', 'all', 'off') else 'off'


async def _notify_owner(client: Client, text: str, buttons=None):
    markup = InlineKeyboardMarkup(buttons) if buttons else None
    for uid in list(owner):
        try:
            await client.send_message(
                uid, text, parse_mode=ParseMode.HTML,
                reply_markup=markup, disable_web_page_preview=True,
            )
        except Exception as e:
            LOGGER.warning(f"[AutoMonitor] owner DM fail ({uid}): {e}")


async def _bot_access_line(client: Client, chat_id: int, need_post: bool = True) -> str:
    """Bot us channel mein hai? admin hai? post kar sakta hai?"""
    try:
        me = await client.get_chat_member(chat_id, "me")
        status = str(getattr(me.status, 'name', me.status)).upper()
        if status == "OWNER":
            return "✅ Bot channel ka OWNER hai"
        if status != "ADMINISTRATOR":
            return (f"❌ Bot is channel mein <b>{status}</b> hai, <b>ADMIN nahi</b> — "
                    f"Telegram admin ke bina channel posts bot ko bhejta hi nahi!")
        priv = getattr(me, 'privileges', None)
        can_post = getattr(priv, 'can_post_messages', None) if priv else None
        if need_post and can_post is False:
            return "⚠️ Bot admin hai par <b>Post Messages</b> permission OFF hai"
        return "✅ Bot admin hai (post permission OK)"
    except Exception as e:
        return (f"❌ Bot is channel ko access nahi kar pa raha "
                f"(<code>{_esc(str(e)[:90])}</code>) — bot ko channel mein <b>admin</b> banao")


def _collect_urls(message: Message, text: str) -> tuple[str | None, str | None]:
    """(text_url, button_url). text_url = plain text ya hidden hyperlink."""
    text_url = _extract_url(text)
    if not text_url:
        ents = (message.entities or message.caption_entities or [])
        for e in ents:
            u = getattr(e, 'url', None)
            if u and u.startswith('http'):
                text_url = u
                break
    return text_url, _extract_new_format_url(message)


def _fuzzy_candidates(text: str, anime_list: list, n: int = 3) -> list:
    t = _normalize(text)
    scored = []
    for e in anime_list:
        nm = _normalize(e.get('anime_name', ''))
        if not nm:
            continue
        r = difflib.SequenceMatcher(None, nm, t[:max(len(nm) * 2, 40)]).find_longest_match(0, len(nm), 0, min(len(t), max(len(nm) * 2, 40)))
        scored.append((r.size / len(nm), e.get('anime_name', '')))
    scored.sort(reverse=True)
    return [f"{nm} ({int(sc * 100)}%)" for sc, nm in scored[:n] if sc >= 0.4]


async def _analyze_post(message: Message, text: str, anime_list: list) -> dict:
    """
    Post ko parse karke verdict banao. Koi side-effect nahi.
    Returns dict: ok, fmt, url, eps, match_text, matched, checks[], reason, fix
    """
    res = {'ok': False, 'fmt': None, 'url': None, 'eps': None, 'match_text': text,
           'matched': None, 'checks': [], 'reason': None, 'fix': None}
    ck = res['checks']

    if not text.strip():
        res['reason'] = "Post mein text/caption nahi hai (sirf media)."
        res['fix'] = "RTI post ke saath caption hona chahiye."
        return res

    # ── Blacklist: post text mein blacklisted word ho to seedha skip ──
    _bl_hit = _blacklist_hit(text, await _get_monitor_blacklist())
    if _bl_hit:
        ck.append(("🚫", f"Blacklist word mila: {_bl_hit}"))
        res['blacklisted'] = _bl_hit
        res['reason'] = f"Post <b>blacklist</b> hai — word <code>{html.escape(_bl_hit)}</code> post mein mila."
        res['fix'] = "Blacklist se hatana ho to /monitor_blacklist kholo."
        return res

    text_url, btn_url = _collect_urls(message, text)
    ep_text = _extract_episodes(text)
    ck.append(("✅" if text_url else "➖", f"Link text mein: {'mila' if text_url else 'nahi'}"))
    ck.append(("✅" if btn_url else "➖", f"Link button mein: {'mila' if btn_url else 'nahi'}"))
    ck.append(("✅" if ep_text else "❌", f"Episode number: {f'{ep_text[0]}-{ep_text[1]}' if ep_text else 'nahi mila'}"))

    url = ep_info = None
    match_text = text
    fmt = None
    skip_reasons = []

    # Format 1 — OLD
    if text_url and ep_text:
        sk = _old_format_should_skip(text, text_url)
        if sk:
            skip_reasons.append(sk)
            ck.append(("❌", f"OLD format skip rule: {sk}"))
        else:
            url, ep_info, fmt = text_url, ep_text, "OLD"

    # Format 2 — NEW template
    if not (url and ep_info):
        title_m = _NEW_FMT_TITLE_RE.search(text)
        audio_m = _NEW_FMT_AUDIO_RE.search(text)
        ep_m = _NEW_FMT_EP_RE.search(text)
        if title_m or audio_m:
            ck.append(("✅" if title_m else "❌", "Template 'Title:' line"))
            ck.append(("✅" if audio_m else "❌", "Template 'Audio:' line"))
        if title_m and audio_m and ep_m:
            audio_line = audio_m.group(1)
            if 'hindi' not in audio_line.lower():
                skip_reasons.append(f"Audio mein Hindi nahi: {audio_line.strip()[:50]}")
                ck.append(("❌", f"Audio line mein Hindi nahi ({audio_line.strip()[:40]})"))
            elif _NEW_FMT_SUBBY_RE.search(text) and not _NEW_FMT_DUBBY_RE.search(text):
                skip_reasons.append("Sub release hai (Dub By line nahi)")
                ck.append(("❌", "'Sub By' hai, 'Dub By' nahi — subbed post skip hoti hai"))
            else:
                u = btn_url or text_url
                if not u:
                    skip_reasons.append("Post mein koi link nahi (na text, na button)")
                    ck.append(("❌", "Download link nahi mila"))
                else:
                    s_ep = int(ep_m.group(1))
                    e_ep = int(ep_m.group(2)) if ep_m.group(2) else s_ep
                    url, ep_info, fmt = u, (s_ep, e_ep), "NEW"
                    match_text = title_m.group(1).strip()

    # Format 3 — Episode text + link sirf button mein (Title/Audio template ke bina)
    if not (url and ep_info) and btn_url and ep_text:
        sk = _old_format_should_skip(text, None)
        if sk:
            skip_reasons.append(sk)
            ck.append(("❌", f"BTN format skip rule: {sk}"))
        else:
            url, ep_info, fmt = btn_url, ep_text, "BTN"

    if not (url and ep_info):
        if skip_reasons:
            res['reason'] = "Post skip hui: " + "; ".join(skip_reasons)
            res['fix'] = "Yeh bot ka rule hai (sirf Hindi DUB). Agar yeh post chahiye thi toh skip rule dekho."
        elif not ep_text and not (text_url or btn_url):
            res['reason'] = "Is post mein na episode number hai, na link — episode post nahi lagti."
        elif not ep_text:
            res['reason'] = "Link mila par <b>episode number</b> nahi mila (Episode/Ep X ya X-Y chahiye)."
            res['fix'] = "Post text mein 'Episode 5' ya 'Ep 5-7' jaisa kuch hona chahiye."
        else:
            res['reason'] = "Episode number mila par <b>koi download link nahi</b> mila (na text, na hyperlink, na button)."
            res['fix'] = "Post mein RTI ka link/Download button hona chahiye. Agar post forward ki hai toh button strip ho gaya ho sakta hai."
        return res

    res.update(url=url, eps=ep_info, fmt=fmt, match_text=match_text)

    if not anime_list:
        res['reason'] = "Is bot ke database mein <b>koi anime saved nahi</b> (list khaali)."
        res['fix'] = ("Is bot ka MONGO_URI/OWNER_ID baaki bots se alag hai. "
                      "/monitor_status se compare karo, ya /add_anime se anime add karo.")
        return res

    matched = _find_matching_anime(match_text + " " + url, anime_list)
    if not matched:
        cands = _fuzzy_candidates(match_text, anime_list)
        res['reason'] = (f"Post ka naam saved anime se match nahi hua.\n"
                         f"Post text: <code>{_esc(match_text.strip()[:90])}</code>")
        res['fix'] = ("Saved anime ka naam post ke title mein <b>poora</b> hona chahiye "
                      "(spelling/season suffix same). /list_anime se naam edit karo."
                      + (f"\nSabse kareeb: {_esc(', '.join(cands))}" if cands else ""))
        return res

    res['matched'] = matched
    res['ok'] = True
    return res


def _fmt_checks(res: dict) -> str:
    return "\n".join(f"{ic} {_esc(tx)}" for ic, tx in res['checks'])


def _set_monitor_buttons(chat_id: int) -> list:
    return [
        [InlineKeyboardButton("📡 Is channel ko Monitor banao", callback_data=f"mon_set_{chat_id}")],
        [InlineKeyboardButton("📊 Monitor Status", callback_data="mon_status"),
         InlineKeyboardButton("📋 Anime List", callback_data="mon_list")],
    ]


async def _build_verdict(client: Client, message: Message, res: dict, monitor_ch: int, is_monitor: bool) -> tuple[str, list]:
    chat = message.chat
    src_line = (f"📢 Source: <b>{_esc(chat.title)}</b> (<code>{chat.id}</code>)\n"
                f"📡 Monitor: <code>{monitor_ch}</code> "
                f"{'✅ same' if is_monitor else '❌ ALAG channel'}\n")
    body = (f"{src_line}\n🧾 <b>Post:</b> <code>{_esc((message.text or message.caption or '')[:120])}</code>\n\n"
            f"<b>Checks</b>\n{_fmt_checks(res)}\n")
    if res['ok']:
        s, e = res['eps']
        head = (f"✅ <b>Detected!</b> ({res['fmt']} format)\n"
                f"🎌 <b>{_esc(res['matched']['anime_name'])}</b> | Ep {s}-{e}\n")
        up = await _bot_access_line(client, res['matched']['channel_id'])
        body = head + body + f"\n📤 Upload channel (<code>{res['matched']['channel_id']}</code>): {up}"
        if not is_monitor:
            body = ("⚠️ <b>Yeh post monitor channel se nahi aayi — isliye PROCESS NAHI hogi.</b>\n"
                    "Is channel ko monitor banana ho toh neeche button dabao.\n\n") + body
    else:
        body = (f"❌ <b>Detect nahi hua</b>\n\n<b>Wajah:</b> {res['reason']}\n"
                + (f"\n💡 <b>Fix:</b> {res['fix']}\n" if res['fix'] else "") + "\n" + body)
    acc = await _bot_access_line(client, chat.id, need_post=True)
    body += f"\n🔐 Monitor channel access: {acc}"
    return body[:4000], _set_monitor_buttons(chat.id)


# Har channel post ko record karo (sirf yeh dekhne ke liye ki bot ko
# kaunse channels ki posts mil rahi hain). Propagation nahi rokta.
@Client.on_message(filters.channel, group=-10)
async def _channel_seen_recorder(client: Client, message: Message):
    try:
        prev = _seen_channels.get(message.chat.id, {})
        _seen_channels[message.chat.id] = {
            'title': message.chat.title or str(message.chat.id),
            'ts': time.time(),
            'count': prev.get('count', 0) + 1,
            'preview': (message.text or message.caption or '')[:50],
        }
    except Exception:
        pass


# ─────────────────────────────────────────────
#  Monitor Channel Message Handler
# ─────────────────────────────────────────────
# ── Duplicate-post / in-flight guards ──
_recent_posts: dict = {}          # (channel_id, start, end, url) -> ts   (poora ho chuka / chal raha post)
_POST_DEDUPE_TTL = 3 * 3600
_ACTIVE_EPS: set = set()          # (channel_id, ep) — abhi koi run isi episode pe lagi hai


def _norm_url(u: str) -> str:
    return (u or "").split("#")[0].split("?")[0].rstrip("/").lower()


async def _handle_channel_post(client: Client, message: Message, edited: bool = False):
    """Wrapper: processing ek card message + ❌ Cancel / 🗑 Delete buttons ke saath
    (card tabhi banta hai jab kuch dikhana ho). Monitor channel ka KOI BHI admin cancel/delete kar sakta hai."""
    try:
        _oid = await _owner_id()
    except Exception:
        _oid = None
    try:
        _mc = await _get_monitor_channel()
    except Exception:
        _mc = None
    # Direct File Channel (direct_channel.py) ka text/caption yahan process nahi hota
    try:
        from .direct_channel import get_direct_channel
        _dc0 = await get_direct_channel()
        if _dc0 and message.chat.id == _dc0:
            return
    except Exception:
        pass
    _admin_chat = message.chat.id if (_mc and message.chat.id == _mc) else None
    # /automonitor off => monitor channel ki posts ignore (card bhi nahi banta)
    if _admin_chat is not None:
        try:
            if not await _am_enabled():
                LOGGER.info(f"[AutoMonitor] OFF — monitor channel post ignore (msg {message.id})")
                return
        except Exception:
            pass
    job, _ = await job_ctl.run_with_card(
        message, "AutoMonitor",
        lambda: _handle_channel_post_impl(client, message, edited),
        owner_id=_oid or 0,
        admin_chat=_admin_chat,
        deletable=bool(_admin_chat),
    )
    # Post cancel hua / poora nahi hua to dobara post karke retry kar sako
    try:
        pk = job.meta.get("post_key")
        if pk is not None and (job.cancelled or not job.meta.get("all_ok")):
            _recent_posts.pop(pk, None)
    except Exception:
        pass


async def _handle_channel_post_impl(client: Client, message: Message, edited: bool = False):
    monitor_ch = await _get_monitor_channel()
    is_monitor = bool(monitor_ch) and message.chat.id == monitor_ch
    text = message.text or message.caption or ""
    key = (message.chat.id, message.id)

    # Direct File Channel ki files alag plugin (direct_channel.py) sambhalta hai — yahan ignore
    try:
        from .direct_channel import get_direct_channel
        _dc = await get_direct_channel()
        if _dc and message.chat.id == _dc:
            return
    except Exception:
        pass

    # ADH-format post ("Audio Tracks:" wali) ko alag plugin (adh_monitor.py) sambhalta hai — yahan ignore
    try:
        from .adh_monitor import is_adh_post
        if is_adh_post(message, text):
            return
    except Exception:
        pass

    # Bot ka apna progress card (chain reaction rokne ke liye) — ignore
    if "━━━━━━━━━━━━━━" in text or text.lstrip().startswith(("🎌 AutoMonitor", "🎌 Rtic", "🛑 Cancelled", "🛑 Season Upload Cancelled")):
        return

    if edited:
        # Sirf haal hi mein (10 min) edit hui, abhi tak process na hui post
        if key in _processed_posts or (time.time() - message.date.timestamp()) > 600:
            return

    level = await _get_notify_level()

    if not is_monitor:
        # Doosre channel se episode-jaisi post + anime match → owner ko batao
        if level == 'off':
            return
        if not text or not _EPISODE_HINT_RE.search(text) and not _extract_url(text):
            return
        anime_list = await _get_anime_list()
        res = await _analyze_post(message, text, anime_list)
        if not (res['ok'] or res['matched']):
            return
        now = time.time()
        if now - _last_foreign_notice.get(message.chat.id, 0) < 120:
            return
        _last_foreign_notice[message.chat.id] = now
        body, btns = await _build_verdict(client, message, res, monitor_ch, False)
        await _notify_owner(client, body, btns)
        return

    LOGGER.info(f"[AutoMonitor] Message in monitor channel: {text[:100]}")

    anime_list = await _get_anime_list()
    res = await _analyze_post(message, text, anime_list)

    looks_like_ep = bool(text) and bool(_EPISODE_HINT_RE.search(text) or _extract_url(text))
    debug_all = await _get_notify_mode()
    if level == 'off':
        want_dm = False
    elif res['ok']:
        want_dm = (level == 'all')          # "Detected!" DM sirf 'all' mode mein
    else:
        want_dm = looks_like_ep or debug_all  # fail ka DM 'fail' + 'all' dono mein
    if want_dm:
        body, btns = await _build_verdict(client, message, res, monitor_ch, True)
        await _notify_owner(client, body, btns)

    if not res['ok']:
        if res.get('blacklisted'):
            LOGGER.info(f"[AutoMonitor] 🚫 Blacklist skip — word '{res['blacklisted']}' | post: {text[:80]!r}")
        else:
            LOGGER.info(f"[AutoMonitor] NOT detected: {re.sub('<[^>]+>', '', res['reason'] or '')}")
        return

    if key in _processed_posts:
        LOGGER.info("[AutoMonitor] duplicate post ignored")
        return
    _processed_posts[key] = time.time()
    if len(_processed_posts) > 500:
        for k in sorted(_processed_posts, key=_processed_posts.get)[:200]:
            _processed_posts.pop(k, None)

    url = res['url']
    ep_info = res['eps']
    fmt_label = res['fmt']
    matched = res['matched']
    start_ep, end_ep = ep_info
    anime_name = matched['anime_name']
    channel_id = matched['channel_id']
    oid = await _owner_id()

    LOGGER.info(f"[AutoMonitor] ✅ Match ({fmt_label}): {anime_name} | Ep {start_ep}–{end_ep}")

    total = end_ep - start_ep + 1

    _jb0 = job_ctl.CURRENT.get()
    if _jb0 is not None:
        _chs = _jb0.meta.setdefault("channels", [])
        if channel_id not in _chs:
            _chs.append(channel_id)
        _jb0.meta["anime"] = anime_name
        try:   # card pe "Community :- @USERNAME" — kaun si community ka upload ho raha hai
            _jb0.meta["community"] = await get_community_tag(all_names=True)
        except Exception:
            _jb0.meta["community"] = ""

    # ── Duplicate POST guard: wahi post (same anime + episodes + link) dobara aaya to ignore ──
    _pk = (channel_id, start_ep, end_ep, _norm_url(url))
    _tnow = time.time()
    for _k in [k for k, t in _recent_posts.items() if _tnow - t > _POST_DEDUPE_TTL]:
        _recent_posts.pop(_k, None)
    if _pk in _recent_posts:
        LOGGER.info(f"[AutoMonitor] ♻️ Duplicate post ignore: {anime_name} Ep {start_ep}-{end_ep}")
        if level != 'off':
            await _notify_owner(
                client,
                f"♻️ <b>Duplicate post ignore kiya</b>\n\n"
                f"🎬 <b>{html.escape(anime_name)}</b> — Ep <code>{start_ep}-{end_ep}</code>\n"
                f"Yahi post pehle se process ho raha hai / ho chuka hai, dobara upload shuru nahi kiya."
            )
        return
    _recent_posts[_pk] = _tnow
    if _jb0 is not None:
        _jb0.meta["post_key"] = _pk
        _jb0.meta["all_ok"] = False

    # ⏳ /upload_delay — post aate hi nahi, configured minute baad upload shuru
    try:
        from . import upload_controls as _uctl
        if _jb0 is not None:
            _jb0.meta["phase"] = "delay"
        await _uctl.apply_delay(client, f"{anime_name} Ep {start_ep}" + (f"-{end_ep}" if end_ep != start_ep else ""),
                                _notify_owner)
    except asyncio.CancelledError:
        raise
    except Exception as _de:
        LOGGER.warning(f"[AutoMonitor] upload-delay error (ignore): {_de!r}")

    # NOTE: Auto-monitor upload pe QUOTA nahi lagta (quota sirf manual uploads ke liye hai).

    # Shared flag — pehle episode ke 360p pe True hoga, baaki skip karenge
    update_post_sent = [False]
    season_intro_state = [False]
    season_hint = _season_hint_from_text(text)
    # Track karo ki kam se kam ek episode successfully upload hua ya nahi
    any_ep_uploaded = False
    eps_done = 0          # uploaded + "pehle se channel mein tha" — dono complete maane jaate hain

    for i, ep_num in enumerate(range(start_ep, end_ep + 1), 1):
        _ak = (channel_id, ep_num)
        if _ak in _ACTIVE_EPS:
            LOGGER.info(f"[AutoMonitor] ♻️ Ep {ep_num} pe doosri run pehle se chal rahi hai — skip")
            eps_done += 1
            continue
        _ACTIVE_EPS.add(_ak)
        try:
            is_last = (i == total)

            (_mac, _uac, _ssc, is_season_cancelled, is_episode_cancelled,
             consume_season_cancel, consume_episode_cancel) = _get_upload_control_fns()
            if is_season_cancelled(anime_name):
                consume_season_cancel(anime_name)
                await message.reply(
                    f"🛑 **Season Upload Cancelled!**\n\n"
                    f"Baaki queued episodes (`{ep_num}`-`{end_ep}`) skip kar diye gaye."
                )
                break
            if is_episode_cancelled(anime_name, ep_num):
                consume_episode_cancel(anime_name, ep_num)
                await message.reply(f"⏭️ **Skipped** — Ep `{ep_num}` (cancel request).")
                continue

            # 🚦 /daily_limit — aaj ki limit poori ho to kal tak ruko
            try:
                from . import upload_controls as _uctl
                await _uctl.wait_daily_slot(client, f"{anime_name} Ep {ep_num}", _notify_owner)
            except asyncio.CancelledError:
                raise
            except Exception as _le:
                LOGGER.warning(f"[AutoMonitor] daily-limit check error (ignore): {_le!r}")

            # ── Channel check (download se PEHLE): season pata ho to dekho ye episode pehle se hai? ──
            if season_hint:
                try:
                    from ..utils import episode_guard as _eg0
                    _pres, _noq, _ok = await _eg0.present_qualities(
                        client, channel_id, oid, season_hint, ep_num, TARGET_QUALITIES)
                    if set(TARGET_QUALITIES) <= _pres or _noq or _eg0.is_complete(channel_id, season_hint, ep_num):
                        LOGGER.info(f"[AutoMonitor] ⏭️ S{season_hint:02d}E{ep_num:02d} channel mein pehle se hai — skip")
                        await job_ctl.stage_msg(
                            message,
                            f"⏭️ **Ep {ep_num}** (S{season_hint:02d}) channel mein pehle se maujood hai — skip kiya."
                        )
                        eps_done += 1
                        if _jb0 is not None:
                            _jb0.done_eps.append(f"EP{ep_num:02d}⏭")
                        continue
                except Exception as _ge:
                    LOGGER.warning(f"[AutoMonitor] pre-check error (ignore): {_ge!r}")

            # Swift URL nikalo
            _jb = job_ctl.CURRENT.get()
            if _jb is not None:
                _jb.header = f"📺 **Ep {ep_num}** • `{i}/{total}`"
                _jb.reset_slots(keep=("stage",))
            prep_msg = await job_ctl.stage_msg(message, _WAIT_TXT)

            # ── Swift URL Retry Logic — 2-phase ──
            # Phase 1: pehle 10 attempts × 30s = 5 min
            # Phase 2: baad ke 20 attempts × 60s = 20 min
            SWIFT_FAST_ATTEMPTS = 10
            SWIFT_SLOW_ATTEMPTS = 20
            SWIFT_MAX_ATTEMPTS  = SWIFT_FAST_ATTEMPTS + SWIFT_SLOW_ATTEMPTS  # 30

            swift_url = None
            sub_hits = 0                 # lagataar kitni baar page pe sirf Sub / galat language mili
            _rc_ev = asyncio.Event()
            if _jb is not None:                       # link dhundhte waqt bhi 🔄 Re-check kaam kare
                _jb.recheck_ev = _rc_ev
                _jb.can_recheck = True
                _jb.meta["phase"] = "link"
            try:
                for swift_attempt in range(1, SWIFT_MAX_ATTEMPTS + 1):
                    _lbl = f"🔎 Ep {ep_num} • link try {swift_attempt}/{SWIFT_MAX_ATTEMPTS}"
                    _info = {}
                    swift_url = await _get_swift_url_for_episode(
                        url, ep_num, prep_msg, label=_lbl, info=_info)
                    if swift_url:
                        break

                    _wrong = (_info.get("status") == "wrong_audio")
                    if _wrong:
                        sub_hits += 1
                        _aud = ", ".join(_info.get("audios") or ["sub"])
                        if sub_hits >= SUB_WAIT_ATTEMPTS:
                            LOGGER.warning(f"[AutoMonitor] Ep {ep_num}: {SUB_WAIT_ATTEMPTS} checks ke baad "
                                           f"bhi sirf [{_aud}] — cancel")
                            await prep_msg.edit(
                                f"🛑 Ep `{ep_num}` — page pe {SUB_WAIT_ATTEMPTS} baar check kiya "
                                f"(har {SUB_WAIT_SECS}s), par sirf `{_aud}` mila — Hindi DUB update nahi hua.\n"
                                f"Process cancel kar diya. Hindi aane ke baad dobara bhejo."
                            )
                            swift_url = None
                            break
                        interval = SUB_WAIT_SECS
                        phase_lbl = "🔤 Sub-wait"
                        remaining_attempts = SUB_WAIT_ATTEMPTS - sub_hits
                        _why = (f"⚠️ Page pe abhi sirf `{_aud}` hai (Hindi DUB nahi)\n")
                    else:
                        sub_hits = 0
                        # Last attempt ke baad fail → bahar niklo
                        if swift_attempt == SWIFT_MAX_ATTEMPTS:
                            await prep_msg.edit(
                                f"❌ Ep `{ep_num}` — ~25 min ke baad bhi available nahi hua. Baad mein dobara check karna."
                            )
                            break
                        is_fast   = swift_attempt <= SWIFT_FAST_ATTEMPTS
                        interval  = 30 if is_fast else 60
                        phase_lbl = "⚡ Fast" if is_fast else "🐢 Slow"
                        remaining_attempts = SWIFT_MAX_ATTEMPTS - swift_attempt
                        _why = "❌ Download link abhi page pe nahi aaya\n"

                    # Countdown ke saath intezaar — 🔄 Re-check dabane par turant agla try
                    _end = time.time() + interval
                    while True:
                        _left = _end - time.time()
                        if _left <= 0:
                            break
                        try:
                            await prep_msg.edit(
                                f"{_lbl}\n"
                                f"{_why}"
                                f"⏳ Agla try **{int(_left)}s** mein ({phase_lbl}) • {remaining_attempts} baaki\n"
                                f"🔄 Abhi try karna ho to Re-check dabao"
                            )
                        except Exception:
                            pass
                        try:
                            await asyncio.wait_for(_rc_ev.wait(), timeout=min(_left, 10))
                            _rc_ev.clear()
                            break
                        except asyncio.TimeoutError:
                            pass
            finally:
                if _jb is not None:
                    _jb.can_recheck = False
                    _jb.recheck_ev = None
                    if swift_url and _jb.meta.get("rc_note"):
                        _jb.meta["swift_link"] = swift_url
                        _jb.meta["rc_note"] = f"✅ Link mil gaya ({_ist_now()} IST) — qualities check ho rahi hain"

            if not swift_url:
                continue

            await prep_msg.edit(_WAIT_TXT)

            # Episode fully complete hone ke baad hi agli episode shuru karo (sequential)
            ep_stats = {}
            ep_uploaded = await _episode_quality_poller(
                client, message, swift_url,
                ep_num, anime_name, channel_id, oid,
                matched_entry=matched,
                start_ep=start_ep,
                end_ep=end_ep,
                update_post_sent=update_post_sent,
                season_intro=season_intro_state,
                season_hint=season_hint,
                stats=ep_stats,
                page_url=url,
            )
            _real = ep_stats.get("uploaded", 0) > 0
            if ep_uploaded:
                eps_done += 1
            if _real:
                any_ep_uploaded = True
            if ep_uploaded and _jb is not None:
                _jb.done_eps.append(f"EP{ep_num:02d}" + ("" if _real else "⏭"))

            # Episodes ke beech thoda gap
            if not is_last:
                await asyncio.sleep(3)
        finally:
            _ACTIVE_EPS.discard(_ak)

    if _jb0 is not None:
        _jb0.meta["all_ok"] = (eps_done >= total)

    # ── Sirf last episode ke baad schedule/end message bhejo ──
    # Lekin tabhi jab kam se kam ek episode successfully upload hua ho
    if any_ep_uploaded:
        try:
            send_schedule_notification = _get_schedule_fn()
            await send_schedule_notification(client, channel_id, anime_name, end_ep)
            LOGGER.info(f"[AutoMonitor] ✅ Schedule notification sent after last ep {end_ep}")
        except Exception as e:
            LOGGER.error(f"[AutoMonitor] Schedule notification error: {e}")
    else:
        LOGGER.warning(f"[AutoMonitor] No episodes uploaded — schedule notification skipped.")




@Client.on_message(filters.channel & (filters.text | filters.caption), group=-5)
async def auto_monitor_handler(client: Client, message: Message):
    try:
        await _handle_channel_post(client, message)
    except Exception as e:
        LOGGER.error(f"[AutoMonitor] handler crash: {e}\n{traceback.format_exc()}")
        await _notify_owner(
            client,
            f"💥 <b>AutoMonitor crash</b>\n<code>{_esc(type(e).__name__)}: {_esc(str(e)[:300])}</code>\n\n"
            f"Agar yeh <i>PeerIdInvalid / ChatWriteForbidden</i> hai toh bot ko monitor channel mein "
            f"<b>admin + Post Messages</b> permission do (status messages wahin post hote hain).",
            _set_monitor_buttons(message.chat.id),
        )


@Client.on_edited_message(filters.channel & (filters.text | filters.caption), group=-5)
async def auto_monitor_edit_handler(client: Client, message: Message):
    try:
        await _handle_channel_post(client, message, edited=True)
    except Exception as e:
        LOGGER.error(f"[AutoMonitor] edit handler crash: {e}")


# ── Buttons: set monitor / status / list ──
@Client.on_callback_query(filters.regex(r"^mon_(set_-?\d+|status|list|ok_-?\d+)$"))
async def monitor_diag_callbacks(client: Client, cb: CallbackQuery):
    if not _is_authorized(cb.from_user.id):
        await cb.answer("Sirf owner/sudo.", show_alert=True)
        return
    data = cb.data
    if data.startswith("mon_set_"):
        ch_id = int(data[len("mon_set_"):])
        title = str(ch_id)
        try:
            title = (await client.get_chat(ch_id)).title or title
        except Exception:
            title = _seen_channels.get(ch_id, {}).get('title', title)
        await _save_monitor_channel(ch_id)
        await cb.answer("Monitor channel set ho gaya ✅", show_alert=True)
        await cb.message.reply(
            f"✅ <b>Monitor Channel Set!</b>\n📢 <b>{_esc(title)}</b>\n🆔 <code>{ch_id}</code>\n\n"
            f"Ab is channel pe post dobara daalo — verdict yahin DM mein aayega.",
            parse_mode=ParseMode.HTML,
        )
    elif data == "mon_status":
        await cb.answer()
        await _send_status(client, cb.message)
    elif data == "mon_list":
        await cb.answer()
        await _show_list_anime_panel(client, cb.message, cb.from_user.id, 0, True)


# ─────────────────────────────────────────────
#  /Rtic — manual RTI URL se auto-upload
#  ─────────────────────────────────────────────
#  /rti (rti_downloader.py) ki tarah hi URL leta hai, lekin bot ki apni DM
#  mein bhejne ke bajaye — /add_anime list se match hone wale channel pe
#  seedha upload kar deta hai, aur pehle episode ke 360p ke saath update
#  channel pe bhi post daal deta hai. Yeh essentially auto_monitor_handler()
#  ka wahi engine (_get_swift_url_for_episode + _episode_quality_poller) hai,
#  bas monitor-channel-post ki jagah user manually URL deta hai.
#
#  Usage (waisa hi jaisa /rti):
#    /Rtic <url>                -> Latest episode auto-detect
#    /Rtic <url> <start> <end>  -> Episode range
#    /Rtic <url> 5 5            -> Sirf episode 5
#    /Rtic <url> 0 0            -> Movie mode
#
#  Koi bhi status message mein swift_url ya RTI page url nahi dikhta —
#  sirf anime/channel match, episode number, aur quality/upload status.
# ─────────────────────────────────────────────
@Client.on_message(filters.command(["Rtic", "rtic"]))
async def cmd_rtic(client: Client, message: Message):
    c = await check_chat(message, chat="Sudo")
    if not c:
        return
    # Ek card message + ❌ Cancel button (card tabhi banta hai jab kuch dikhana ho)
    await job_ctl.run_with_card(message, "Rtic", lambda: _cmd_rtic_impl(client, message))


async def _cmd_rtic_impl(client: Client, message: Message):

    get_latest_episode = _get_rti_latest_fn()

    _jb_r = job_ctl.CURRENT.get()
    if _jb_r is not None:
        try:   # card pe "Community :- @USERNAME"
            _jb_r.meta["community"] = await get_community_tag(all_names=True)
        except Exception:
            _jb_r.meta["community"] = ""

    parts = message.text.split()
    if len(parts) < 2:
        await message.reply(
            "**Usage:**\n"
            "`/Rtic <url>` — Latest episode, matching channel pe auto-upload\n"
            "`/Rtic <url> <start> <end>` — Episode range\n"
            "`/Rtic <url> 5 5` — Sirf episode 5\n"
            "`/Rtic <url> 0 0` — Movie mode\n\n"
            "⚠️ Anime pehle `/add_anime` se add hona chahiye (channel match "
            "usi list se hota hai)."
        )
        return

    page_url = parts[1].strip()
    if not page_url.startswith("http"):
        await message.reply("❌ Valid URL dalo.")
        return

    anime_list = await _get_anime_list()
    if not anime_list:
        await message.reply("❌ Koi anime `/add_anime` se add nahi hai — pehle add karo.")
        return

    # ── Episode range decide karo (waisa hi jaisa /rti) ──
    if len(parts) == 2:
        prep = await job_ctl.stage_msg(message, "🔍 Latest episode detect ho raha hai...")
        loop = asyncio.get_event_loop()
        latest_ep, page_title = await loop.run_in_executor(None, get_latest_episode, page_url)
        if not latest_ep:
            await prep.edit("❌ Page se koi episode nahi mila. URL check karo.")
            return
        start_ep = end_ep = latest_ep
    else:
        if len(parts) < 4:
            await message.reply("❌ Range ke liye do numbers chahiye.\nExample: `/Rtic <url> 1 10`")
            return
        try:
            start_ep = int(parts[2])
            end_ep = int(parts[3])
        except ValueError:
            await message.reply("❌ Episode number valid nahi.\nExample: `/Rtic <url> 1 10`")
            return
        if start_ep > end_ep:
            await message.reply("❌ Start > End nahi ho sakta.")
            return
        if end_ep - start_ep > 50:
            await message.reply("❌ Max 50 episodes ek baar mein.")
            return
        prep = await job_ctl.stage_msg(message, f"🔍 `{page_url.split('//')[-1].split('/')[0]}` se anime naam nikal raha hoon...")
        loop = asyncio.get_event_loop()
        _, page_title = await loop.run_in_executor(None, get_latest_episode, page_url)

    page_title = page_title or ""

    # ── Anime list se match dhundo — page title + URL dono se try karo ──
    matched = _find_matching_anime(page_title + " " + page_url, anime_list)
    if not matched:
        await prep.edit(
            f"❌ **Koi matching anime nahi mila!**\n\n"
            f"📺 Page se mila naam: `{page_title or 'pata nahi chala'}`\n\n"
            f"Pehle `/add_anime` se is anime ko (page ke naam se milta-julta) "
            f"add karo, phir dobara try karo."
        )
        return

    anime_name = matched['anime_name']
    channel_id = matched['channel_id']
    oid = await _owner_id()

    total = end_ep - start_ep + 1

    # Quota: 1 episode = single (2 ek saath), 2+ = multi (akela). Jagah nahi to queue.
    await job_ctl.acquire_quota(total)

    ep_label_range = "Movie" if (start_ep == 0 and end_ep == 0) else f"Ep {start_ep}-{end_ep}"
    await prep.edit(
        f"✅ **Matched:** `{anime_name}`\n"
        f"🎯 {ep_label_range} — `{total}` episode(s)\n"
        f"⏳ Shuru ho raha hai..."
    )

    update_post_sent = [False]
    season_intro_state = [False]
    season_hint = _season_hint_from_text(page_title, page_url)
    any_ep_uploaded = False

    for i, ep_num in enumerate(range(start_ep, end_ep + 1), 1):
        is_last = (i == total)
        ep_lbl = "Movie" if ep_num == 0 else f"Ep {ep_num}"

        (_mac, _uac, _ssc, is_season_cancelled, is_episode_cancelled,
         consume_season_cancel, consume_episode_cancel) = _get_upload_control_fns()
        if is_season_cancelled(anime_name):
            consume_season_cancel(anime_name)
            await message.reply(
                f"🛑 **Season Upload Cancelled!**\n\n"
                f"Baaki queued episodes skip kar diye gaye."
            )
            break
        if is_episode_cancelled(anime_name, ep_num):
            consume_episode_cancel(anime_name, ep_num)
            await message.reply(f"⏭️ **Skipped** — {ep_lbl} (cancel request).")
            continue

        _jb = job_ctl.CURRENT.get()
        if _jb is not None:
            _jb.header = f"📺 **{ep_lbl}** • `{i}/{total}`"
            _jb.reset_slots(keep=("stage",))
        find_msg = await job_ctl.stage_msg(
            message,
            f"🎌 **Rtic** | {ep_lbl}\n\n"
            f"🔍 Swift URL nikaal raha hoon..."
        )

        SWIFT_FAST_ATTEMPTS = 10
        SWIFT_SLOW_ATTEMPTS = 20
        SWIFT_MAX_ATTEMPTS = SWIFT_FAST_ATTEMPTS + SWIFT_SLOW_ATTEMPTS

        swift_url = None
        for swift_attempt in range(1, SWIFT_MAX_ATTEMPTS + 1):
            swift_url = await _get_swift_url_for_episode(page_url, ep_num, find_msg)
            if swift_url:
                break

            if swift_attempt == SWIFT_MAX_ATTEMPTS:
                await find_msg.edit(
                    f"❌ **Rtic** | {ep_lbl}\n\n"
                    f"⏱️ {SWIFT_MAX_ATTEMPTS} attempts (~25 min) ke baad bhi\n"
                    f"link nahi mila. RTI pe manually check karo."
                )
                break

            is_fast = swift_attempt <= SWIFT_FAST_ATTEMPTS
            interval = 30 if is_fast else 60
            phase_lbl = "⚡ Fast" if is_fast else "🐢 Slow"
            remaining_attempts = SWIFT_MAX_ATTEMPTS - swift_attempt
            try:
                await find_msg.edit(
                    f"⏳ **Rtic** | {ep_lbl}\n\n"
                    f"🔄 Attempt `{swift_attempt}/{SWIFT_MAX_ATTEMPTS}` {phase_lbl} — link nahi mila\n"
                    f"⏰ `{interval}s` baad retry... ({remaining_attempts} attempts left)"
                )
            except Exception:
                pass
            await asyncio.sleep(interval)

        if not swift_url:
            continue

        try:
            await find_msg.delete()
        except Exception:
            pass

        ep_uploaded = await _episode_quality_poller(
            client, message, swift_url,
            ep_num, anime_name, channel_id, oid,
            matched_entry=matched,
            start_ep=start_ep,
            end_ep=end_ep,
            update_post_sent=update_post_sent,
            season_intro=season_intro_state,
            season_hint=season_hint,
            page_url=page_url,
        )
        if ep_uploaded:
            any_ep_uploaded = True
            if _jb is not None:
                _jb.done_eps.append(ep_lbl.replace(" ", ""))

        if not is_last:
            await asyncio.sleep(3)

    if any_ep_uploaded:
        try:
            send_schedule_notification = _get_schedule_fn()
            await send_schedule_notification(client, channel_id, anime_name, end_ep)
        except Exception as e:
            LOGGER.error(f"[Rtic] Schedule notification error: {e}")


# ─────────────────────────────────────────────
#  /set_monitor
# ─────────────────────────────────────────────
@Client.on_message(filters.command("set_monitor") & filters.private)
async def cmd_set_monitor(client: Client, message: Message):
    """
    /set_monitor -100xxxxxxxxx
    Ya channel se post forward karke reply mein: /set_monitor
    """
    if not _is_authorized(message.from_user.id):
        return

    channel_id = None
    title = None

    # Method 1: Forwarded post reply
    _fc = _fwd_chat(message.reply_to_message)
    if _fc:
        channel_id = _fc.id
        title = _fc.title

    # Method 2: ID directly
    if channel_id is None:
        parts = message.text.split()
        if len(parts) >= 2:
            try:
                channel_id = int(parts[1])
                chat = await client.get_chat(channel_id)
                title = chat.title
            except Exception as e:
                await message.reply(f"❌ Channel nahi mila: `{e}`")
                return

    if channel_id is None:
        current = await _get_monitor_channel()
        if current:
            try:
                ch = await client.get_chat(current)
                cur_text = f"✅ **Current:** {ch.title} (`{current}`)"
            except Exception:
                cur_text = f"✅ **Current ID:** `{current}`"
        else:
            cur_text = "❌ Abhi set nahi hai"

        await message.reply(
            f"📡 **Monitor Channel**\n\n"
            f"{cur_text}\n\n"
            f"**Kaise set karein:**\n"
            f"Method 1 — Channel se koi post forward karo, phir reply mein `/set_monitor`\n"
            f"Method 2 — `/set_monitor -100xxxxxxxxx`\n"
            f"Method 3 — Neeche button (jin channels ki posts bot ko mil rahi hain)",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(f"📡 {v['title'][:30]}", callback_data=f"mon_set_{cid}")]
                 for cid, v in sorted(_seen_channels.items(), key=lambda x: -x[1]['ts'])[:6]]
                + [[InlineKeyboardButton("📊 Monitor Status", callback_data="mon_status")]]
            ),
        )
        return

    await _save_monitor_channel(channel_id)
    await message.reply(
        f"✅ **Monitor Channel Set!**\n\n"
        f"📢 **{title}**\n"
        f"🆔 `{channel_id}`\n\n"
        f"Ab is channel pe RTI links aane pe bot automatically process karega! 🚀"
    )


# ─────────────────────────────────────────────
#  /add_anime — Interactive button-flow (v4)
#
#  Step 1/5 (channel)   : "📢 Set Channel" button dabao → channel ID bhejo
#                          YA us channel ka koi bhi message forward karo.
#                          Bot us channel mein *admin* hona chahiye.
#  Step 2/5 (name)      : 🤖 Auto Add  — channel ke naam se TMDB pe anime
#                                        dhoondta hai, match milte hi wahi
#                                        naam save ho jaata hai; na mile
#                                        toh error + Manual Add ka option.
#                          ✍️ Manual Add — khud poora sahi naam type karo.
#                          (Dono case mein genres turant TMDB se auto-fill
#                          ho jaate hain — koi extra step nahi lagta.)
#  Step 3/5 (post pic)  : 🤖 Auto Add  — anime-name wale TMDB match se mila
#                                        16:9 ("YouTube size") banner lagta hai.
#                          🖼 Custom Add — khud ek photo bhejo.
#                          (Ye pic sirf UPDATE-CHANNEL POST ke liye hai.)
#  Step 4/5 (video pic) : Ek photo bhejo — ye `/setpic` ki tarah save hota
#                          hai aur uploaded EPISODE VIDEO FILES ke thumbnail
#                          ke liye use hota hai. Post-pic se ALAG hai, isliye
#                          alag se maanga jaata hai. Koi skip/auto nahi —
#                          direct photo bhejna zaruri hai.
#  Step 5/5 (audio/dub) : 🎙 ORG ya 🎙 FanDub choose karo → is step ke baad
#                          bas schedule-interval + channel-link (quick text,
#                          link ab MANDATORY hai) maang ke sab kuch save ho
#                          jaata hai.
#
#  Finalize par teeno system ek saath save ho jaate hain:
#    - anime_monitor_list   (RTI auto-monitor)
#    - update_post_map      (update-channel post ke liye — Step 3/5 wali pic)
#    - episode_schedule_list (agla episode kab expect karna hai)
#    - custompics (/setpic)  (video-file thumbnail ke liye — Step 4/5 wali pic)
# ─────────────────────────────────────────────

# { user_id: {
#     'step': 'await_start'|'channel'|'name_choice'|'name_manual'|
#             'image_choice'|'image_custom'|'video_pic'|'dub_choice'|
#             'interval_choice'|'interval_custom'|
#             'link_choice'|'link_manual',
#     'channel_id', 'channel_title',
#     'anime_name', 'audio', 'genres', 'image', 'video_pic', 'season',
#     'total_eps', 'season_breakdown', 'interval_days', 'channel_link',
# } }
_add_anime_sessions: dict = {}


async def _register_setpic_from_url(user_id: int, keyword: str, image_url: str) -> bool:
    """
    Update-post ke liye jo image (URL) use ho rahi hai, wahi image ko
    Telegram pe upload karke uska file_id nikalo aur `/setpic <keyword>`
    ki tarah save kar do — taaki us anime ki uploaded files ko bhi
    automatically wahi thumbnail lag jaaye.

    Photo ko LOG_CHANNEL pe silently bhejte hain sirf file_id lene ke liye.
    """
    if not image_url:
        return False
    try:
        sent = await app.send_photo(log, photo=image_url)
        file_id = sent.photo.file_id
        await db.set_custompic(user_id, keyword, file_id)
        return True
    except Exception as e:
        LOGGER.warning(f"[AddAnime] setpic auto-register failed for '{keyword}': {e}")
        return False


def _apply_fetched_details(session: dict, fetched: dict | None):
    """TMDB se fetch hue details session mein bhar do (ya empty defaults)."""
    session["tmdb_ok"] = bool(fetched)
    session["status"] = (fetched or {}).get("status") or ""
    session["source"] = (fetched or {}).get("source") or "TMDB"
    if fetched:
        session["audio"] = fetched.get("audio", "Hindi ORG")
        session["genres"] = fetched.get("genres", "")
        session["image"] = fetched.get("image", "")
        session["season"] = fetched.get("season")
        session["total_eps"] = fetched.get("total_eps", 0)
        session["season_breakdown"] = fetched.get("season_breakdown", "")
    else:
        session["audio"] = "Hindi ORG"
        session["genres"] = ""
        session["image"] = ""
        session["season"] = None
        session["total_eps"] = 0
        session["season_breakdown"] = ""


def _fetch_summary_text(fetched: dict | None) -> str:
    if not fetched:
        return (
            "⚠️ **TMDB pe is naam se koi match nahi mila.**\n\n"
            "_Genres/poster baad mein `/update_post_list` se manually bhar sakte ho._"
        )
    status_str = fetched.get("status") or "—"
    source = fetched.get("source", "TMDB")
    season_breakdown = fetched.get("season_breakdown", "")
    season_line = f"📚 Season-wise: _{season_breakdown}_\n" if season_breakdown else ""
    eps_label = (
        f"{fetched.get('total_eps', 0) or '—'} (Season {fetched.get('season')})"
        if fetched.get("season") else f"{fetched.get('total_eps', 0) or '—'}"
    )
    return (
        f"✨ **Details mil gaye!** ✨\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📺 {source} Match: **{fetched.get('matched_name')}**\n"
        f"📡 Status: **{status_str}**\n"
        f"🎬 Total Episodes: **{eps_label}**\n"
        f"{season_line}"
        f"🎭 Genres: _{fetched.get('genres') or '—'}_\n"
        f"🖼 Poster: {'✅ (16:9 banner)' if fetched.get('image') else '❌ nahi mila'}"
    )


def _details_card_text(session: dict) -> str:
    """Session ke CURRENT details (TMDB ya user-edited) ka summary card."""
    name = session.get("anime_name") or "—"
    status_str = session.get("status") or "—"
    total = session.get("total_eps") or 0
    season = session.get("season")
    breakdown = session.get("season_breakdown", "")
    genres = session.get("genres") or "—"
    season_line = f"📚 Season-wise: __{breakdown}__\n" if breakdown else ""
    eps_label = f"{total or '—'} (Season {season})" if season else f"{total or '—'}"
    if session.get("tmdb_ok", True):
        head = "✨ **Details mil gaye!** ✨\n"
    else:
        head = "⚠️ **TMDB pe match nahi mila** — ✏️ Edit se khud bharo\n"
    if session.get("details_edited"):
        head = "✏️ **Details (edited)** ✏️\n"
    return (
        f"{head}"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📺 {session.get('source') or 'TMDB'} Match: **{name}**\n"
        f"📡 Status: **{status_str}**\n"
        f"🎬 Total Episodes: **{eps_label}**\n"
        f"{season_line}"
        f"🎭 Genres: __{genres}__\n"
        f"🖼 Poster: {'✅ (16:9 banner)' if session.get('image') else '❌ nahi mila'}\n\n"
        f"__Kuch galat ho toh ✏️ Edit dabao, sahi ho toh ✅ Done.__"
    )


def _details_confirm_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✏️ Edit", callback_data=f"aa_det_edit_{user_id}"),
            InlineKeyboardButton("✅ Done", callback_data=f"aa_det_done_{user_id}"),
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"aa_cancel_{user_id}")],
    ])


def _details_edit_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📺 Name", callback_data=f"aa_det_f_name_{user_id}"),
            InlineKeyboardButton("📡 Status", callback_data=f"aa_det_f_status_{user_id}"),
        ],
        [
            InlineKeyboardButton("🎬 Total Eps", callback_data=f"aa_det_f_eps_{user_id}"),
            InlineKeyboardButton("🏝 Season", callback_data=f"aa_det_f_season_{user_id}"),
        ],
        [
            InlineKeyboardButton("📚 Season-wise", callback_data=f"aa_det_f_breakdown_{user_id}"),
            InlineKeyboardButton("🎭 Genres", callback_data=f"aa_det_f_genres_{user_id}"),
        ],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"aa_det_back_{user_id}")],
    ])


_DET_FIELD_PROMPTS = {
    "name":      ("📺 Anime ka naam", "Poora sahi naam bhejo."),
    "status":    ("📡 Status", "Jaise `Ongoing` ya `Finished`."),
    "eps":       ("🎬 Total Episodes", "Sirf number bhejo, jaise `24`."),
    "season":    ("🏝 Season", "Season number bhejo, jaise `2`. (Season hatane ke liye `-`)"),
    "breakdown": ("📚 Season-wise", "Jaise `S1: 12 eps, S2: 12 eps`. (Khali karne ke liye `-`)"),
    "genres":    ("🎭 Genres", "Jaise `Action, Comedy, Fantasy`. (Khali karne ke liye `-`)"),
}


async def _show_details_confirm(event, session: dict, user_id: int, edit: bool = True):
    """Details card + [✏️ Edit] [✅ Done]. edit=True ho to usi message ko edit karo."""
    session["step"] = "details_confirm"
    _add_anime_sessions[user_id] = session
    text = _details_card_text(session)
    kb = _details_confirm_kb(user_id)
    if edit:
        try:
            await event.edit(text, reply_markup=kb)
            return
        except Exception as e:
            if "MESSAGE_NOT_MODIFIED" in str(e):
                return
    await event.reply(text, reply_markup=kb)


async def _add_anime_step_details_edit(client: Client, message: Message, session: dict, user_id: int):
    """User ne ✏️ Edit mein se koi field choose kiya tha — ab uski nayi value text mein aayi."""
    field = session.get("edit_field")
    raw = (message.text or "").strip()
    if not field or not raw:
        await message.reply("⚠️ Value text mein bhejo.")
        return
    clear = raw in ("-", "none", "None", "NONE")

    if field == "name":
        if clear:
            await message.reply("⚠️ Naam khali nahi ho sakta.")
            return
        session["anime_name"] = raw
    elif field == "status":
        session["status"] = "" if clear else raw
    elif field == "eps":
        try:
            n = int(raw)
            if n < 0:
                raise ValueError
        except ValueError:
            await message.reply("⚠️ Sirf number do, jaise `24`.")
            return
        session["total_eps"] = n
    elif field == "season":
        if clear:
            session["season"] = None
        else:
            try:
                n = int(raw)
                if n <= 0:
                    raise ValueError
            except ValueError:
                await message.reply("⚠️ Season ke liye number do, jaise `2` (hatane ke liye `-`).")
                return
            session["season"] = n
    elif field == "breakdown":
        session["season_breakdown"] = "" if clear else raw
    elif field == "genres":
        session["genres"] = "" if clear else raw
    else:
        await message.reply("⚠️ Ye field edit nahi ho sakta.")
        return

    session["details_edited"] = True
    session.pop("edit_field", None)
    session["step"] = "details_menu"
    _add_anime_sessions[user_id] = session
    await message.reply(
        _details_card_text(session).rsplit("\n\n", 1)[0] +
        "\n\n✏️ **Aur kuch edit karna hai?** Field choose karo, ya ⬅️ Back.",
        reply_markup=_details_edit_kb(user_id),
    )


async def _show_image_choice(event, session: dict, user_id: int):
    has_image = bool(session.get("image"))
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🤖 Auto Add" if has_image else "🤖 Auto Add (nahi mila)",
            callback_data=f"aa_img_auto_{user_id}",
        )],
        [InlineKeyboardButton("🖼 Custom Add", callback_data=f"aa_img_custom_{user_id}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"aa_cancel_{user_id}")],
    ])
    note = (
        "🤖 **Auto Add** — TMDB se mila 16:9 poster/banner use hoga\n"
        if has_image else
        "🤖 **Auto Add** — TMDB pe clean poster nahi mila\n> ⚠️ _Custom Add use karo_\n"
    )
    await event.reply(
        f"**🖼 Step 3/5 — Update-Channel POST ki pic set karo**\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"> ℹ️ _Ye pic sirf channel post ke liye use hogi._\n\n"
        f"{note}"
        f"🖼 **Custom Add** — khud ek photo bhejo\n\n"
        f"_Cancel karna ho toh `/cancel_add_anime` bhejo._",
        reply_markup=kb,
    )


async def _show_videopic_prompt(event, user_id: int):
    await event.reply(
        "**🎞 Step 4/5 — Video ki pic bhejo (`/setpic` ke liye)**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "> ℹ️ _Ye pic upload hone wali EPISODE VIDEO FILES ke thumbnail ke "
        "liye use hogi — post-pic se ALAG hai._\n\n"
        "Ek photo bhejo — seedha `/setpic` ki tarah save ho jaayegi.\n\n"
        "_Cancel karna ho toh `/cancel_add_anime` bhejo._",
    )


async def _show_dub_choice(event, user_id: int):
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎙 ORG", callback_data=f"aa_dub_org_{user_id}")],
        [InlineKeyboardButton("🎙 FanDub", callback_data=f"aa_dub_fandub_{user_id}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"aa_cancel_{user_id}")],
    ])
    await event.reply(
        "**🎙 Step 5/5 — Audio/Dub type select karo**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "🎙 **ORG** — _Official Hindi dub_\n"
        "🎙 **FanDub** — _Fan-made Hindi dub_\n\n"
        "_Select karte hi baaki quick setup khud maang liya jaayega._",
        reply_markup=kb,
    )


async def _show_interval_choice(event, user_id: int):
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📅 7 Din", callback_data=f"aa_int_7_{user_id}"),
            InlineKeyboardButton("⚡ 1 Din", callback_data=f"aa_int_1_{user_id}"),
        ],
        [InlineKeyboardButton("✏️ Custom", callback_data=f"aa_int_custom_{user_id}")],
        [InlineKeyboardButton("❓ Unknown", callback_data=f"aa_int_unknown_{user_id}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"aa_cancel_{user_id}")],
    ])
    await event.reply(
        "**🗓️ Almost Done — Bas Ek Aakhri Cheez!** 🚀\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Next episode kitne din baad aata hai? _(schedule reminder ke liye)_\n\n"
        "📅 **7 Din** — weekly release\n"
        "⚡ **1 Din** — daily release\n"
        "✏️ **Custom** — khud number set karo\n"
        "❓ **Unknown** — pata nahi; episode post hone ke baad channel pe "
        "*\"More episodes comming soon...\"* dikhega\n\n"
        "_Cancel karna ho toh `/cancel_add_anime` bhejo._",
        reply_markup=kb,
    )


async def _show_link_choice(event, user_id: int):
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 Set Link", callback_data=f"aa_link_set_{user_id}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"aa_cancel_{user_id}")],
    ])
    await event.reply(
        "**🔗 Channel Invite Link**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Ye link *\"Watch & Download\"* button ke liye use hoga.\n\n"
        "🔗 **Set Link** — invite link bhejo (zaruri hai)\n\n"
        "_Cancel karna ho toh `/cancel_add_anime` bhejo._",
        reply_markup=kb,
    )


@Client.on_message(filters.command("add_anime") & filters.private)
async def cmd_add_anime(client: Client, message: Message):
    """/add_anime — button-flow shuru karo (Step 1/5: channel)."""
    if not _is_authorized(message.from_user.id):
        return

    user_id = message.from_user.id
    _add_anime_sessions[user_id] = {"step": "await_start"}

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Set Channel", callback_data=f"aa_setchannel_{user_id}")],
    ])
    await message.reply(
        "🌟 **➕ Add New Anime** 🌟\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "5 aasaan steps mein set ho jaayega — _channel, naam, post-pic, "
        "video-pic aur audio/dub_. Sab kuch button se. 🚀\n\n"
        "> ⚠️ **Note:** Jo channel add karna hai, usme bot ka **admin** hona zaruri hai.\n\n"
        "_Cancel karna ho toh `/cancel_add_anime` bhejo._",
        reply_markup=kb,
    )


@Client.on_message(filters.command("cancel_add_anime") & filters.private)
async def cmd_cancel_add_anime(client: Client, message: Message):
    if not _is_authorized(message.from_user.id):
        return
    user_id = message.from_user.id
    if _add_anime_sessions.pop(user_id, None):
        await message.reply("❌ Cancelled.")
    else:
        await message.reply("Koi active `/add_anime` session nahi hai.")


# ── Step handlers (text-driven steps) ──────────────────────────

async def _add_anime_step_channel(client: Client, message: Message, session: dict, user_id: int):
    channel_id = None

    if _fwd_chat(message):
        channel_id = _fwd_chat(message).id
    else:
        text = (message.text or "").strip()
        try:
            channel_id = int(text)
        except ValueError:
            await message.reply(
                "⚠️ Channel ID samajh nahi aayi.\n\n"
                "Channel ki ID do (`-100xxxxxxxxx`) ya us channel ka koi bhi "
                "message yahan forward karo."
            )
            return

    try:
        chat = await client.get_chat(channel_id)
        channel_title = chat.title
    except Exception as e:
        await message.reply(f"❌ Channel nahi mila: `{e}`\n\nBot ko channel mein admin banao pehle.")
        return

    try:
        bot_me = await client.get_me()
        member = await client.get_chat_member(channel_id, bot_me.id)
        if member.status.name not in ["ADMINISTRATOR", "OWNER"]:
            await message.reply(f"❌ Bot `{channel_title}` mein admin nahi hai!")
            return
    except Exception as e:
        await message.reply(f"❌ Admin check fail: `{e}`")
        return

    session["channel_id"] = channel_id
    session["channel_title"] = channel_title
    session["step"] = "name_choice"
    _add_anime_sessions[user_id] = session

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🤖 Auto Add", callback_data=f"aa_name_auto_{user_id}")],
        [InlineKeyboardButton("✍️ Manual Add", callback_data=f"aa_name_manual_{user_id}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"aa_cancel_{user_id}")],
    ])
    await message.reply(
        f"✅ **Channel:** {channel_title}\n\n"
        f"**📝 Step 2/5 — Anime ka naam kaise set karna hai?**\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🤖 **Auto Add** — channel ke naam (\"_{channel_title}_\") se TMDB pe "
        f"anime dhoondega, match milte hi wahi naam save ho jaayega\n"
        f"✍️ **Manual Add** — khud se poora sahi naam type karo\n\n"
        f"_Cancel karna ho toh `/cancel_add_anime` bhejo._",
        reply_markup=kb,
    )


async def _add_anime_step_name_manual(client: Client, message: Message, session: dict, user_id: int):
    anime_name = (message.text or "").strip()
    if not anime_name:
        await message.reply("⚠️ Anime ka naam do.")
        return

    session["anime_name"] = anime_name

    status_msg = await message.reply("🔎 TMDB se anime ki details dhoondh raha hoon...")
    fetched = None
    try:
        fetched = await fetch_anime_details(anime_name)
    except Exception as e:
        LOGGER.warning(f"[AddAnime] fetch_anime_details error: {e}")

    _apply_fetched_details(session, fetched)
    # Edit / Done — user galat details yahin sahi kar sakta hai
    await _show_details_confirm(status_msg, session, user_id, edit=True)


async def _add_anime_step_interval(client: Client, message: Message, session: dict, user_id: int):
    """Sirf 'interval_custom' step ke liye — user ne ✏️ Custom choose kiya hai."""
    text = (message.text or "").strip()
    try:
        interval_days = int(text)
        if interval_days <= 0:
            raise ValueError
    except ValueError:
        await message.reply("⚠️ Sirf ek positive number do, jaise `10`.")
        return

    session["interval_days"] = interval_days
    session["step"] = "link_choice"
    _add_anime_sessions[user_id] = session

    await message.reply(f"✅ **Interval:** {interval_days} din")
    await _show_link_choice(message, user_id)


async def _add_anime_step_link(client: Client, message: Message, session: dict, user_id: int):
    """Sirf 'link_manual' step ke liye — user ne 🔗 Set Link choose kiya hai."""
    text = (message.text or "").strip()
    if not text.startswith("http"):
        await message.reply("⚠️ Valid link do, jaise `https://t.me/+xxxxxxxxxx`.")
        return

    from ..utils.multi_mode import is_multi
    links = list(session.get("channel_links") or [])
    links.append(text)
    session["channel_links"] = links
    session["channel_link"] = links[0]

    # Multi mode: Link 1 → Channel 01, Link 2 → Channel 02 ... — aur links maango
    if await is_multi():
        from .update_channel import _get_update_channels
        chans = await _get_update_channels()
        max_links = max(2, len(chans))
        if len(links) < max_links:
            nxt = len(links) + 1
            ch_hint = ""
            if nxt - 1 < len(chans):
                ch_hint = f" — {chans[nxt - 1].get('channel_title', '')}"
            _add_anime_sessions[user_id] = session
            await message.reply(
                f"✅ **Link {len(links)} save ho gaya** (Channel {len(links):02d})\n\n"
                f"Ab **Link {nxt}** bhejo (Channel {nxt:02d}{ch_hint}),\n"
                f"ya ✅ Done dabao agar bas itne links kaafi hain\n"
                f"_(jis channel ka link nahi doge, usme Link 1 jaayega)_",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Done — bas itne links", callback_data=f"aa_ldone_{user_id}")],
                    [InlineKeyboardButton("❌ Cancel", callback_data=f"aa_cancel_{user_id}")],
                ]),
            )
            return

    _add_anime_sessions.pop(user_id, None)
    await _finalize_add_anime(client, message, session)


async def _finalize_add_anime(client: Client, message: Message, session: dict, user_id: int = None):
    """Session complete — anime_monitor_list + update_post_map +
    episode_schedule_list, teeno ek saath save karo."""
    user_id = user_id or message.from_user.id
    channel_id = session["channel_id"]
    channel_title = session["channel_title"]
    anime_name = session["anime_name"]
    channel_link = session.get("channel_link", "")
    interval_days = session.get("interval_days", 0)
    audio = session.get("audio", "")
    genres = session.get("genres", "")
    image = session.get("image", "")
    video_pic = session.get("video_pic", "")
    season = session.get("season")
    total_eps = session.get("total_eps", 0)

    # ── 1) RTI auto-monitor list ──
    anime_list = await _get_anime_list()
    for entry in anime_list:
        if (entry.get('channel_id') == channel_id and
                entry.get('anime_name', '').lower() == anime_name.lower()):
            await message.reply(f"⚠️ Ye already monitor list mein hai!\n\n📺 **{anime_name}** → `{channel_title}`")
            return
    anime_list.append({
        'channel_id':    channel_id,
        'channel_title': channel_title,
        'anime_name':    anime_name,
        'hashtag':       '',
        'channel_link':  channel_link,
    })
    await _save_anime_list(anime_list)

    # ── 2) update_post_map entry (jo pehle /update_post 5-step karta tha) ──
    _get_post_map, _save_post_map = _get_update_post_fns()
    post_map = await _get_post_map()
    post_entry = {
        "display_name": anime_name,
        "invite_link":  channel_link,
        "audio":        audio,
        "genres":       genres,
        "image":        image,
    }
    channel_links = [l for l in (session.get("channel_links") or []) if l]
    if len(channel_links) > 1:      # Multi mode: Link 1 → Channel 01, Link 2 → Channel 02 ...
        post_entry["invite_links"] = channel_links
    post_map[anime_name.lower().strip()] = post_entry
    await _save_post_map(post_map)

    # ── 2b) Video-pic (Step 4/5) ko `/setpic <anime_name>` ki tarah save
    #        karo — taaki is anime ki uploaded episode-files pe wahi
    #        auto-thumbnail lage. Ye POST pic (image) se ALAG pic hai ──
    setpic_saved = False
    if video_pic:
        setpic_saved = await _register_setpic_from_url(user_id, anime_name, video_pic)

    # ── 3) episode schedule (jo pehle /schedule karta tha) ──
    _get_schedule_list, _save_schedule_list = _get_schedule_list_fns()
    slist = await _get_schedule_list()
    for entry in slist:
        if _normalize(entry.get('anime_name', '')) == _normalize(anime_name):
            entry['interval_days'] = interval_days
            entry['total_eps'] = total_eps
            break
    else:
        slist.append({
            'anime_name':     anime_name,
            'interval_days':  interval_days,
            'total_eps':      total_eps,
        })
    await _save_schedule_list(slist)

    image_line = (
        "🖼 **Post Pic:** ✅ set (channel post ke liye)\n" if image
        else "🖼 **Post Pic:** ⚠️ nahi mila — `/update_post_list` se add karo\n"
    )
    season_breakdown = session.get("season_breakdown", "")
    if season:
        eps_str = f"{total_eps} (Season {season})" if total_eps else "— (baad mein pata chalega)"
    else:
        eps_str = f"{total_eps} episodes" if total_eps else "— (baad mein pata chalega)"
    season_line = f"📚 **Season-wise:** {season_breakdown}\n" if season_breakdown else ""
    setpic_line = (
        "📌 **Video Pic (`/setpic`):** ✅ saved\n" if setpic_saved
        else "📌 **Video Pic (`/setpic`):** ⚠️ save nahi ho paaya — `/setpic " + anime_name + "` manually karo\n"
    )
    interval_str = "❓ Unknown" if interval_days == "unknown" else f"{interval_days} din"
    if len(channel_links) > 1:
        link_summary = "".join(
            f"🔗 **Link {i} (Channel {i:02d}):** {l}\n" for i, l in enumerate(channel_links, 1)
        )
    else:
        link_summary = f"🔗 **Link:** {channel_link or '—'}\n"
    await message.reply(
        f"🎉 **Anime Fully Added!** 🎉\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📺 **Anime:** {anime_name}\n"
        f"📢 **Channel:** {channel_title}\n"
        f"🎬 **Total Episodes:** {eps_str}\n"
        f"{season_line}"
        f"🎙 **Audio:** {audio or 'Hindi ORG'}\n"
        f"🎭 **Genres:** {genres or '—'}\n"
        f"{image_line}"
        f"{setpic_line}"
        f"📅 **Next Episode In:** {interval_str}\n"
        f"{link_summary}"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"> ✨ _Monitor + Update Post + Schedule — teeno set ho gaye! "
        f"Ab uploads automatic honge_ 🚀"
    )


# ── Button callbacks ──────────────────────────────────────────
@Client.on_callback_query(filters.regex(r"^aa_"))
async def add_anime_callbacks(client: Client, cb: CallbackQuery):
    """/add_anime button-flow ke saare callbacks."""
    data = cb.data
    user_id = cb.from_user.id

    if not _is_authorized(user_id):
        await cb.answer("❌ Authorized nahi ho!", show_alert=True)
        return

    parts = data.split("_")
    try:
        owner_id = int(parts[-1])
    except (ValueError, IndexError):
        await cb.answer()
        return

    if user_id != owner_id:
        await cb.answer("❌ Ye tumhara nahi hai!", show_alert=True)
        return

    # ── aa_cancel_<uid> ──
    if data.startswith("aa_cancel_"):
        _add_anime_sessions.pop(owner_id, None)
        await cb.answer("❌ Cancelled")
        try:
            await cb.message.edit("❌ **Cancelled.**")
        except Exception:
            pass
        return

    session = _add_anime_sessions.get(owner_id)
    if session is None:
        await cb.answer("⚠️ Session expire ho gaya, /add_anime dobara chalao.", show_alert=True)
        return

    # ── aa_setchannel_<uid> ──
    if data.startswith("aa_setchannel_"):
        session["step"] = "channel"
        _add_anime_sessions[owner_id] = session
        await cb.answer()
        try:
            await cb.message.edit(
                "**📢 Step 1/5 — Channel batao**\n"
                "━━━━━━━━━━━━━━━━━━━━\n\n"
                "Channel ki ID bhejo (`-100xxxxxxxxx`) *ya* us channel ka koi bhi "
                "message yahan forward kar do.\n\n"
                "> ⚠️ _Bot us channel mein admin hona chahiye._\n\n"
                "_Cancel karna ho toh `/cancel_add_anime` bhejo._"
            )
        except Exception:
            pass
        return

    # ── aa_name_auto_<uid> / aa_name_manual_<uid> ──
    if data.startswith("aa_name_"):
        if session.get("step") != "name_choice":
            await cb.answer("⚠️ Ye step ab active nahi hai.", show_alert=True)
            return
        mode = parts[2]

        if mode == "manual":
            session["step"] = "name_manual"
            _add_anime_sessions[owner_id] = session
            await cb.answer()
            try:
                await cb.message.edit(
                    "**✍️ Step 2/5 — Anime ka poora aur bilkul sahi naam do**\n"
                    "━━━━━━━━━━━━━━━━━━━━\n\n"
                    "_Isi naam se genres aur poster TMDB se auto-fetch honge._\n\n"
                    "**Example:** `Fullmetal Alchemist: Brotherhood`\n\n"
                    "_Cancel karna ho toh `/cancel_add_anime` bhejo._"
                )
            except Exception:
                pass
            return

        # mode == "auto" — channel ke naam se TMDB pe search karo
        channel_title = session.get("channel_title", "")
        await cb.answer()
        try:
            await cb.message.edit(f"🔎 Channel naam **\"{channel_title}\"** se TMDB pe anime dhoondh raha hoon...")
        except Exception:
            pass

        fetched = None
        try:
            fetched = await fetch_anime_details(channel_title)
        except Exception as e:
            LOGGER.warning(f"[AddAnime] auto-name fetch error: {e}")

        if not fetched:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✍️ Manual Add", callback_data=f"aa_name_manual_{owner_id}")],
                [InlineKeyboardButton("❌ Cancel", callback_data=f"aa_cancel_{owner_id}")],
            ])
            try:
                await cb.message.edit(
                    f"❌ **\"{channel_title}\"** naam se TMDB pe koi anime match nahi mila.\n\n"
                    f"> ✍️ Manual Add try karo — anime ka poora sahi naam khud type karo.",
                    reply_markup=kb,
                )
            except Exception:
                pass
            return

        _apply_fetched_details(session, fetched)
        session["anime_name"] = fetched["matched_name"]

        # Edit / Done — user galat details yahin sahi kar sakta hai
        await _show_details_confirm(cb.message, session, owner_id, edit=True)
        return

    # ── aa_det_* : TMDB details ka Edit / Done ──
    if data.startswith("aa_det_"):
        sub = parts[2]          # edit | done | back | f
        if session.get("step") not in ("details_confirm", "details_menu", "details_edit"):
            await cb.answer("⚠️ Ye step ab active nahi hai.", show_alert=True)
            return

        if sub == "edit":
            session["step"] = "details_menu"
            _add_anime_sessions[owner_id] = session
            await cb.answer()
            try:
                await cb.message.edit(
                    _details_card_text(session).rsplit("\n\n", 1)[0] +
                    "\n\n✏️ **Kya edit karna hai?** Field choose karo.",
                    reply_markup=_details_edit_kb(owner_id),
                )
            except Exception:
                pass
            return

        if sub == "back":
            await cb.answer()
            await _show_details_confirm(cb.message, session, owner_id, edit=True)
            return

        if sub == "f":
            field = parts[3]
            if field not in _DET_FIELD_PROMPTS:
                await cb.answer()
                return
            session["edit_field"] = field
            session["step"] = "details_edit"
            _add_anime_sessions[owner_id] = session
            label, hint = _DET_FIELD_PROMPTS[field]
            await cb.answer()
            try:
                await cb.message.edit(
                    f"**✏️ {label} edit karo**\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n\n"
                    f"{hint}\n\n"
                    f"_Cancel karna ho toh `/cancel_add_anime` bhejo._"
                )
            except Exception:
                pass
            return

        if sub == "done":
            session.pop("edit_field", None)
            session["step"] = "image_choice"
            _add_anime_sessions[owner_id] = session
            await cb.answer("✅ Details save ho gaye")
            try:
                await cb.message.edit(
                    _details_card_text(session).rsplit("\n\n", 1)[0] + "\n\n✅ **Details confirmed.**"
                )
            except Exception:
                pass
            await _show_image_choice(cb.message, session, owner_id)
            return

        await cb.answer()
        return

    # ── aa_img_auto_<uid> / aa_img_custom_<uid> ──
    if data.startswith("aa_img_"):
        if session.get("step") != "image_choice":
            await cb.answer("⚠️ Ye step ab active nahi hai.", show_alert=True)
            return
        mode = parts[2]

        if mode == "auto":
            if not session.get("image"):
                await cb.answer("⚠️ TMDB se koi image nahi mila — Custom Add try karo!", show_alert=True)
                return
            session["step"] = "video_pic"
            _add_anime_sessions[owner_id] = session
            await cb.answer("✅ TMDB poster use hoga")
            try:
                await cb.message.edit("✅ **Post Pic:** TMDB se auto set ho gaya (16:9 banner).")
            except Exception:
                pass
            await _show_videopic_prompt(cb.message, owner_id)
            return

        # mode == "custom"
        session["step"] = "image_custom"
        _add_anime_sessions[owner_id] = session
        await cb.answer()
        try:
            await cb.message.edit(
                "**Step 3/5 — Update-channel POST ki pic bhejo:**\n\n"
                "_Photo bhejo, caption ki zaroorat nahi._\n\n"
                "_Cancel karna ho toh `/cancel_add_anime` bhejo._"
            )
        except Exception:
            pass
        return

    # ── aa_dub_org_<uid> / aa_dub_fandub_<uid> ──
    if data.startswith("aa_dub_"):
        if session.get("step") != "dub_choice":
            await cb.answer("⚠️ Ye step ab active nahi hai.", show_alert=True)
            return
        mode = parts[2]
        session["audio"] = "Hindi ORG" if mode == "org" else "Hindi FanDub"
        session["step"] = "interval_choice"
        _add_anime_sessions[owner_id] = session
        await cb.answer(f"✅ {session['audio']}")
        try:
            await cb.message.edit(f"✅ **Audio:** {session['audio']}")
        except Exception:
            pass
        await _show_interval_choice(cb.message, owner_id)
        return

    # ── aa_int_7_<uid> / aa_int_1_<uid> / aa_int_custom_<uid> / aa_int_unknown_<uid> ──
    if data.startswith("aa_int_"):
        if session.get("step") != "interval_choice":
            await cb.answer("⚠️ Ye step ab active nahi hai.", show_alert=True)
            return
        mode = parts[2]

        if mode == "custom":
            session["step"] = "interval_custom"
            _add_anime_sessions[owner_id] = session
            await cb.answer()
            try:
                await cb.message.edit(
                    "**✏️ Custom Interval**\n\n"
                    "Kitne din baad next episode aata hai? Number bhejo (jaise `10`).\n\n"
                    "_Cancel karna ho toh `/cancel_add_anime` bhejo._"
                )
            except Exception:
                pass
            return

        if mode == "unknown":
            session["interval_days"] = "unknown"
            session["step"] = "link_choice"
            _add_anime_sessions[owner_id] = session
            await cb.answer("✅ Unknown")
            try:
                await cb.message.edit(
                    "✅ **Interval:** Unknown\n\n"
                    "> ℹ️ _Episode post hone ke baad channel pe \"More episodes "
                    "comming soon...\" dikhega._"
                )
            except Exception:
                pass
            await _show_link_choice(cb.message, owner_id)
            return

        # mode == "7" ya "1"
        interval_days = int(mode)
        session["interval_days"] = interval_days
        session["step"] = "link_choice"
        _add_anime_sessions[owner_id] = session
        await cb.answer(f"✅ {interval_days} din")
        try:
            await cb.message.edit(f"✅ **Interval:** {interval_days} din")
        except Exception:
            pass
        await _show_link_choice(cb.message, owner_id)
        return

    # ── aa_ldone_<uid> — multi mode: bas itne links, ab finalize ──
    if data.startswith("aa_ldone_"):
        if session.get("step") != "link_manual" or not session.get("channel_links"):
            await cb.answer("⚠️ Ye step ab active nahi hai.", show_alert=True)
            return
        _add_anime_sessions.pop(owner_id, None)
        await cb.answer("✅ Links save ho gaye")
        try:
            await cb.message.edit(
                f"✅ **{len(session['channel_links'])} link(s) set.**"
            )
        except Exception:
            pass
        await _finalize_add_anime(client, cb.message, session, user_id=owner_id)
        return

    # ── aa_link_set_<uid> ── (Skip button removed — link mandatory hai)
    if data.startswith("aa_link_"):
        if session.get("step") != "link_choice":
            await cb.answer("⚠️ Ye step ab active nahi hai.", show_alert=True)
            return
        mode = parts[2]

        # mode == "set" (Skip button removed — link ab mandatory hai)
        session["step"] = "link_manual"
        _add_anime_sessions[owner_id] = session
        await cb.answer()
        try:
            from ..utils.multi_mode import is_multi as _is_multi
            _hint = (
                "\n🔀 **Multi Mode ON** — ye **Link 1 (Channel 01)** hai. Iske baad Link 2, "
                "Link 3... bhi add kar paoge.\n"
                if await _is_multi() else ""
            )
            await cb.message.edit(
                "**🔗 Channel ka invite link bhejo:**\n\n"
                "**Example:** `https://t.me/+xxxxxxxxxx`\n"
                f"{_hint}\n"
                "_Cancel karna ho toh `/cancel_add_anime` bhejo._"
            )
        except Exception:
            pass
        return

    await cb.answer()


# ── Photo handler — "image_custom" (post pic) aur "video_pic"
#    (setpic wali pic) — dono steps ke liye ─────────────────────
@Client.on_message(filters.photo & filters.private, group=0)
async def add_anime_photo_input(client: Client, message: Message):
    if not message.from_user:
        raise ContinuePropagation

    user_id = message.from_user.id
    session = _add_anime_sessions.get(user_id)
    step = session.get("step") if session else None
    if not session or not _is_authorized(user_id) or step not in ("image_custom", "video_pic"):
        raise ContinuePropagation

    if step == "image_custom":
        session["image"] = message.photo.file_id
        session["step"] = "video_pic"
        _add_anime_sessions[user_id] = session
        await message.reply("✅ **Post Pic:** custom image saved!")
        await _show_videopic_prompt(message, user_id)
        raise StopPropagation

    # step == "video_pic"
    session["video_pic"] = message.photo.file_id
    session["step"] = "dub_choice"
    _add_anime_sessions[user_id] = session
    await message.reply("✅ **Video Pic (`/setpic`):** saved!")
    await _show_dub_choice(message, user_id)
    raise StopPropagation


# ── Session router — sabse pehle chalta hai, apni session na ho toh
#    aage baaki handlers ke liye chhod deta hai ──
@Client.on_message(filters.private, group=0)
async def add_anime_flow_router(client: Client, message: Message):
    if not message.from_user:
        raise ContinuePropagation

    user_id = message.from_user.id
    session = _add_anime_sessions.get(user_id)
    if not session or not _is_authorized(user_id):
        raise ContinuePropagation

    text = (message.text or "").strip()

    if text.lower() in ("/cancel_add_anime", "cancel"):
        _add_anime_sessions.pop(user_id, None)
        await message.reply("❌ Cancelled.")
        raise StopPropagation

    # Channel-forward step ke alawa har jagah text chahiye hota hai —
    # agar user beech mein koi aur command chala de toh session drop karo.
    if text.startswith("/"):
        _add_anime_sessions.pop(user_id, None)
        raise ContinuePropagation

    step = session.get("step")

    if step == "channel":
        await _add_anime_step_channel(client, message, session, user_id)
        raise StopPropagation
    if step == "name_manual":
        await _add_anime_step_name_manual(client, message, session, user_id)
        raise StopPropagation
    if step == "interval_custom":
        await _add_anime_step_interval(client, message, session, user_id)
        raise StopPropagation
    if step == "link_manual":
        await _add_anime_step_link(client, message, session, user_id)
        raise StopPropagation
    if step == "details_edit":
        await _add_anime_step_details_edit(client, message, session, user_id)
        raise StopPropagation
    if step in ("image_custom", "video_pic"):
        # Photos yahan nahi — dedicated add_anime_photo_input (upar) handle
        # karta hai. Sirf stray text ko yahan nudge karo.
        if message.text:
            await message.reply(
                "⚠️ Image bhejo (photo), text nahi.\n\n"
                "_Cancel karna ho toh `/cancel_add_anime` bhejo._"
            )
            raise StopPropagation
        raise ContinuePropagation
    if step in ("await_start", "name_choice", "details_confirm", "details_menu",
                "image_choice", "dub_choice", "interval_choice", "link_choice"):
        if message.text:
            await message.reply("⬆️ Upar diye gaye buttons mein se ek option choose karo.")
        raise StopPropagation

    raise ContinuePropagation



# ─────────────────────────────────────────────
#  Paginated anime list — ab sirf /del_anime is se render hota hai.
#  (/list_anime niche button-panel style use karta hai, _show_list_anime_panel)
#
#  PEHLE: poori anime_list ek hi message mein bheji jaati thi. List badi ho
#  jaane par Telegram [400 MESSAGE_TOO_LONG] / [400 ENTITY_BOUNDS_INVALID]
#  de deta tha (4096 char limit + bold/code markdown entities corrupt ho
#  jaate the) — isliye command "kaam nahi kar raha tha".
#  AB: hamesha max ANIME_PAGE_SIZE entries ek page mein, Prev/Next buttons
#  se navigate karo.
# ─────────────────────────────────────────────
ANIME_PAGE_SIZE = 10


def _esc(value) -> str:
    """
    Saare dynamic fields (anime_name/channel_title/hashtag/link/monitor
    channel title) yahan se hokar jaana chahiye.

    PEHLE do escaping attempts Markdown (parse_mode default) ke saath kiye
    gaye the — pehle raw *, _, `, [ ko backslash-escape kiya, phir backtick
    ko alag se handle kiya. Dono baar crash wapas aaya (/list_anime AUR
    /del_anime dono mein), kyunki Pyrofork ka Markdown tokenizer bahut saari
    edge cases mein (nested delimiters, fixed-width spans, wgera) predictable
    tarike se escape hone hi nahi deta — chahe kitna bhi escape karo, koi na
    koi character combination bach jaata hai jo entity offsets todh deta hai.

    FIX: ab is poore anime-list/monitor section ke har message mein
    parse_mode=ParseMode.HTML use ho raha hai. HTML mode mein escaping rules
    fixed aur simple hain — sirf `<`, `>`, `&` ko escape karna hota hai
    (html.escape() yahi karta hai), baaki KOI bhi character (*, _, `, [, ~,
    |, kuch bhi) literal reh jaata hai, kabhi entity nahi bantа. Isliye ab
    yeh channel title/anime name mein chahe kuch bhi ho, crash structurally
    hi possible nahi hai.
    """
    if not value:
        return "—"
    return html.escape(str(value), quote=False)


def _render_anime_list_page(anime_list: list, page: int, mc_text: str, mode: str):
    """
    anime_list ka ek page (ANIME_PAGE_SIZE items) + pagination buttons
    banao. mode = "list" (/list_anime, full detail) ya "del" (/del_anime
    bina number ke, compact). Return (text, InlineKeyboardMarkup | None).
    Numbering hamesha FULL list ke absolute index pe based hai, taaki
    `/del_anime <number>` kisi bhi page se sahi kaam kare.

    NOTE: text ab HTML entities use karta hai (<b>, <code>) — is function ka
    output hamesha parse_mode=ParseMode.HTML ke saath hi bhejo/edit karo.
    """
    total = len(anime_list)
    total_pages = max(1, (total + ANIME_PAGE_SIZE - 1) // ANIME_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    start = page * ANIME_PAGE_SIZE
    chunk = anime_list[start:start + ANIME_PAGE_SIZE]

    header = "📋 <b>Registered Anime</b>" if mode == "list" else "🗑️ <b>Konsa remove karna hai?</b>"
    text = f"📡 <b>Monitor:</b> {mc_text}\n\n{header}\n━━━━━━━━━━━━━━━━━━━━\n\n"

    for i, entry in enumerate(chunk, start + 1):
        name = _esc(entry.get('anime_name', 'Unknown'))
        ch_title = _esc(entry.get('channel_title', 'Unknown'))
        if mode == "list":
            ch_id = entry.get('channel_id', 'N/A')
            hashtag = _esc(entry.get('hashtag', ''))
            link = _esc(entry.get('channel_link', ''))
            text += (
                f"<b>{i}.</b> 📺 {name}\n"
                f"   📢 {ch_title} (<code>{ch_id}</code>)\n"
                f"   🏷️ {hashtag} | 🔗 {link}\n\n"
            )
        else:
            text += f"<b>{i}.</b> {name} → {ch_title}\n"

    text += (
        f"\n━━━━━━━━━━━━━━━━━━━━\n"
        f"Page <b>{page + 1}/{total_pages}</b> | Total: <b>{total}</b>\n\n"
        f"🗑️ Remove: <code>/del_anime &lt;number&gt;</code>"
    )

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"anime_pg_{mode}_{page - 1}"))
    nav_row.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="anime_pg_noop"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"anime_pg_{mode}_{page + 1}"))

    markup = InlineKeyboardMarkup([nav_row]) if len(nav_row) > 1 else None
    return text, markup


async def _monitor_channel_text(client: Client) -> str:
    """
    Monitor channel ka display text banao — list/del dono handlers use karte
    hain. HTML mode ke liye title ko html.escape() se hokar <code> span mein
    daala jaata hai — is baar backtick, asterisk, underscore, kuch bhi ho
    title mein, entity kabhi nahi tootega (HTML escaping position-independent
    hai, Markdown code-span jaisi koi ambiguity nahi).
    """
    monitor_ch = await _get_monitor_channel()
    if not monitor_ch:
        return "❌ Set nahi — use <code>/set_monitor</code>"
    try:
        mc = await client.get_chat(monitor_ch)
        return f"✅ <code>{_esc(mc.title)}</code> (<code>{monitor_ch}</code>)"
    except Exception:
        return f"⚠️ ID: <code>{monitor_ch}</code> (access error)"


# ─────────────────────────────────────────────
#  /list_anime — button-style panel (/update_post_list jaisa)
#
#  PEHLE: har anime raw message TEXT mein **bold** ke saath likha jaata
#  tha. Woh MESSAGE_TOO_LONG toh fix ho gaya tha, lekin _monitor_channel_text
#  ka channel title kabhi escape nahi hua — ek stray *, _ ya ` waale title
#  ne poore message ke Markdown entities todh diye (ENTITY_BOUNDS_INVALID).
#  Do escaping attempts ke baad bhi Markdown mode mein crash wapas aata raha
#  (/list_anime AUR /del_anime dono mein) — Pyrofork ka Markdown tokenizer
#  bahut edge cases mein predictable escaping allow hi nahi karta.
#  AB: is poore panel mein parse_mode=ParseMode.HTML use hota hai (fixed,
#  simple escaping rules — sirf <, >, & — koi ambiguity nahi), aur har
#  anime ek BUTTON label hai jo kabhi parse hi nahi hota. Dono wajah se ab
#  crash structurally hi possible nahi hai, naam mein kuch bhi ho.
# ─────────────────────────────────────────────
async def _show_list_anime_panel(client: Client, event, user_id: int, page: int, is_new: bool):
    anime_list = await _get_anime_list()
    mc_text = await _monitor_channel_text(client)

    if not anime_list:
        text = (
            f"📡 <b>Monitor Channel:</b> {mc_text}\n\n"
            f"📋 Koi anime registered nahi hai!\n\n"
            f"Add karo: <code>/add_anime</code>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔙 Customise Menu", callback_data="cmz:menu")],
            [InlineKeyboardButton("❌ Close", callback_data="closeMeh")],
        ])
        if is_new:
            await event.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:
            try:
                await event.edit(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        return

    total = len(anime_list)
    total_pages = max(1, (total + ANIME_PAGE_SIZE - 1) // ANIME_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * ANIME_PAGE_SIZE
    end = min(start + ANIME_PAGE_SIZE, total)

    rows = []
    for idx in range(start, end):
        entry = anime_list[idx]
        name = entry.get('anime_name', 'Unknown')
        ch_title = entry.get('channel_title', 'Unknown')
        label = f"{idx + 1}. 📺 {name} → {ch_title}"
        if len(label) > 50:
            label = label[:47] + "…"
        rows.append([InlineKeyboardButton(label, callback_data=f"alist_open_{idx}_{user_id}_{page}")])

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"alist_page_{page - 1}_{user_id}"))
    nav_row.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"alist_noop_{user_id}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"alist_page_{page + 1}_{user_id}"))
    rows.append(nav_row)
    rows.append([InlineKeyboardButton("🔙 Customise Menu", callback_data="cmz:menu")])
    rows.append([InlineKeyboardButton("❌ Close", callback_data="closeMeh")])

    kb = InlineKeyboardMarkup(rows)
    text = (
        f"📡 <b>Monitor:</b> {mc_text}\n\n"
        f"📋 <b>Registered Anime ({total})</b>\n"
        f"<i>Kisi bhi anime pe tap karke detail dekho ya delete karo.</i>\n\n"
        f"➕ Naya anime: <code>/add_anime</code>"
    )

    if is_new:
        await event.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
    else:
        try:
            await event.edit(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass


async def _show_anime_detail(client: Client, event, user_id: int, idx: int, page: int):
    """
    Single anime ka detail view. HTML mode + html.escape() — chahe
    name/channel/hashtag/link mein kuch bhi character ho, entity crash
    structurally possible nahi hai.
    """
    anime_list = await _get_anime_list()

    if idx < 0 or idx >= len(anime_list):
        await _show_list_anime_panel(client, event, user_id, page, is_new=False)
        return

    entry = anime_list[idx]
    name = _esc(entry.get('anime_name', 'Unknown'))
    ch_title = _esc(entry.get('channel_title', 'Unknown'))
    ch_id = entry.get('channel_id', 'N/A')
    hashtag = _esc(entry.get('hashtag', ''))
    link = _esc(entry.get('channel_link', ''))

    text = (
        f"📺 <b>Anime Detail</b>\n\n"
        f"<b>Name:</b> <code>{name}</code>\n"
        f"<b>Channel:</b> <code>{ch_title}</code> (<code>{ch_id}</code>)\n"
        f"<b>Hashtag:</b> <code>{hashtag}</code>\n"
        f"<b>Link:</b> <code>{link}</code>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🗑️ Delete Anime", callback_data=f"alist_del_{idx}_{user_id}_{page}")],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"alist_back_{page}_{user_id}")],
    ])

    try:
        await event.edit(text, reply_markup=kb, parse_mode=ParseMode.HTML)
    except Exception as e:
        LOGGER.warning(f"[AutoMonitor] _show_anime_detail edit error: {e}")


@Client.on_message(filters.command("list_anime") & filters.private)
async def cmd_list_anime(client: Client, message: Message):
    if not _is_authorized(message.from_user.id):
        return

    # Ab Auto-Monitor list + Main Channel Post list ek hi "Anime Manager" panel hai
    from .anime_manager import show_list as _am_list
    await _am_list(client, message, 0, is_new=True)


# ─────────────────────────────────────────────
#  /list_anime panel ke callbacks (alist_*) — /update_post_list (upe_*) jaisa
# ─────────────────────────────────────────────
@Client.on_callback_query(filters.regex(r"^alist_"))
async def anime_list_panel_callbacks(client: Client, cb: CallbackQuery):
    data = cb.data
    user_id = cb.from_user.id

    if not _is_authorized(user_id):
        await cb.answer("⛔ Permission nahi hai.", show_alert=True)
        return

    # ── alist_noop_<uid> — page indicator, sirf display ──
    if data.startswith("alist_noop_"):
        await cb.answer()
        return

    # ── alist_page_<page>_<uid> ──
    if data.startswith("alist_page_"):
        parts = data.split("_")
        try:
            page = int(parts[2])
            owner_id = int(parts[3])
        except (ValueError, IndexError):
            await cb.answer()
            return
        if user_id != owner_id:
            await cb.answer("❌ Ye tumhara nahi hai!", show_alert=True)
            return
        await cb.answer()
        await _show_list_anime_panel(client, cb.message, owner_id, page, is_new=False)
        return

    # ── alist_open_<idx>_<uid>_<page> ──
    if data.startswith("alist_open_"):
        parts = data.split("_")
        try:
            idx = int(parts[2])
            owner_id = int(parts[3])
            page = int(parts[4]) if len(parts) > 4 else 0
        except (ValueError, IndexError):
            await cb.answer()
            return
        if user_id != owner_id:
            await cb.answer("❌ Ye tumhara nahi hai!", show_alert=True)
            return
        await cb.answer()
        await _show_anime_detail(client, cb.message, owner_id, idx, page)
        return

    # ── alist_del_<idx>_<uid>_<page> — delete ka confirm screen ──
    if data.startswith("alist_del_"):
        parts = data.split("_")
        try:
            idx = int(parts[2])
            owner_id = int(parts[3])
            page = int(parts[4]) if len(parts) > 4 else 0
        except (ValueError, IndexError):
            await cb.answer()
            return
        if user_id != owner_id:
            await cb.answer("❌ Ye tumhara nahi hai!", show_alert=True)
            return
        anime_list = await _get_anime_list()
        if idx < 0 or idx >= len(anime_list):
            await cb.answer("❌ Anime nahi mila!", show_alert=True)
            await _show_list_anime_panel(client, cb.message, owner_id, page, is_new=False)
            return
        entry = anime_list[idx]
        await cb.answer()
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Haan, delete", callback_data=f"alist_delok_{idx}_{owner_id}_{page}"),
            InlineKeyboardButton("❌ Nahi", callback_data=f"alist_open_{idx}_{owner_id}_{page}"),
        ]])
        try:
            await cb.message.edit(
                f"🗑️ <b>Anime delete kar du?</b>\n\n"
                f"📺 {_esc(entry.get('anime_name'))}\n"
                f"📢 {_esc(entry.get('channel_title'))}\n\n"
                f"Iske baad is anime ke naye episodes auto-upload nahi honge.",
                reply_markup=kb, parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            LOGGER.warning(f"[AutoMonitor] alist_del confirm edit error: {e}")
        return

    # ── alist_delok_<idx>_<uid>_<page> — asli delete ──
    if data.startswith("alist_delok_"):
        parts = data.split("_")
        try:
            idx = int(parts[2])
            owner_id = int(parts[3])
            page = int(parts[4]) if len(parts) > 4 else 0
        except (ValueError, IndexError):
            await cb.answer()
            return
        if user_id != owner_id:
            await cb.answer("❌ Ye tumhara nahi hai!", show_alert=True)
            return
        anime_list = await _get_anime_list()
        if idx < 0 or idx >= len(anime_list):
            await cb.answer("❌ Anime pehle hi hat chuka hai.", show_alert=True)
        else:
            removed = anime_list.pop(idx)
            await _save_anime_list(anime_list)
            LOGGER.info(f"[AutoMonitor] Anime deleted via panel: {removed.get('anime_name')}")
            await cb.answer("🗑️ Delete ho gaya")
        await _show_list_anime_panel(client, cb.message, owner_id, page, is_new=False)
        return

    # ── alist_back_<page>_<uid> ──
    if data.startswith("alist_back_"):
        parts = data.split("_")
        try:
            page = int(parts[2])
            owner_id = int(parts[3])
        except (ValueError, IndexError):
            await cb.answer()
            return
        if user_id != owner_id:
            await cb.answer("❌ Ye tumhara nahi hai!", show_alert=True)
            return
        await cb.answer()
        await _show_list_anime_panel(client, cb.message, owner_id, page, is_new=False)
        return

    await cb.answer()


# ─────────────────────────────────────────────
#  /del_anime ke Prev/Next buttons (compact text-list style, unchanged)
# ─────────────────────────────────────────────
@Client.on_callback_query(filters.regex(r"^anime_pg_del_(\d+)$"))
async def anime_del_page_callback(client: Client, cb: CallbackQuery):
    if not _is_authorized(cb.from_user.id):
        await cb.answer("⛔ Permission nahi hai.", show_alert=True)
        return

    page = int(cb.matches[0].group(1))

    anime_list = await _get_anime_list()
    if not anime_list:
        await cb.answer("📋 List ab khaali hai.", show_alert=True)
        try:
            await cb.message.edit("📋 Koi anime registered nahi hai!")
        except Exception:
            pass
        return

    mc_text = await _monitor_channel_text(client)
    text, markup = _render_anime_list_page(anime_list, page, mc_text, "del")
    try:
        await cb.message.edit(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except Exception as e:
        LOGGER.warning(f"[AutoMonitor] anime_del_page_callback edit error: {e}")
    await cb.answer()


@Client.on_callback_query(filters.regex(r"^anime_pg_noop$"))
async def anime_list_page_noop(client: Client, cb: CallbackQuery):
    await cb.answer()


# ─────────────────────────────────────────────
#  /del_anime
# ─────────────────────────────────────────────
@Client.on_message(filters.command("del_anime") & filters.private)
async def cmd_del_anime(client: Client, message: Message):
    if not _is_authorized(message.from_user.id):
        return

    anime_list = await _get_anime_list()
    if not anime_list:
        await message.reply("📋 Koi anime registered nahi hai!")
        return

    if len(message.command) < 2:
        mc_text = await _monitor_channel_text(client)
        text, markup = _render_anime_list_page(anime_list, 0, mc_text, "del")
        await message.reply(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return

    try:
        num = int(message.command[1])
    except ValueError:
        await message.reply("❌ Sahi number dalo! Example: <code>/del_anime 1</code>", parse_mode=ParseMode.HTML)
        return

    if num < 1 or num > len(anime_list):
        await message.reply(f"❌ 1 se {len(anime_list)} tak dalo.")
        return

    removed = anime_list.pop(num - 1)
    await _save_anime_list(anime_list)

    await message.reply(
        f"✅ <b>Removed!</b>\n\n"
        f"📺 {_esc(removed.get('anime_name'))}\n"
        f"📢 {_esc(removed.get('channel_title'))}",
        parse_mode=ParseMode.HTML,
    )


# ─────────────────────────────────────────────
#  /monitor_status
# ─────────────────────────────────────────────
async def _send_status(client: Client, target):
    monitor_ch = await _get_monitor_channel()
    anime_list = await _get_anime_list()
    oid = await _owner_id()
    saved = None
    try:
        saved = (await db._get_user(oid)).get('monitor_channel_id') if oid else None
    except Exception:
        pass
    src = "DB mein saved (/set_monitor)" if saved else "DEFAULT (code ka)"
    try:
        dbname = db.db.name
    except Exception:
        dbname = "?"
    try:
        me = await client.get_me()
        uname = f"@{me.username}"
    except Exception:
        uname = "?"

    if monitor_ch:
        try:
            mc = await client.get_chat(monitor_ch)
            mc_text = f"✅ {_esc(mc.title)} (<code>{monitor_ch}</code>)"
        except Exception as e:
            mc_text = f"⚠️ <code>{monitor_ch}</code> — access error: <code>{_esc(str(e)[:80])}</code>"
        access = await _bot_access_line(client, monitor_ch)
    else:
        mc_text, access = "❌ Set nahi", "—"

    seen = _seen_channels.get(monitor_ch)
    if seen:
        ago = int(time.time() - seen['ts'])
        seen_line = f"✅ Monitor channel ki <b>{seen['count']}</b> post mili, aakhri {ago}s pehle"
    else:
        seen_line = ("❌ Restart ke baad is channel ki <b>ek bhi post bot ko nahi mili</b> — "
                     "bot admin nahi hai / galat channel ID")

    others = [(cid, v) for cid, v in _seen_channels.items() if cid != monitor_ch]
    others_txt = ""
    btns = []
    if others:
        others.sort(key=lambda x: -x[1]['ts'])
        others_txt = "\n\n📥 <b>Aur channels jinki posts bot ko mil rahi hain:</b>\n" + "\n".join(
            f"• {_esc(v['title'])} (<code>{cid}</code>)" for cid, v in others[:5])
        for cid, v in others[:4]:
            btns.append([InlineKeyboardButton(f"📡 {v['title'][:28]} ko Monitor banao", callback_data=f"mon_set_{cid}")])
    btns.append([InlineKeyboardButton("📋 Anime List", callback_data="mon_list")])

    text = (
        f"📊 <b>AutoMonitor Status</b> — {uname}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📡 Monitor: {mc_text}\n"
        f"   Source: {src}\n"
        f"🔐 Access: {access}\n"
        f"📨 Updates: {seen_line}\n"
        f"📺 Anime Count: <b>{len(anime_list)}</b>\n"
        f"👤 Owner doc ID: <code>{oid}</code>\n"
        f"🗄 Mongo DB: <code>{_esc(dbname)}</code>\n"
        f"🎯 Qualities: <code>{' | '.join(TARGET_QUALITIES)}</code>\n"
        f"⏰ Poll: {POLL_WAITS[0]}s→{POLL_WAITS[1]}s→{POLL_WAITS[2]}s, 15×35s, 10×2m, 2×5m ({POLL_TOTAL_ATTEMPTS} checks)\n"
        f"━━━━━━━━━━━━━━━━━━━━"
        f"{others_txt}\n\n"
        f"💡 Monitor channel pe post dobara daalo — verdict DM mein aayega.\n"
        f"/check_post · /monitor_notify · /monitor_debug · /set_monitor · /list_anime"
    )
    await target.reply(text, parse_mode=ParseMode.HTML,
                       reply_markup=InlineKeyboardMarkup(btns), disable_web_page_preview=True)


@Client.on_message(filters.command("monitor_status") & filters.private)
async def cmd_monitor_status(client: Client, message: Message):
    if not _is_authorized(message.from_user.id):
        return
    await _send_status(client, message)


@Client.on_message(filters.command(["automonitor", "auto_monitor", "amon"]) & filters.private)
async def cmd_automonitor(client: Client, message: Message):
    """/automonitor on|off|status — monitor channel ka auto-download/upload on/off."""
    if not _is_authorized(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) >= 2 and parts[1].lower() in ("on", "off"):
        await _am_set_enabled(parts[1].lower() == "on")
    cur = await _am_enabled()
    mc = await _get_monitor_channel()
    try:
        from .direct_channel import get_direct_channel
        dc = await get_direct_channel()
    except Exception:
        dc = None
    await message.reply(
        f"🎌 <b>AutoMonitor: {'🟢 ON' if cur else '🔴 OFF'}</b>\n"
        f"📡 Monitor channel: <code>{mc}</code>\n"
        f"📥 Direct file channel: <code>{dc or 'set nahi'}</code>\n\n"
        f"{'Monitor channel mein link/post aate hi download + upload shuru hoga.' if cur else 'Monitor channel mein link/post aaye to bhi kuch NAHI hoga (resource bachega).'}\n"
        f"Direct file channel is switch se alag hai — woh hamesha kaam karta hai.\n\n"
        f"<code>/automonitor on</code> • <code>/automonitor off</code>",
        parse_mode=ParseMode.HTML)


@Client.on_message(filters.command("monitor_notify") & filters.private)
async def cmd_monitor_notify(client: Client, message: Message):
    """/monitor_notify fail|all|off — monitor verdict DMs kab aayein."""
    if not _is_authorized(message.from_user.id):
        return
    parts = message.text.split()
    oid = await _owner_id()
    if len(parts) >= 2 and parts[1].lower() in ("fail", "all", "off") and oid:
        await db.col.update_one({'id': oid}, {'$set': {'monitor_notify_level': parts[1].lower()}}, upsert=True)
    cur = await _get_notify_level()
    label = {'fail': 'FAIL — sirf detect NAHI hone par DM',
             'all': 'ALL — detect hone par bhi DM',
             'off': 'OFF — koi DM nahi'}[cur]
    await message.reply(
        f"🔔 Notify mode: <b>{label}</b>\n\n"
        f"<code>/monitor_notify off</code> — DM bilkul band (default)\n"
        f"<code>/monitor_notify fail</code> — sirf problem hone par\n"
        f"<code>/monitor_notify all</code> — har verdict",
        parse_mode=ParseMode.HTML)


@Client.on_message(filters.command("monitor_debug") & filters.private)
async def cmd_monitor_debug(client: Client, message: Message):
    """/monitor_debug on|off — on = monitor channel ki HAR post ka verdict DM mein."""
    if not _is_authorized(message.from_user.id):
        return
    parts = message.text.split()
    oid = await _owner_id()
    if len(parts) >= 2 and parts[1].lower() in ("on", "off") and oid:
        val = parts[1].lower() == "on"
        await db.col.update_one({'id': oid}, {'$set': {'monitor_debug_all': val}}, upsert=True)
    cur = await _get_notify_mode()
    await message.reply(
        f"🐞 Debug mode: <b>{'ON (har post ka verdict)' if cur else 'OFF (sirf episode-jaisi posts ka)'}</b>\n"
        f"Badalne ke liye: <code>/monitor_debug on</code> ya <code>off</code>",
        parse_mode=ParseMode.HTML)


@Client.on_message(filters.command("check_post") & filters.private)
async def cmd_check_post(client: Client, message: Message):
    """Kisi forwarded RTI post pe reply karke /check_post — dry-run verdict (kuch download nahi hota)."""
    if not _is_authorized(message.from_user.id):
        return
    target = message.reply_to_message
    if not target or not (target.text or target.caption):
        await message.reply("RTI post ko yahan forward karo, phir us par reply karke <code>/check_post</code> likho.",
                            parse_mode=ParseMode.HTML)
        return
    text = target.text or target.caption
    res = await _analyze_post(target, text, await _get_anime_list())
    monitor_ch = await _get_monitor_channel()
    fc = _fwd_chat(target)
    if res['ok']:
        s, e = res['eps']
        head = f"✅ <b>Detect ho jaati</b> ({res['fmt']}) — <b>{_esc(res['matched']['anime_name'])}</b> Ep {s}-{e}\n"
    else:
        head = f"❌ <b>Detect nahi hoti</b>\n<b>Wajah:</b> {res['reason']}\n" + (f"💡 {res['fix']}\n" if res['fix'] else "")
    src = (f"\n📢 Forward source: <b>{_esc(fc.title)}</b> (<code>{fc.id}</code>) "
           f"{'✅ monitor hai' if fc.id == monitor_ch else '❌ monitor channel ALAG hai'}") if fc else ""
    btns = _set_monitor_buttons(fc.id) if fc else [[InlineKeyboardButton("📊 Monitor Status", callback_data="mon_status")]]
    await message.reply(f"{head}\n<b>Checks</b>\n{_fmt_checks(res)}{src}\n📡 Monitor: <code>{monitor_ch}</code>",
                        parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(btns))


# ─────────────────────────────────────────────
#  /monitor_blacklist  (alias /mbl) — Blacklist panel: Add / Remove
#
#    /monitor_blacklist                   → panel (buttons)
#    /monitor_blacklist add multi|camrip  → seedha add (| ya , ya nayi line se alag)
#    /monitor_blacklist remove multi      → word ya list ka number
#    /monitor_blacklist clear             → sab hata do
# ─────────────────────────────────────────────
_mbl_pending: dict = {}      # user_id -> panel message id (agla text = add karne wale words)
MBL_PER_PAGE = 16


def _mbl_text(words: list) -> str:
    lines = ["🚫 <b>Monitor Blacklist</b>", "━━━━━━━━━━━━━━━━━━",
             "Monitor channel ki post ke <b>text/caption</b> mein neeche ka koi bhi word mila "
             "to wo post <b>upload nahi hogi</b>.", ""]
    if words:
        for i, w in enumerate(words[:60], 1):
            lines.append(f"{i}. <code>{html.escape(w)}</code>")
        if len(words) > 60:
            lines.append(f"… +{len(words) - 60} aur")
    else:
        lines.append("📭 Abhi koi word blacklist mein nahi hai.")
    lines += ["", "💡 Capital/small same maana jaata hai. Word post mein kahin bhi mila to skip.",
              "➕ Add: button dabake word bhejo (ek se zyada ho to <code>|</code> ya comma se alag karo)."]
    return "\n".join(lines)


def _mbl_kb(words: list) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("➕ Add Word", callback_data="mbl_add")]]
    if words:
        rows[0].append(InlineKeyboardButton("➖ Remove Word", callback_data="mbl_rmv_0"))
        rows.append([InlineKeyboardButton("🧹 Clear All", callback_data="mbl_clr")])
    rows.append([InlineKeyboardButton("❌ Close", callback_data="mbl_close")])
    return InlineKeyboardMarkup(rows)


def _mbl_remove_view(words: list, page: int):
    total_pages = max(1, (len(words) + MBL_PER_PAGE - 1) // MBL_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * MBL_PER_PAGE
    rows, row = [], []
    for idx in range(start, min(start + MBL_PER_PAGE, len(words))):
        row.append(InlineKeyboardButton(f"🗑 {words[idx][:24]}", callback_data=f"mbl_del_{idx}_{page}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"mbl_rmv_{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="mbl_noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"mbl_rmv_{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="mbl_back")])
    text = ("➖ <b>Kaun sa word hatana hai?</b>\n━━━━━━━━━━━━━━━━━━\n"
            "Word pe tap karo — turant blacklist se hat jaayega.")
    return text, InlineKeyboardMarkup(rows)


async def _mbl_add_words(raw_words: list) -> tuple[list, list]:
    """(added, already) return karta hai."""
    cur = await _get_monitor_blacklist()
    have = {w.lower() for w in cur}
    added, dup = [], []
    for w in raw_words:
        if w.lower() in have:
            dup.append(w)
        elif len(cur) >= MBL_MAX_WORDS:
            break
        else:
            cur.append(w)
            have.add(w.lower())
            added.append(w)
    if added:
        await _save_monitor_blacklist(cur)
    return added, dup


@Client.on_message(filters.command(["monitor_blacklist", "mbl"]) & filters.private)
async def cmd_monitor_blacklist(client: Client, message: Message):
    if not message.from_user or not _is_authorized(message.from_user.id):
        return
    _mbl_pending.pop(message.from_user.id, None)
    parts = message.text.split(None, 2)
    sub = parts[1].lower() if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    if sub in ("add", "+") and arg.strip():
        added, dup = await _mbl_add_words(_split_blacklist_input(arg))
        msg = []
        if added:
            msg.append("✅ <b>Blacklist mein add hua:</b> " + ", ".join(f"<code>{html.escape(w)}</code>" for w in added))
        if dup:
            msg.append("ℹ️ Pehle se tha: " + ", ".join(f"<code>{html.escape(w)}</code>" for w in dup))
        if not msg:
            msg.append("⚠️ Koi valid word nahi mila (ya limit full hai).")
        await message.reply("\n".join(msg), parse_mode=ParseMode.HTML)
        return

    if sub in ("remove", "rm", "del", "delete", "-") and arg.strip():
        words = await _get_monitor_blacklist()
        removed = []
        for tok in _split_blacklist_input(arg):
            if tok.isdigit() and 1 <= int(tok) <= len(words):
                removed.append(words[int(tok) - 1])
            else:
                for w in words:
                    if w.lower() == tok.lower():
                        removed.append(w)
        removed = list(dict.fromkeys(removed))
        if removed:
            await _save_monitor_blacklist([w for w in words if w not in removed])
            await message.reply("🗑 <b>Hata diya:</b> " + ", ".join(f"<code>{html.escape(w)}</code>" for w in removed),
                                parse_mode=ParseMode.HTML)
        else:
            await message.reply("⚠️ Yeh word list mein nahi mila. /monitor_blacklist se list dekho.")
        return

    if sub == "clear":
        await _save_monitor_blacklist([])
        await message.reply("🧹 Monitor blacklist saaf kar di.")
        return

    words = await _get_monitor_blacklist()
    await message.reply(_mbl_text(words), reply_markup=_mbl_kb(words), parse_mode=ParseMode.HTML)


@Client.on_callback_query(filters.regex(r"^mbl_"))
async def mbl_callbacks(client: Client, cb: CallbackQuery):
    try:
        if not _is_authorized(cb.from_user.id):
            await cb.answer("❌ Allowed nahi.", show_alert=True)
            return
        parts = cb.data.split("_")
        action = parts[1] if len(parts) > 1 else ""
        uid = cb.from_user.id

        if action == "noop":
            await cb.answer()
            return

        if action == "close":
            _mbl_pending.pop(uid, None)
            await cb.answer()
            try:
                await cb.message.delete()
            except Exception:
                pass
            return

        words = await _get_monitor_blacklist()

        if action in ("back", "cancel"):
            _mbl_pending.pop(uid, None)
            await cb.answer()
            await cb.message.edit(_mbl_text(words), reply_markup=_mbl_kb(words), parse_mode=ParseMode.HTML)
            return

        if action == "add":
            _mbl_pending[uid] = cb.message.id
            await cb.answer()
            await cb.message.edit(
                "➕ <b>Blacklist Word Add</b>\n━━━━━━━━━━━━━━━━━━\n"
                "Ab wo word bhejo jo post mein hone par upload <b>nahi</b> karna.\n\n"
                "Example: <code>multi</code>\n"
                "Ek saath kai: <code>multi | camrip | dual audio</code>\n\n"
                "<i>Cancel karna ho to neeche button dabao.</i>",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Cancel", callback_data="mbl_cancel")]]),
                parse_mode=ParseMode.HTML)
            return

        if action == "rmv":
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            if not words:
                await cb.answer("List khaali hai.", show_alert=True)
                await cb.message.edit(_mbl_text(words), reply_markup=_mbl_kb(words), parse_mode=ParseMode.HTML)
                return
            text, kb = _mbl_remove_view(words, page)
            await cb.answer()
            await cb.message.edit(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return

        if action == "del":
            idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            if 0 <= idx < len(words):
                gone = words.pop(idx)
                await _save_monitor_blacklist(words)
                await cb.answer(f"🗑 '{gone[:30]}' hata diya")
            else:
                await cb.answer("Word pehle hi hat chuka hai.")
            if not words:
                await cb.message.edit(_mbl_text(words), reply_markup=_mbl_kb(words), parse_mode=ParseMode.HTML)
            else:
                text, kb = _mbl_remove_view(words, page)
                await cb.message.edit(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return

        if action == "clr":
            if not words:
                await cb.answer("List pehle se khaali hai.", show_alert=True)
                return
            await cb.answer()
            await cb.message.edit(
                f"🧹 <b>Poori blacklist ({len(words)} words) saaf karni hai?</b>",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Haan, saaf karo", callback_data="mbl_clrok"),
                    InlineKeyboardButton("🔙 Nahi", callback_data="mbl_back"),
                ]]), parse_mode=ParseMode.HTML)
            return

        if action == "clrok":
            await _save_monitor_blacklist([])
            await cb.answer("🧹 Saaf ho gayi")
            await cb.message.edit(_mbl_text([]), reply_markup=_mbl_kb([]), parse_mode=ParseMode.HTML)
            return

        await cb.answer()
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" in str(e):
            return
        LOGGER.error(f"[AutoMonitor] mbl callback error: {e}", exc_info=True)
        try:
            await cb.answer("❌ Error, dubara try karo.", show_alert=True)
        except Exception:
            pass


@Client.on_message(filters.private & filters.text, group=-9)
async def mbl_text_input(client: Client, message: Message):
    """'➕ Add Word' dabane ke baad aaya agla text = blacklist words."""
    if not message.from_user:
        return
    uid = message.from_user.id
    panel_id = _mbl_pending.get(uid)
    if not panel_id:
        return
    text = (message.text or "").strip()
    if text.startswith("/"):          # koi aur command — add mode chhod do, command ko chalne do
        _mbl_pending.pop(uid, None)
        return
    _mbl_pending.pop(uid, None)
    added, dup = await _mbl_add_words(_split_blacklist_input(text))
    words = await _get_monitor_blacklist()
    note = []
    if added:
        note.append("✅ Add hua: " + ", ".join(f"<code>{html.escape(w)}</code>" for w in added))
    if dup:
        note.append("ℹ️ Pehle se tha: " + ", ".join(f"<code>{html.escape(w)}</code>" for w in dup))
    if not note:
        note.append("⚠️ Koi valid word nahi mila (ya limit full hai).")
    try:
        await client.edit_message_text(
            message.chat.id, panel_id, "\n".join(note) + "\n\n" + _mbl_text(words),
            reply_markup=_mbl_kb(words), parse_mode=ParseMode.HTML)
    except Exception:
        await message.reply("\n".join(note) + "\n\n" + _mbl_text(words), reply_markup=_mbl_kb(words),
                            parse_mode=ParseMode.HTML)
    try:
        await message.delete()
    except Exception:
        pass
    raise StopPropagation


# ─────────────────────────────────────────────
#  Bot Mode — Pending quality popup callback
#  User "⏳ 720p uploading..." pe click kare toh toast show karo
# ─────────────────────────────────────────────
@Client.on_callback_query(filters.regex(r"^bm_pending_(.+)$"))
async def bm_pending_callback(client: Client, cb: CallbackQuery):
    """Pending quality button pe click → toast popup answer karo."""
    quality = cb.matches[0].group(1)
    try:
        await cb.answer(
            f"⏳ {quality} abhi upload nahi hua hai, thoda wait karo!",
            show_alert=True,
        )
    except Exception as e:
        LOGGER.warning(f"[BotMode] bm_pending_callback answer error: {e}")

