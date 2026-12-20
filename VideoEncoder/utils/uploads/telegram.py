import asyncio
import contextvars
import os
import re
import subprocess
import time

from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import ChannelInvalid, ChannelPrivate, ChatIdInvalid, PeerIdInvalid
from ... import app, download_dir, log, api_id, api_hash, LOGGER
from ..database.access_db import db
from ..auto_caption import smart_caption, get_caption_data
from .. import caption_style
from ..community import get_community_tag
from ..display_progress import progress_for_pyrogram
from ..encoding import (get_duration, get_thumbnail, get_width_height,
                        probe_media_async, get_thumbnail_async)
from ..thumb_source import get_tmdb_thumbnail, fetch_custom_thumb, cached_cover_id
from .. import turbo_upload   # noqa: F401  — import par Client.save_file turbo se patch ho jata hai


# ─────────────────────────────────────────────
#  Non-blocking progress (SPEED FIX)
#  ─────────────────────────────────
#  Pehle upload ka progress callback `await progress_for_pyrogram(...)` karta tha —
#  matlab har status edit (aur FloodWait / slow Telegram edit) ke dauran upload ka
#  data-pump ruk jata tha. Isi wajah se upload shuru mein tez, aur baad mein dheere
#  hota dikhta tha. Ab edit alag task mein chalta hai (ek time pe sirf ek), upload
#  kabhi nahi rukta. /swift, /toono, /aniwatch jaisa hi behaviour.
# ─────────────────────────────────────────────
_PROG_BUSY: dict = {}


async def progress_nonblocking(current, total, ud_type, prog_msg, start):
    key = f"{getattr(prog_msg, 'id', id(prog_msg))}_{ud_type}"
    final = bool(total) and current >= total
    if _PROG_BUSY.get(key) and not final:
        return

    async def _run():
        _PROG_BUSY[key] = True
        try:
            await progress_for_pyrogram(current, total, ud_type, prog_msg, start)
        except Exception:
            pass
        finally:
            _PROG_BUSY.pop(key, None)

    asyncio.ensure_future(_run())


# ─────────────────────────────────────────────
#  cover-safe send wrapper
#  ───────────────────────
#  Kuch kurigram/pyrogram versions (e.g. kurigram==2.2.22) ke
#  send_video()/reply_video() mein 'cover' kwarg support nahi hota
#  (TypeError: got an unexpected keyword argument 'cover').
#  Yeh wrapper pehle 'cover' ke saath try karta hai, aur agar wahi
#  specific TypeError aaye to automatically 'cover' hata ke retry
#  karta hai — kabhi bhi crash nahi hoga, chahe library 'cover'
#  support kare ya na kare.
# ─────────────────────────────────────────────
_THUMB_ERR_HINTS = (
    "THUMB", "COVER", "FILE_REFERENCE", "PHOTO_INVALID", "PHOTO_EXT", "PHOTO_SAVE", "MEDIA_INVALID",
    "MEDIA_EMPTY", "FILE_ID_INVALID", "IMAGE_PROCESS", "INPUTFILE", "INPUT_FILE", "WEBPAGE_MEDIA",
)
_NEVER_RETRY = ("StopTransmission", "FloodWait", "SlowmodeWait", "ChatWriteForbidden", "ChatAdminRequired",
                "ChannelPrivate", "PeerIdInvalid", "UserBannedInChannel")


def _is_thumb_error(e: BaseException) -> bool:
    name = type(e).__name__
    if name in _NEVER_RETRY:
        return False
    blob = (name + " " + str(e)).upper()
    return any(h in blob for h in _THUMB_ERR_HINTS)


async def _send_video_cover_safe(send_fn, **kwargs):
    """
    Thumbnail/cover ki wajah se upload kabhi fail nahi hona chahiye (360p/720p/1080p ek saath bhi).
    Order: (1) jaisa diya waisa  ->  (2) thumb/cover error aaye to cover hata ke  ->  (3) thumb bhi hata ke.
    Video bina thumbnail ke bhi jaa jaata hai, failed upload se behtar hai.
    """
    try:
        return await _send_video_cover_safe_inner(send_fn, **dict(kwargs))
    except asyncio.CancelledError:
        raise
    except TypeError:
        raise
    except Exception as e:
        if not _is_thumb_error(e):
            raise
        err = e
    steps = []
    if kwargs.get("cover"):
        steps.append(("cover", {k: v for k, v in kwargs.items() if k != "cover"}))
    if kwargs.get("thumb"):
        steps.append(("cover+thumb", {k: v for k, v in kwargs.items() if k not in ("cover", "thumb")}))
    for label, kw in steps:
        LOGGER.warning(f"[Upload] thumbnail error ({type(err).__name__}: {str(err)[:120]}) — {label} hata ke dobara try")
        try:
            return await _send_video_cover_safe_inner(send_fn, **dict(kw))
        except asyncio.CancelledError:
            raise
        except TypeError:
            raise
        except Exception as e2:
            if not _is_thumb_error(e2):
                raise
            err = e2
    raise err


