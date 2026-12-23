"""
upload_controls.py — Auto-upload ke liye 2 control:

  /upload_delay <minutes|off>   Auto-monitor channel pe post aate hi upload shuru nahi hoga — itne minute BAAD shuru.
                                (sirf auto-monitor; manual /rti pe asar nahi). 0 / off = turant (default).
  /daily_limit  <n|off|reset>   Ek din (IST) mein auto-upload maximum itne VIDEOS (har quality file = 1 video) upload kare.
                                Limit poori hone par agla episode raat 12 baje (IST) tak ruka rehta hai, phir apne aap chalta hai.
                                Chalta hua episode apni saari qualities poori karta hai (beech mein nahi rukta).
  /upload_ctl                   Dono ki current settings + aaj ka count.
"""

import asyncio
import re
from datetime import datetime, timedelta, timezone

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import Message

from .. import LOGGER, owner, sudo_users
from ..utils.database.access_db import db

IST = timezone(timedelta(hours=5, minutes=30))
_DOC = {"id": "auto_upload_controls"}
_LOCK = asyncio.Lock()


def _is_auth(uid: int) -> bool:
    return uid in owner or uid in sudo_users


def _today() -> str:
    return datetime.now(IST).date().isoformat()


async def get_cfg() -> dict:
    doc = await db.col2.find_one(_DOC)
    return dict((doc or {}).get("cfg") or {})


async def _save(cfg: dict):
    await db.col2.update_one(_DOC, {"$set": {"cfg": cfg}}, upsert=True)


async def get_delay_min() -> float:
    try:
        return max(0.0, float((await get_cfg()).get("delay_min") or 0))
    except Exception:
        return 0.0


async def get_daily_limit() -> int:
    try:
        return max(0, int((await get_cfg()).get("daily_limit") or 0))
    except Exception:
        return 0


async def count_today() -> int:
    cfg = await get_cfg()
    if cfg.get("count_date") != _today():
        return 0
    return int(cfg.get("count") or 0)


async def add_uploaded(n: int = 1):
    """Ek video (quality file) upload hone par — auto-monitor flow se bulaya jaata hai."""
    async with _LOCK:
        cfg = await get_cfg()
        if cfg.get("count_date") != _today():
            cfg["count_date"], cfg["count"] = _today(), 0
        cfg["count"] = int(cfg.get("count") or 0) + n
        await _save(cfg)


async def apply_delay(client, label: str, notify=None):
    """Post aane ke baad upload shuru karne se pehle configured delay (minute) tak ruko."""
    mins = await get_delay_min()
    if mins <= 0:
        return 0
    LOGGER.info(f"[UploadCtl] ⏳ {label}: upload {mins:g} min baad shuru hoga")
    if notify:
        try:
            await notify(client, f"⏳ **Upload delay**\n{label}\nUpload **{mins:g} min** baad shuru hoga.")
        except Exception:
            pass
    await asyncio.sleep(mins * 60)        # task cancel (job card ka Cancel) se CancelledError aayega — theek hai
    return mins


async def wait_daily_slot(client, label: str, notify=None) -> bool:
    """Daily limit poori ho chuki ho to agle din (IST 12 baje) tak ruko. True agar roka gaya."""
    waited = False
    while True:
        lim = await get_daily_limit()
        if lim <= 0:
            return waited
        cnt = await count_today()
        if cnt < lim:
            return waited
        if not waited:
            nxt = (datetime.now(IST) + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
            LOGGER.info(f"[UploadCtl] 🚦 Daily limit {cnt}/{lim} poori — {label} kal {nxt:%d %b %H:%M} IST tak ruka")
            if notify:
                try:
                    await notify(client, f"🚦 **Daily upload limit poori** ({cnt}/{lim})\n{label}\n"
                                         f"Agla upload kal 12:00 AM IST ke baad apne aap shuru hoga.")
                except Exception:
                    pass
        waited = True
        await asyncio.sleep(60)


# ───────────────────────── commands ─────────────────────────
def _fmt_min(m: float) -> str:
    return "OFF (turant upload)" if m <= 0 else f"{m:g} min"


@Client.on_message(filters.command("upload_delay") & filters.private)
async def cmd_delay(client: Client, message: Message):
    if not _is_auth(message.from_user.id):
        return
    arg = (message.command[1] if len(message.command) > 1 else "").strip().lower()
    cfg = await get_cfg()
    if not arg:
        await message.reply(f"⏳ Upload delay abhi: **{_fmt_min(await get_delay_min())}**\n\n"
                            f"Set: `/upload_delay 10` (10 min baad shuru)\nBand: `/upload_delay off`")
        return
    if arg in ("off", "0", "none", "no"):
        cfg["delay_min"] = 0
        await _save(cfg)
        await message.reply("✅ Upload delay **OFF** — post aate hi upload shuru hoga.")
        return
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(m|min|h|hr|hour|hours)?", arg)
    if not m:
        await message.reply("⚠️ Aise likho: `/upload_delay 10` (minute) ya `/upload_delay 1h` (ghanta) ya `/upload_delay off`")
        return
    val = float(m.group(1)) * (60 if (m.group(2) or "m").startswith("h") else 1)
    if val > 24 * 60:
        await message.reply("⚠️ Delay 24 ghante (1440 min) se zyada nahi ho sakta.")
        return
    cfg["delay_min"] = val
    await _save(cfg)
    await message.reply(f"✅ Upload delay set: **{val:g} min**\nAb auto-monitor channel pe post aane ke {val:g} min baad upload shuru hoga.")


@Client.on_message(filters.command("daily_limit") & filters.private)
async def cmd_limit(client: Client, message: Message):
    if not _is_auth(message.from_user.id):
        return
    arg = (message.command[1] if len(message.command) > 1 else "").strip().lower()
    cfg = await get_cfg()
    if not arg:
        lim, cnt = await get_daily_limit(), await count_today()
        await message.reply(f"🚦 Daily limit: **{lim if lim else 'OFF'}**  •  Aaj upload: **{cnt}**\n\n"
                            f"Set: `/daily_limit 20`\nBand: `/daily_limit off`\nAaj ka count reset: `/daily_limit reset`")
        return
    if arg == "reset":
        cfg["count_date"], cfg["count"] = _today(), 0
        await _save(cfg)
        await message.reply("♻️ Aaj ka upload count **0** kar diya.")
        return
    if arg in ("off", "0", "none", "no"):
        cfg["daily_limit"] = 0
        await _save(cfg)
        await message.reply("✅ Daily limit **OFF**.")
        return
    if not arg.isdigit() or int(arg) > 5000:
        await message.reply("⚠️ Aise likho: `/daily_limit 20` ya `/daily_limit off`")
        return
    cfg["daily_limit"] = int(arg)
    await _save(cfg)
    await message.reply(f"✅ Daily limit set: **{int(arg)} videos/din** (IST)\n"
                        f"Aaj ab tak: {await count_today()}. Limit poori hone par agla upload kal tak ruka rahega.")


@Client.on_message(filters.command("upload_ctl") & filters.private)
async def cmd_ctl(client: Client, message: Message):
    if not _is_auth(message.from_user.id):
        return
    lim, cnt = await get_daily_limit(), await count_today()
    await message.reply(f"⚙️ **Auto-upload controls**\n\n⏳ Delay: **{_fmt_min(await get_delay_min())}**  (`/upload_delay`)\n"
                        f"🚦 Daily limit: **{lim if lim else 'OFF'}** • aaj: **{cnt}**  (`/daily_limit`)")
