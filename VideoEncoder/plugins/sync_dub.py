"""
sync_dub.py — /sync ke kaam ke hisse: download, sync + mux, output check, upload.
Commands, settings aur season wali line: sync_queue.py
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
    out = {"lang": "hin", "lang_name": "Hindi", "shift": 0.0, "abr": AS.DEFAULT_ABR}      # default Hindi (channel Hindi dub ka hai); /sync english se badlo
    for tok in (text or "").split()[1:]:
        t = tok.lower().strip()
        if AS.parse_cut(t):                                    # /sync cut=10:05-12:20 (fan file ka time)
            out.setdefault("cuts", []).append(AS.parse_cut(t))
        elif t in _LANGS:
            out["lang"], out["lang_name"] = _LANGS[t]
        elif re.fullmatch(r"[+-]\d+(?:\.\d+)?", t):
            out["shift"] = float(t)
        elif re.fullmatch(r"\d{2,3}k", t):                     # /sync 64k — fan audio ka bitrate
            out["abr"] = f"{min(320, max(48, int(t[:-1])))}k"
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


def _sha1_file(path: str) -> str:
    import hashlib
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


async def _download(bot: Client, replied: Message, status: Message, what: str = "File", deep: bool = True):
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
            if not deep:                      # baki qualities: sirf size check (fast)
                return False, "size ok"
            holes, zmb, first = await asyncio.to_thread(AS.zero_holes, p)
            if holes:
                return True, f"{holes} jagah khaali (zero) hissa mila, ~{zmb:.1f}MB, {first:.0f}MB ke paas"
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
            f"Ye {what} Telegram par hi kharab hai — 2 baar alag tareeke se download ki, dono baar bilkul "
            f"same kharab data aaya ({detail}). Sahi/poori file dobara upload karke bhejo "
            "(jis tool/bot se banai, usse dobara export/upload karo).")
    LOGGER.error(f"[Sync] dono download alag + dono kharab: {detail} — phir bhi aage badh raha hoon")
    await _say(status, f"⚠️ File saaf nahi lag rahi ({detail}) — phir bhi sync try kar raha hoon...")
    return path2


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

        res = await _bg(AS.analyze, orig, fan, 0, f_idx, AS.DEFAULT_LAG_MAX, _prog)
        if args.get("cuts"):
            res = AS.apply_cuts(res, args["cuts"], oi["duration"])
        new_state = (res, f_idx, oi["duration"])          # sess mein tabhi likhenge jab poora kaam theek ho jaye

        title = f"Fan Dub ({args['lang_name']})" if args["lang_name"] else "Fan Dub"
        stem = AS.sanitize_name(os.path.splitext(os.path.basename(orig))[0])
        out_path = os.path.join(sess["workdir"], f"{stem} [{title}].mkv")
        fa = fi["audio"][f_idx]
        ch = 6 if fa["channels"] >= 6 else 2
        cmd, shift = await _bg(AS.mux_cmd, orig, fan, out_path, res, mode, args["shift"], oi, f_idx, args["lang"], title,
                                "256k" if ch == 6 else args.get("abr", AS.DEFAULT_ABR), ch, fa.get("sample_rate", 48000))
        prog["text"] = f"<b>🎛 Step 3/3 — audio sync karke mux ho raha hai (offset {res.c:+.2f}s)...</b>"

        def _mux_prog(pct):
            prog["text"] = f"<b>🎛 Step 3/3 — mux {pct}%</b>"

        try:
            await _bg(AS.run_mux, cmd, 3600, oi["duration"], _mux_prog)
        finally:
            if os.path.isfile(out_path + ".pcm"):
                os.remove(out_path + ".pcm")

        if not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024 * 100:
            raise AS.SyncError("Output file nahi bani")
        oi2 = await AS.aprobe(out_path)
        if oi2["duration"] < oi["duration"] * 0.97:
            res.warnings.append(f"Output chhota hai ({oi2['duration'] / 60:.1f} vs {oi['duration'] / 60:.1f} min)")
        # output ki jaanch (stream-safe? corrupt?) + zarurat ho to auto-fix
        notes, fatal = await _post_check(out_path, oi, mode, lg, prog)
        if fatal:
            raise AS.SyncError(fatal)
        res.warnings.extend(notes)
        # baki qualities ke liye: bana hua synced audio alag nikaal ke rakho (bina re-encode)
        try:
            keep = sess.get("keep_dir") or os.path.join(download_dir, f"sync_keep_{uid}_{int(time.time())}")
            os.makedirs(keep, exist_ok=True)
            sess["keep_dir"] = keep
            syn = os.path.join(keep, "synced.mka")
            n_oa = len(oi["audio"]) if mode == "both" else 0
            got = await _bg(AS.extract_audio, out_path, n_oa, syn)
            if got:
                lg.add(f"synced audio saved: {os.path.getsize(syn) / 1048576:.1f}MB")
            sess["synced"] = syn if got else None
        except Exception as xe:
            sess["synced"] = None
            lg.add(f"synced audio extract fail: {xe!r}")
        sess["res"], sess["f_idx"], sess["ref_dur"] = new_state         # result + synced audio saath mein commit

        win_txt = "\n".join(f"  • {w.center / 60:.1f} min: {w.lag:+.3f}s ({w.method}, match {w.score:.2f})" for w in res.windows)
        label = sess.get("last_label") or ""
        rep = (
            f"✅ <b>Sync ho gaya</b>" + (f" — <b>{label}</b>" if label else "") + "\n"
            f"⏱ Offset: <b>{res.c:+.3f}s</b>"
            + (f" • Speed: <b>{res.a:.5f}x</b>" if res.drift else "")
            + (f" • Extra: <b>{args['shift']:+.2f}s</b>" if args["shift"] else "")
            + f"\n🎯 Confidence: <b>{res.confidence:.2f}</b> ({res.method})\n{win_txt}"
        )
        for s0, s1, c in res.segments[:30]:
            if c is None:
                rep += (f"\n🇯🇵 video {int(s0 // 60)}:{s0 % 60:04.1f}–{int(s1 // 60)}:{s1 % 60:04.1f} ← original audio")
                continue
            rep += (f"\n🧩 video {int(s0 // 60)}:{int(s0 % 60):02d}–{int(s1 // 60)}:{int(s1 % 60):02d} ← fan "
                    f"{int(max(0, s0 + c) // 60)}:{int(max(0, s0 + c) % 60):02d} se")
        if len(res.segments) > 30:
            rep += f"\n… aur {len(res.segments) - 30} tukde"
        rep += f"\n🔧 Sync engine {AS.ENGINE}"
        if res.warnings:
            rep += "\n⚠️ " + "\n⚠️ ".join(res.warnings)
        rep += ("\n\n<i>Thoda aage-peeche lage to dobara /sync +0.2 ya /sync -0.2 try karo "
                "(+ = audio der se, − = audio pehle).</i>")
        prog["text"] = "<b>📤 Uploading...</b>"
        stop.set()
        await watcher
        await status.edit("<b>📤 Uploading...</b>", parse_mode=ParseMode.HTML)
        await _finish_upload(uid, orig, out_path, args, status, orig_message, lg)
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


async def _finish_upload(uid: int, orig: str, out_path: str, args: dict, status, orig_message: Message, lg):
    """/url jaisa upload: caption (naya fan-dub format), thumbnail/cover, swap, channel upload."""
    from ..utils.uploads.telegram import upload_to_tg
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


async def _post_check(out_path: str, oi: dict, mode: str, lg, prog: dict):
    """Bani hui file jaanchi jaati hai. Return (notes, fatal_reason_or_None).
    Chhoti dikkat (Cues end mein, interleave, timestamps) — auto-fix. Data hi kharab — fatal, upload nahi."""
    aidx = len(oi["audio"]) if mode == "both" else 0
    prog["text"] = "<b>🔍 Output file check ho rahi hai (stream-safe / corrupt?)...</b>"
    problems, fixable, bad = await _bg(AS.validate_output, out_path, oi["duration"], aidx,
                                       True, 6)
    notes: list = []
    if not problems:
        lg.add("output check: OK")
        return notes, None
    lg.add("output check problems: " + " | ".join(problems))
    if bad:
        return notes, ("❌ Output file CORRUPT hai — data hi kharab: " + "; ".join(problems[:3])
                       + ". Original file kharab lag rahi hai (download/source) — dobara bhejo.")
    if fixable:
        prog["text"] = "<b>🛠 Output mein dikkat mili — auto-fix ho raha hai...</b>"
        okfix = await _bg(AS.repair_output, out_path)
        if okfix:       # sirf container/interleave/Cues dobara dekho (decode wale checks pehle ho chuke)
            p2, _f2, bad2 = await _bg(AS.validate_output, out_path, oi["duration"], aidx, False, 0)
        else:
            p2, bad2 = problems, False
        lg.add(f"auto-fix: ok={okfix} remaining={p2}")
        if not p2:
            notes.append("🛠 Output mein dikkat thi (" + problems[0][:90] + ") — auto-fix kar diya ✅")
        elif bad2:
            return notes, "❌ Output corrupt hai aur auto-fix se theek nahi hua: " + "; ".join(p2[:3])
        else:
            notes.append("⚠️ Output mein chhoti dikkat bachi: " + "; ".join(p2)[:200])
    else:
        notes.append("⚠️ " + "; ".join(problems)[:200])
    return notes, None


async def _do_fast(bot: Client, uid: int, sess: dict, status, orig_message: Message) -> bool:
    """Doosri/teesri quality: pehle ban chuka synced audio seedha laga do (stream copy — kuch bhi re-encode nahi)."""
    args, oi = sess["args"], sess["orig_info"]
    orig, mode = sess["orig"], sess["mode"]
    os.makedirs(sess["workdir"], exist_ok=True)
    lg = AS.SyncLog()
    _LOG_CV.set(lg)
    lg.add(f"FAST mode={mode} orig={os.path.basename(orig)} synced={sess.get('synced')} info={oi}")
    prog = {"text": "<b>⚡ Fast mux — bana hua synced audio seedha laga raha hoon...</b>"}
    stop = asyncio.Event()
    watcher = asyncio.ensure_future(_watch(status, prog, stop))
    try:
        title = f"Fan Dub ({args['lang_name']})" if args["lang_name"] else "Fan Dub"
        stem = AS.sanitize_name(os.path.splitext(os.path.basename(orig))[0])
        out_path = os.path.join(sess["workdir"], f"{stem} [{title}].mkv")
        cmd = AS.mux_fast_cmd(orig, sess["synced"], out_path, mode, oi, args["lang"], title)

        def _mux_prog(pct):
            prog["text"] = f"<b>⚡ Fast mux {pct}%</b>"

        await _bg(AS.run_mux, cmd, 3600, oi["duration"], _mux_prog)
        if not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024 * 100:
            raise AS.SyncError("Output file nahi bani")
        notes = []
        ref = sess.get("ref_dur") or 0.0      # probe pehle hi ho chuka — ye tulna muft hai, rokti nahi
        if ref and abs(oi["duration"] - ref) > 2:
            notes.append(f"⚠️ Is file ki lambai pehli quality se {oi['duration'] - ref:+.1f}s alag hai — sync check kar lena")
        stop.set()
        await watcher
        out_mb = os.path.getsize(out_path) / 1048576           # upload ke BAAD file ka naam badal jaata hai — size pehle lo
        await status.edit("<b>📤 Uploading...</b>", parse_mode=ParseMode.HTML)
        await _finish_upload(uid, orig, out_path, args, status, orig_message, lg)
        # upload ho chuka — ab report mein kuch bhi gadbad ho to quality ko fail mat batao
        try:
            label = sess.get("last_label") or ""
            rep = f"✅ <b>{label}</b> ho gayi — ⚡ synced audio direct laga diya • {out_mb:.0f} MB"
            if notes:
                rep += "\n" + "\n".join(notes)
            try:
                await orig_message.reply(rep, parse_mode=ParseMode.HTML)
            except Exception:
                await bot.send_message(uid, rep, parse_mode=ParseMode.HTML)
        except Exception as re_:
            LOGGER.warning(f"[Sync] fast report fail: {re_!r}")
        return True
    except asyncio.CancelledError:
        raise
    except AS.SyncError as e:
        stop.set()
        lg.add(f"SyncError: {e}")
        await _say(status, f"❌ <b>Fail:</b> {e}")
        if str(e) != "Cancelled":
            await _send_log(bot, uid, lg, sess, str(e))
        return False
    except Exception as e:
        import traceback
        LOGGER.error(f"[Sync] fast error: {e}", exc_info=True)
        stop.set()
        lg.add("EXCEPTION: " + traceback.format_exc())
        await _say(status, f"❌ Error: <code>{e}</code>\n\n📎 Log bhej raha hoon.")
        await _send_log(bot, uid, lg, sess, f"{type(e).__name__}: {e}")
        return False
    finally:
        stop.set()
        try:
            await watcher
        except Exception:
            pass