async def _send_video_cover_safe_inner(send_fn, **kwargs):
    # kurigram/pyrogram ke send_video mein 'file_name' aur 'cover'
    # kwargs support nahi hote — pehle with all kwargs try karo,
    # TypeError aane pe unsupported kwarg strip karke retry karo.
    _maybe_unsupported = ("file_name", "cover")
    try:
        return await send_fn(**kwargs)
    except TypeError as e:
        err_str = str(e)
        stripped_any = False
        for kw in _maybe_unsupported:
            # FIX: sirf kwargs mein exist check karo — err_str match zaruri nahi
            # kyunki error message format library se library alag hota hai
            if kw in kwargs and (kw in err_str or "unexpected keyword argument" in err_str):
                LOGGER.warning(f"[Upload] '{kw}' kwarg unsupported, hata ke retry: {e}")
                kwargs.pop(kw)
                stripped_any = True
        if stripped_any:
            try:
                return await send_fn(**kwargs)
            except TypeError as e2:
                err_str2 = str(e2)
                for kw in list(_maybe_unsupported):
                    if kw in kwargs and (kw in err_str2 or "unexpected keyword argument" in err_str2):
                        LOGGER.warning(f"[Upload] '{kw}' 2nd pass strip: {e2}")
                        kwargs.pop(kw)
                return await send_fn(**kwargs)
        raise


# ─────────────────────────────────────────────
#  User session DB helpers
# ─────────────────────────────────────────────
async def _get_user_session(user_id: int):
    user = await db._get_user(user_id)
    return user.get("user_session", None)


# ── SHARED uploader client ──────────────────────────────────────────────
# Pehle har file ke liye naya Client (+ naya connect, + naye sessions) banta tha.
# Same session_string se kai Client ek saath => Telegram connect reject karta tha =>
# file bot-fallback pe girti thi (slow, ~500 KB/s). Ab user ke liye EK hi client
# banta hai; saari parallel files usi ko share karti hain. Callers pehle jaisa hi
# `await uc.disconnect()` karte hain — woh ab sirf "release" hai (refcount);
# asli disconnect tab hota hai jab koi use na kar raha ho aur _SHARED_IDLE sec beet jayein.
_SHARED = {}          # user_id -> dict(uc, refs, session, real_disconnect, idle)
_SHARED_LOCKS = {}    # user_id -> asyncio.Lock
_SHARED_IDLE = int(os.getenv("UPLOADER_IDLE_CLOSE", "600"))    # sec — connected client agle upload ke liye ready rahe


async def _really_close(ent):
    if ent.get("idle"):
        ent["idle"].cancel()
        ent["idle"] = None
    uc = ent["uc"]
    try:
        await turbo_upload.close_pool(uc)
    except Exception:
        pass
    try:
        await ent["real_disconnect"]()
    except Exception:
        pass


def _schedule_idle_close(user_id, ent):
    if ent.get("idle"):
        ent["idle"].cancel()

    async def _later():
        try:
            await asyncio.sleep(_SHARED_IDLE)
        except asyncio.CancelledError:
            return
        if ent["refs"] <= 0 and _SHARED.get(user_id) is ent:
            _SHARED.pop(user_id, None)
            await _really_close(ent)

    ent["idle"] = asyncio.ensure_future(_later())


async def _make_uploader_client(user_id: int, max_transmissions: int = 8):
    session_str = await _get_user_session(user_id)
    if not session_str:
        return None

    lock = _SHARED_LOCKS.get(user_id)
    if lock is None:
        lock = _SHARED_LOCKS[user_id] = asyncio.Lock()

    async with lock:
        ent = _SHARED.get(user_id)
        if ent and ent["session"] == session_str and getattr(ent["uc"], "is_connected", False):
            ent["refs"] += 1
            if ent.get("idle"):
                ent["idle"].cancel()
                ent["idle"] = None
            return ent["uc"]
        if ent:                                   # purana/toota hua client — saaf karo
            _SHARED.pop(user_id, None)
            await _really_close(ent)

        try:
            uc = Client(
                "uploader_user",
                session_string=session_str,
                api_id=api_id,
                api_hash=api_hash,
                in_memory=True,
                # Upload ab turbo_upload.py ke apne session pool se hota hai; yeh value
                # sirf pyrogram ke original fallback path (save_file) ke liye hai.
                max_concurrent_transmissions=max(max_transmissions, 8),
                workers=32,
                sleep_threshold=60,
            )
            await uc.connect()
        except Exception as e:
            # pehle yeh error chupchap nigal liya jata tha => bot fallback/serial upload
            LOGGER.error(f"[Upload] uploader client connect FAILED: {e!r}")
            return None

        ent = {"uc": uc, "refs": 1, "session": session_str,
               "real_disconnect": uc.disconnect, "idle": None}

        # Upload ke media sessions background mein abhi bana lo (file ka wait nahi karna padega)
        try:
            asyncio.ensure_future(turbo_upload.prewarm(uc))
        except Exception:
            pass

        async def _release():
            ent["refs"] = max(0, ent["refs"] - 1)
            if ent["refs"] == 0:
                _schedule_idle_close(user_id, ent)

        uc.disconnect = _release                  # callers ka `await uc.disconnect()` = release
        _SHARED[user_id] = ent
        return uc


async def prewarm_uploader(user_id: int):
    """Download shuru hote hi bulao: user client connect + upload sessions taiyar.
    Chupchap fail ho jaata hai; client release hote hi idle-timer chalu (_SHARED_IDLE)."""
    try:
        uc = await asyncio.wait_for(_make_uploader_client(user_id), timeout=40)
        if uc is not None:
            await uc.disconnect()      # sirf release — asli close idle ke baad
    except Exception:
        pass


# ─────────────────────────────────────────────
#  User client se upload karo —
#  Strategy:
#    1. User client → LOG_CHANNEL mein upload karo
#       (user already admin hai wahan)
#    2. Bot → LOG_CHANNEL se target chat mein forward karo
#       (instant, no re-upload, no bandwidth)
#    3. LOG_CHANNEL ka message rehne do — wahi log bhi hai!
#       (alag se log send karne ki zaroorat nahi)
# ─────────────────────────────────────────────
async def _upload_via_user_then_forward(
    uc, message, msg, new_file, send_kwargs, media_type="video",
    skip_forward=False
):
    """
    Strategy (cover ke saath sahi kaam karne ke liye):

    NORMAL mode (skip_forward=False):
      1. User client → seedha TARGET CHAT mein upload karo (cover ke saath) ✅
      2. Bot → LOG_CHANNEL mein alag se log bhejo (bina cover, file_id se)

    BOT mode (skip_forward=True):
      1. User client → LOG_CHANNEL mein upload karo (cover ke saath)
      2. Forward skip — sirf log channel pe rehega

    WHY: forward_messages aur copy_message dono Telegram mein cover preserve
    nahi karte. Seedha target chat mein upload karna hi ek reliable tarika hai.
    """
    # Strip progress, reply_to, file_name (kurigram unsupported) — cover RAKHNA hai!
    _strip_keys = ("reply_to_message_id", "progress", "progress_args", "file_name")
    safe_kwargs = {k: v for k, v in send_kwargs.items() if k not in _strip_keys}

    try:
        if skip_forward:
            # ── Bot mode: LOG_CHANNEL mein upload (cover ke saath try) ──
            if media_type == "video":
                saved = await _send_video_cover_safe(
                    uc.send_video,
                    chat_id=log,
                    video=new_file,
                    progress=send_kwargs.get("progress"),
                    progress_args=send_kwargs.get("progress_args"),
                    **safe_kwargs,
                )
            else:
                saved = await uc.send_document(
                    chat_id=log,
                    document=new_file,
                    progress=send_kwargs.get("progress"),
                    progress_args=send_kwargs.get("progress_args"),
                    **safe_kwargs,
                )
            return saved

        # ── Normal mode: seedha TARGET CHAT mein upload karo (cover ke saath) ──
        # reply_to_message_id bhi add karo target chat ke liye
        target_kwargs = dict(safe_kwargs)
        reply_to = send_kwargs.get("reply_to_message_id")
        if reply_to:
            target_kwargs["reply_to_message_id"] = reply_to

        if media_type == "video":
            resp = await _send_video_cover_safe(
                uc.send_video,
                chat_id=message.chat.id,
                video=new_file,
                progress=send_kwargs.get("progress"),
                progress_args=send_kwargs.get("progress_args"),
                **target_kwargs,
            )
        else:
            resp = await uc.send_document(
                chat_id=message.chat.id,
                document=new_file,
                progress=send_kwargs.get("progress"),
                progress_args=send_kwargs.get("progress_args"),
                **target_kwargs,
            )

        # ── Log channel mein alag se bhejo (bina cover, file_id se — fast) ──
        # Background mein: upload ka result/link turant milta hai, log post ka wait nahi.
        if resp:
            log_kwargs = {k: v for k, v in safe_kwargs.items()
                          if k not in ("cover", "supports_streaming")}

            async def _log_post():
                try:
                    if media_type == "video" and resp.video:
                        await app.send_video(
                            chat_id=log,
                            video=resp.video.file_id,
                            **log_kwargs,
                        )
                    elif media_type == "doc" and resp.document:
                        await app.send_document(
                            chat_id=log,
                            document=resp.document.file_id,
                            **log_kwargs,
                        )
                except Exception:
                    pass  # Log fail hona main upload ko affect na kare

            asyncio.ensure_future(_log_post())

        return resp

    except Exception as e:
        raise e


# ─────────────────────────────────────────────
#  Caption helpers
# ─────────────────────────────────────────────
def build_caption(original_caption, filename, resolution):
    if not original_caption:
        return os.path.splitext(filename)[0] + ".mp4"
    caption = original_caption
    res_label = {
        'OG': None, '2160': '2160p', '1080': '1080p',
        '720': '720p', '576': '576p', '480': '480p'
    }.get(str(resolution), '480p')
    if res_label:
        for pat in ['2160p', '1080p', '720p', '576p', '480p', '4K', 'FHD', 'HD']:
            if re.search(pat, caption, re.IGNORECASE):
                caption = re.sub(pat, res_label, caption, count=1, flags=re.IGNORECASE)
                break
    caption = re.sub(r'\.(mkv|avi|mov|flv|wmv|ts|m4v)$', '.mp4', caption, flags=re.IGNORECASE)
    return caption.strip()


def build_filename(caption, ext='.mp4'):
    name = re.sub(r'[<>:"/\\|?*]', '', caption).strip()
    if not name.endswith(ext):
        name = os.path.splitext(name)[0] + ext
    return name


def add_caption_tag(caption, tag, ext='.mp4'):
    """Default caption ke end mein (extension se pehle) ek extra tag lagao — jaise [Fan Dub].
    'AnimeName S01E09 in Hindi 480p [@SBANIME].mp4' -> 'AnimeName S01E09 in Hindi 480p [@SBANIME] [Fan Dub].mkv'"""
    base = re.sub(r'\.(mp4|mkv|avi|mov|flv|wmv|ts|m4v|webm)$', '', (caption or '').strip(), flags=re.IGNORECASE).strip()
    return f"{base} {tag}{ext}" if tag else f"{base}{ext}"


async def apply_swap(caption, user_id):
    swap_rules = await db.get_swap(user_id)
    if not swap_rules:
        return caption
    for old, new in swap_rules.items():
        caption = caption.replace(old, new)
    return caption


# ─────────────────────────────────────────────
#  upload_to_tg
# ─────────────────────────────────────────────
# Parallel qualities (jaise /adh All): (gate, key) set karo to bytes SAB ek saath upload honge,
# lekin message "send" hone se pehle apni baari ka wait (480p -> 720p -> 1080p) — swift jaisa.
ORDER_GATE = contextvars.ContextVar("upload_order_gate", default=None)


def _gate_install(uc, path: str, gate, key: str, msg):
    reg = getattr(uc, "_gate_reg", None)
    if reg is None:
        reg = {}
        uc._gate_reg = reg
        orig_save = uc.save_file

        async def _save_then_wait(p, *a, **kw):
            ent = reg.get(p) if isinstance(p, str) else None
            res = await orig_save(p, *a, **kw)
            if ent and ent[0] is not None:
                g, q, m, pf, ql = ent
                try:
                    await m.edit(f"{pf}⏳ <b>{ql} upload ho gaya — order ka wait...</b>")
                except Exception:
                    pass
                await g.wait_turn(q)
            return res

        uc.save_file = _save_then_wait
    reg[str(path)] = (gate, key, msg, "", key)
    return reg


async def _send_cover_photo(path):
    """Auto-thumb ko log channel pe photo bhejke uska file_id (video cover) lo."""
    sent = await app.send_photo(log, photo=path)
    return sent.photo.file_id


async def upload_to_tg(new_file, message, msg, resolution='480', *, user_id=None,
                       source_name=None, tag=None, ext=None, custom_caption=None, caption_ext='.mp4'):
    """user_id / source_name / tag / ext — sirf /sync (fan dub) ke liye optional:
         user_id     : message.from_user bot ho sakta hai (callback), isliye asli user ki id
         source_name : caption isi (original) file ke naam se banao
         tag         : default caption ke end mein extra tag, jaise "[Fan Dub]"
         ext         : output extension (".mkv") — warna purana behaviour (.mp4 naam)
         custom_caption : bana-banaya caption (extension ke bina) — auto caption/style skip; dikhne wale text ke end
                          mein caption_ext (".mp4") lagta hai, asli file ka naam ext (.mkv) hi rehta hai
    Baaki sab (caption style, swap, thumbnail, cover, channel upload) bilkul /url jaisa."""
    c_time = time.time()
    filename = os.path.basename(new_file)

    # /url, /ddl, /dl jaisi commands caption mein nahi aani chahiye
    # Agar message.text mein command hai toh sirf filename use karo
    raw_text = message.caption or message.text or ''
    if source_name:
        original_caption = os.path.splitext(source_name)[0]
    elif raw_text.strip().startswith('/'):
        # Command message hai — filename se caption banao
        original_caption = os.path.splitext(filename)[0]
    else:
        original_caption = raw_text or os.path.splitext(filename)[0]

    uid = user_id or message.from_user.id
    user_blacklist = await db.get_blacklist(uid)
    caption_channel = await get_community_tag(uid, all_names=True)
    _out_ext = ext or '.mp4'
    if custom_caption:
        caption = custom_caption + (caption_ext or '')
        caption = await apply_swap(caption, uid)
    else:
        caption = smart_caption(original_caption, new_file, resolution, channel=caption_channel, blacklist=user_blacklist)
        caption = await apply_swap(caption, uid)
        if tag:
            caption = add_caption_tag(caption, tag, _out_ext)

    # Styled caption + rename ke liye PURANA path (anime-info isi se nikalta hai) yaad rakho
    src_path_for_caption = new_file

    new_filename = build_filename(caption, _out_ext)
    new_path = os.path.join(os.path.dirname(new_file), new_filename)
    try:
        if new_file != new_path:
            os.rename(new_file, new_path)
            new_file = new_path
    except Exception:
        pass

    # ── SPEED: neeche ke saare kaam ab EK SAATH chalte hain (pehle ek ke baad ek) ──
    #   uploader client connect  |  ffprobe (duration+w+h, 1 call)  |
    #   thumbnail (custom cache / TMDB cache / ffmpeg)  |  styled caption (genre lookup)
    custom_thumb = await db.get_thumbnail(uid)
    uc_task = asyncio.ensure_future(_make_uploader_client(uid))
    probe_task = asyncio.ensure_future(probe_media_async(new_file))

    async def _bold_caption():
        if custom_caption:                       # /sync: user ka diya hua exact format — style template se mat badlo
            return f'<b>{caption}</b>'
        # GLOBAL caption style (/caption_style) — /upload, /url (manual + auto), sab isi
        # function (upload_to_tg) se guzarte hain, isliye ek hi jagah fix sabhi jagah lagta hai.
        style_id = caption_style.get_current_style_id()
        if style_id == caption_style.DEFAULT_STYLE_ID:
            return f'<b>{caption}</b>'
        try:
            cap_data = get_caption_data(
                original_caption, src_path_for_caption, resolution,
                channel=caption_channel, blacklist=user_blacklist,
            )
            cap_data["genres"] = await caption_style.lookup_genres(cap_data["anime_name"])
            if tag:
                _t = tag.strip("[] ")
                _a = cap_data.get("audio") or "—"
                cap_data["audio"] = _t if _a == "—" else f"{_a} ({_t})"
            out = caption_style.render_caption_html(style_id, cap_data)
            return await apply_swap(out, uid)
        except Exception as e:
            LOGGER.warning(f"[CaptionStyle] Styled caption build failed, falling back to default: {e}")
            return f'<b>{caption}</b>'

    async def _dl_thumb(fid, path):
        return await app.download_media(fid, file_name=path)

    async def _prepare_thumb():
        if custom_thumb:
            t = await fetch_custom_thumb(custom_thumb, download_dir, _dl_thumb)
            if t:
                return t
        band_text = await get_community_tag(uid)
        t = await get_tmdb_thumbnail(new_file, download_dir, band_text=band_text)
        if not t:
            pr = await probe_task
            t = await get_thumbnail_async(new_file, download_dir,
                                          (pr.get("duration") or 0) / 4, band_text=band_text)
        return t

    uc = None
    try:
        thumb, probe, bold_caption = await asyncio.gather(
            _prepare_thumb(), probe_task, _bold_caption())
    except BaseException:
        uc_task.cancel()
        raise
    uc = await uc_task

    duration = int(probe.get("duration") or 0)
    width = probe.get("width") or 1280
    height = probe.get("height") or 720

    _gate_info = ORDER_GATE.get()
    _gate = _gkey = _greg = None
    if _gate_info:
        _gate, _gkey = _gate_info
        try:
            if uc is not None:
                _greg = _gate_install(uc, new_file, _gate, _gkey, msg)
            else:
                await _gate.wait_turn(_gkey)     # user-session nahi => parallel nahi, order bachao
        except Exception as _ge:
            LOGGER.warning(f"[Upload] order-gate install fail: {_ge!r}")

    _resp = None
    _cover = custom_thumb if custom_thumb else None
    # FIX: custom thumb na ho to bhi auto poster-thumb ko cover banao (/adh, /url, /anime sab
    # isi path se guzarte hain) — pehle sirf `thumb=` jaata tha jo player mein cover nahi dikhata.
    if not _cover and thumb and os.path.isfile(thumb):
        try:
            _cover = await cached_cover_id(thumb, _send_cover_photo)
        except Exception as _ce:
            LOGGER.warning(f"[Upload] auto-cover fail: {_ce!r}")
            _cover = None
    try:
        if await db.get_upload_as_doc(uid) is True:
            link = await upload_doc(
                message, msg, c_time, bold_caption, new_file, new_filename,
                uploader_client=uc
            )
        else:
            # cover = custom_thumb FILE_ID (DB se mila Telegram file_id) —
            # Local path nahi, file_id chahiye cover ke liye (aiogram bot ki tarah)
            # thumb (local path) = gallery preview; cover (file_id) = video player background
            _resp = await upload_video(
                message, msg, new_file, bold_caption,
                c_time, thumb, duration, width, height,
                file_name=new_filename,
                cover=_cover,
                uploader_client=uc
            )
            link = _resp.link if _resp else None
    finally:
        if _greg is not None:
            _greg.pop(str(new_file), None)
        if _gate is not None:
            _gate.done(_gkey)        # send ho gaya (ya fail) — agli quality chale
        if uc:
            try:
                await uc.disconnect()
            except Exception:
                pass

    if thumb and os.path.isfile(thumb):
        try:
            os.remove(thumb)
        except Exception:
            pass

    # ── Auto Channel Upload ──
    # User ke linked channels check karo aur file wahan bhi bhejo
    if link:
        try:
            await _upload_to_user_channels(
                user_id=uid,
                new_file=new_file,
                caption=bold_caption,
                user_message=link,
                duration=duration,
                width=width,
                height=height,
                filename=new_filename,
                cover=_cover,
                src_msg=_resp,
            )
        except Exception as e:
            # Channel upload fail ho toh main upload ko affect na kare
            print(f"[Channel Upload Error] {e}")

    return link


# ─────────────────────────────────────────────
#  upload_video
# ─────────────────────────────────────────────
async def upload_video(message, msg, new_file, caption, c_time, thumb,
                       duration, width, height, file_name=None, cover=None,
                       uploader_client=None, progress=None, progress_args=None,
                       skip_forward=False):
    # progress/progress_args override — caller custom progress callback de sakta hai
    # (e.g. swift_downloader 50% staggered upload ke liye)
    _progress_fn   = progress      if progress      is not None else progress_nonblocking
    _progress_args = progress_args if progress_args is not None else ("📤 Uploading...", msg, c_time)

    send_kwargs = dict(
        supports_streaming=True,
        parse_mode=ParseMode.HTML,
        caption=caption,
        thumb=thumb,
        duration=duration,
        width=width,
        height=height,
        file_name=file_name,
        progress=_progress_fn,
        progress_args=_progress_args,
    )
    if cover:
        send_kwargs['cover'] = cover

    resp = None

    if uploader_client:
        try:
            # User → log channel upload, bot → log channel se forward
            resp = await _upload_via_user_then_forward(
                uploader_client, message, msg, new_file, send_kwargs, media_type="video",
                skip_forward=skip_forward
            )
        except Exception:
            resp = None

    if resp is None:
        if skip_forward:
            # Bot mode fallback — seedha log channel pe upload karo
            log_kwargs = {k: v for k, v in send_kwargs.items()
                          if k not in ("progress", "progress_args")}
            try:
                resp = await _send_video_cover_safe(app.send_video, chat_id=log, video=new_file, **log_kwargs)
            except Exception as _e:
                LOGGER.error(f"[Upload] Bot fallback (skip_forward) failed: {_e}")
                resp = None
        else:
            # Normal fallback — target chat pe upload
            try:
                resp = await _send_video_cover_safe(message.reply_video, video=new_file, **send_kwargs)
            except Exception as _e:
                LOGGER.error(f"[Upload] Bot fallback failed: {_e}")
                resp = None

            # Log channel mein bhi bhejo (bot fallback case mein)
            if resp:
                log_kwargs = dict(
                    thumb=thumb, caption=caption,
                    duration=duration, width=width,
                    height=height, parse_mode=ParseMode.HTML,
                )
                if cover:
                    log_kwargs['cover'] = cover
                try:
                    await _send_video_cover_safe(app.send_video, chat_id=log, video=resp.video.file_id, **log_kwargs)
                except Exception:
                    pass

    return resp  # Message object return karo (swift ke liye .id chahiye)


# ─────────────────────────────────────────────
#  upload_doc
# ─────────────────────────────────────────────
async def upload_doc(message, msg, c_time, caption, new_file, file_name=None,
                     uploader_client=None):

    send_kwargs = dict(
        file_name=file_name,
        caption=caption,
        parse_mode=ParseMode.HTML,
        progress=progress_nonblocking,
        progress_args=("📤 Uploading...", msg, c_time),
    )

    resp = None

    if uploader_client:
        try:
            resp = await _upload_via_user_then_forward(
                uploader_client, message, msg, new_file, send_kwargs, media_type="doc"
            )
        except Exception:
            resp = None

    if resp is None:
        # Bot fallback — directly upload
        resp = await message.reply_document(new_file, **send_kwargs)

        # Log channel mein bhi bhejo (bot fallback case mein)
        if resp:
            try:
                await app.send_document(
                    log, resp.document.file_id,
                    caption=caption, parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

    return resp.link


# ─────────────────────────────────────────────
#  Audio Filter using FFmpeg
#  Input: file path + "Hindi" ya "Hindi+Tamil" ya "All"
#  Output: filtered file path (naya file)
# ─────────────────────────────────────────────
async def _filter_audio_tracks(input_path: str, languages: str, output_dir: str) -> str:
    """
    Specified language tracks hi rakhta hai, baaki remove karta hai.
    languages = "Hindi" / "Hindi+Tamil" / "All"
    Returns: output file path (agar filter hua) ya original path (agar All/fail)
    """
    if not languages or languages.strip().lower() == "all":
        return input_path

    # Language name → ISO 639-2 code mapping
    lang_to_iso = {
        'hindi': 'hin', 'english': 'eng', 'tamil': 'tam',
        'telugu': 'tel', 'japanese': 'jpn', 'korean': 'kor',
        'chinese': 'chi', 'bengali': 'ben', 'marathi': 'mar',
        # Direct ISO codes bhi accept karo
        'hin': 'hin', 'eng': 'eng', 'tam': 'tam', 'tel': 'tel',
        'jpn': 'jpn', 'kor': 'kor', 'chi': 'chi', 'ben': 'ben',
    }

    iso_to_name = {v: k.capitalize() for k, v in lang_to_iso.items()}

    # Requested languages parse karo
    req_langs = [l.strip().lower() for l in languages.replace('+', ',').split(',')]
    req_iso = set()
    for r in req_langs:
        if r in lang_to_iso:
            req_iso.add(lang_to_iso[r])

    if not req_iso:
        return input_path

    try:
        # FFprobe se audio streams lo
        result = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_streams', input_path],
            capture_output=True, text=True, timeout=30
        )
        import json
        data_j = json.loads(result.stdout)

        audio_tracks = []
        for stream in data_j.get('streams', []):
            if stream.get('codec_type') == 'audio':
                tags = stream.get('tags', {})
                lang_code = tags.get('language', tags.get('LANGUAGE', 'und')).lower().strip()
                audio_tracks.append({
                    'index': stream['index'],
                    'lang': lang_code,
                })

        if not audio_tracks:
            return input_path

        # Match karo
        keep_indices = [t['index'] for t in audio_tracks if t['lang'] in req_iso]

        if not keep_indices:
            # Koi match nahi mila — pehla track rakho
            keep_indices = [audio_tracks[0]['index']]

        if len(keep_indices) >= len(audio_tracks):
            # Sab tracks match kiye — filter karne ki zaroorat nahi
            return input_path

        # FFmpeg command banao
        base = os.path.splitext(os.path.basename(input_path))[0]
        output_path = os.path.join(output_dir, f"ch_filtered_{int(time.time())}_{base}.mkv")

        cmd = ['ffmpeg', '-y', '-i', input_path, '-map', '0:v:0']
        for idx in keep_indices:
            cmd.extend(['-map', f'0:{idx}'])
        cmd.extend(['-map', '0:s?', '-c', 'copy', output_path])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE
        )
        await proc.communicate()

        if os.path.exists(output_path) and os.path.getsize(output_path) > 1024 * 1024:
            return output_path

        return input_path

    except Exception as e:
        print(f"[Audio Filter Error] {e}")
        return input_path


# ─────────────────────────────────────────────
#  Auto Channel Upload
#  User ke saare linked channels mein file bhejo
# ─────────────────────────────────────────────
async def _upload_to_user_channels(
    user_id: int,
    new_file: str,
    caption: str,
    user_message,          # upload_to_tg ka return value (message link string)
    duration: int,
    width: int,
    height: int,
    filename: str,
    cover=None,            # ← cover pic file_id (Telegram) — video player background
    src_msg=None,          # ← abhi upload hua Message (copy fast-path ke liye)
):
    """
    User ke linked channels mein file upload karo.
    - No audio filter → Direct forward (fast)
    - Audio filter hai → FFmpeg filter → Re-upload
    """
    channels = await db.get_channels(user_id)
    if not channels:
        return

    # File abhi disk pe honi chahiye
    if not os.path.isfile(new_file):
        print("[Channel Upload] File not found on disk, skipping.")
        return

    # ── SPEED ──────────────────────────────────────────────────────────────────────
    # Pehle: har channel ke liye (1) thumbnail dobara (TMDB + ffmpeg) aur (2) poori file
    # bot se dobara upload (bandwidth + minutes). Ab:
    #   * jis channel pe audio-filter nahi aur custom cover nahi => server-side COPY
    #     (copy_message): zero upload, ek second se kam. Fail ho to purana re-upload path.
    #   * thumbnail sirf tab banta hai jab re-upload ki zaroorat pade, aur SIRF EK BAAR.
    _thumb_box = {"path": None, "made": False}

    async def _get_thumb_once():
        if _thumb_box["made"]:
            return _thumb_box["path"]
        _thumb_box["made"] = True
        custom = await db.get_thumbnail(user_id)
        if custom:
            async def _dl(fid, path):
                return await app.download_media(fid, file_name=path)
            _thumb_box["path"] = await fetch_custom_thumb(custom, download_dir, _dl)
        if not _thumb_box["path"]:
            band_text = await get_community_tag(user_id)
            t = await get_tmdb_thumbnail(new_file, download_dir, band_text=band_text)
            if not t:
                t = await get_thumbnail_async(new_file, download_dir, duration / 4, band_text=band_text)
            _thumb_box["path"] = t
        return _thumb_box["path"]

    try:
        for idx, ch in enumerate(channels):
            channel_id = ch.get('channel_id')
            languages = ch.get('languages', 'All')
            channel_title = ch.get('channel_title', str(channel_id))

            if not channel_id:
                continue

            # Naya episode aa raha hai -> pichhle episode ke schedule/end msgs hatao (restart-proof)
            try:
                from ..old_msgs import purge_old_bot_msgs
                await purge_old_bot_msgs(app, channel_id)
            except Exception as _pe:
                print(f"[Channel Upload] old msgs purge fail: {_pe}")

            try:
                needs_filter = languages.strip().lower() != 'all'

                # ── FAST PATH: server-side copy (no re-upload) ──
                if (not needs_filter and not cover and src_msg is not None
                        and getattr(src_msg, "id", None)):
                    try:
                        await app.copy_message(
                            chat_id=channel_id,
                            from_chat_id=src_msg.chat.id,
                            message_id=src_msg.id,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                        )
                        print(f"[Channel Upload] ⚡ Copied (no re-upload): {channel_title}")
                        await asyncio.sleep(1)   # flood wait se bachne ke liye
                        continue
                    except (ChannelInvalid, ChannelPrivate, ChatIdInvalid, PeerIdInvalid):
                        raise
                    except Exception as e:
                        print(f"[Channel Upload] copy failed for {channel_title} ({e}) — re-upload pe fallback")

                if not os.path.isfile(new_file):
                    print(f"[Channel Upload] File missing, skip {channel_title}")
                    continue

                thumb = await _get_thumb_once()

                if needs_filter:
                    # ── Audio filter lagao aur direct upload karo ──
                    print(f"[Channel Upload] Filtering audio ({languages}) for {channel_title}")
                    filtered_file = await _filter_audio_tracks(
                        new_file, languages, os.path.dirname(new_file)
                    )

                    await app.send_video(
                        chat_id=channel_id,
                        video=filtered_file,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        duration=duration,
                        width=width,
                        height=height,
                        thumb=thumb,
                        cover=cover,
                        supports_streaming=True,
                    )

                    # Filtered file cleanup karo (original nahi)
                    if filtered_file != new_file and os.path.isfile(filtered_file):
                        try:
                            os.remove(filtered_file)
                        except Exception:
                            pass

                else:
                    print(f"[Channel Upload] Uploading to {channel_title}")
                    try:
                        await app.send_video(
                            chat_id=channel_id,
                            video=new_file,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            duration=duration,
                            width=width,
                            height=height,
                            thumb=thumb,
                            cover=cover,
                            supports_streaming=True,
                        )
                    except Exception as e:
                        print(f"[Channel Upload] Direct upload failed for {channel_title}: {e}")

                print(f"[Channel Upload] ✅ Done: {channel_title}")
                await asyncio.sleep(2)  # Flood wait se bachne ke liye

            except (ChannelInvalid, ChannelPrivate, ChatIdInvalid, PeerIdInvalid) as e:
                print(f"[Channel Upload] ❌ Invalid channel {channel_title}: {e}")
            except Exception as e:
                print(f"[Channel Upload] ❌ Error for {channel_title}: {e}")
    finally:
        t = _thumb_box["path"]
        if t and os.path.isfile(t):
            try:
                os.remove(t)
            except Exception:
                pass
