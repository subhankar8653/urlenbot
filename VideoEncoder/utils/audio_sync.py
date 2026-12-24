"""
audio_sync.py — Fan-dub audio ko ORIGINAL video ke saath sync karne ka engine.

Kaam:
  1) fan-dub file aur original file mein offset (lag) + drift (speed farak, jaise 25fps PAL vs 23.976) nikalna
  2) original video (+ subtitles, + chahe to original audios) ke saath fan-dub audio ko usi hisaab se
     shift / tempo-correct karke mux karna

Offset kaise nikalta hai (dub ki awaaz alag hoti hai, isliye awaaz pe bharosa nahi):
  • VIDEO fingerprint — dono videos ko 24 fps, 32x18 gray mein badal ke "motion energy" + "brightness change"
    ka signal banata hai (scene cuts / hilna-dulna). Dono file ke video SAME footage hain, to ye signal
    bilkul match karta hai chahe encode / resolution / dub alag ho. Normalized cross-correlation (FFT) se lag.
  • AUDIO envelope — dono ke audio ki "tez/dheemi" pattern (music/SFX). Video match na ho (alag crop/logo)
    to ye fallback.
  • Video file mein 3 jagah (12% / 50% / 85%) check hota hai — teeno se offset + drift (linear fit).

Sab numpy se (poster_engine ke liye numpy pehle se requirements mein hai).
"""

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

FPS = 24                    # video signature rate
ENV_RATE = 100              # audio envelope rate (Hz)
DEFAULT_LAG_MAX = 150.0     # fan file original se itna (sec) aage/peeche ho sakti hai
WIN_FRACS = (0.12, 0.50, 0.85)


class SyncError(Exception):
    pass


# ───────────── cancel hook (thread-local): bot ka ❌ Cancel ffmpeg ko bhi rok de ─────────────
_TL = threading.local()


class SyncLog:
    """Ek sync job ka poora log (har ffmpeg command, return code, stderr, signal stats) — fail hone par file bana ke
    user ko bheja jaata hai taaki wajah dikh sake."""

    def __init__(self):
        self.lines = []
        self.t0 = time.time()

    def add(self, msg: str):
        self.lines.append(f"[{time.time() - self.t0:7.1f}s] {msg}")

    def text(self) -> str:
        return "\n".join(self.lines)


def set_log(log):
    _TL.log = log


def log(msg: str):
    lg = getattr(_TL, "log", None)
    if lg is not None:
        try:
            lg.add(str(msg))
        except Exception:
            pass


def _short_cmd(cmd) -> str:
    return " ".join(str(x) if " " not in str(x) else f'"{x}"' for x in cmd)[:900]


def env_info() -> str:
    out = []
    for tool in ("ffmpeg", "ffprobe"):
        path = shutil.which(tool)
        try:
            v = subprocess.run([path or tool, "-version"], capture_output=True, text=True, timeout=15).stdout.splitlines()[0]
        except Exception as e:
            v = f"NOT FOUND ({e})"
        out.append(f"{tool}: {v}  [{path}]")
    try:
        import numpy
        out.append(f"numpy: {numpy.__version__}")
    except Exception as e:
        out.append(f"numpy: MISSING ({e})")
    return "\n".join(out)


def set_cancel(fn):
    """fn() -> True ho to chalta hua kaam ruk jaye (SyncError 'Cancelled')."""
    _TL.cancel = fn


def _check_cancel():
    fn = getattr(_TL, "cancel", None)
    if fn is not None and fn():
        raise SyncError("Cancelled")


# Container mein ffmpeg host ke saare CPU cores ke hisaab se decoder threads kholta hai — 1080p par har thread apne
# frame buffers rakhta hai, RAM bhar ke bot OOM-kill ho jaata tha. Har input ke decoder threads seemit rakho.
def _cap_threads(cmd: list) -> list:
    if os.path.basename(str(cmd[0])) != "ffmpeg":
        return cmd
    out = []
    for x in cmd:
        if x == "-i":
            out += ["-threads", "2"]
        out.append(x)
    return out


def _popen_wait(cmd, stdout=None, stderr=None, stdin_data=None, timeout=3600, on_line=None):
    """Popen + har 0.5s cancel check. Return (returncode, stdout_bytes, stderr_bytes)."""
    cmd = _cap_threads(cmd)
    p = subprocess.Popen(cmd, stdout=stdout, stderr=stderr, stdin=subprocess.PIPE if stdin_data else subprocess.DEVNULL)
    out_chunks, err_chunks = [], []
    t0 = time.time()

    def _pump(pipe, sink, cap=None):
        try:
            _kept = 0
            for chunk in iter(lambda: pipe.read(65536), b""):
                if cap is None or _kept < cap:   # stderr corrupt file par bahut bada ho sakta hai — sirf 1MB rakho, baaki drain
                    sink.append(chunk)
                    _kept += len(chunk)
        except Exception:
            pass

    threads = []
    if p.stdout is not None:
        threads.append(threading.Thread(target=_pump, args=(p.stdout, out_chunks), daemon=True))
    if p.stderr is not None:
        threads.append(threading.Thread(target=_pump, args=(p.stderr, err_chunks, 1_000_000), daemon=True))
    for th in threads:
        th.start()
    if stdin_data:
        try:
            p.stdin.write(stdin_data)
            p.stdin.close()
        except Exception:
            pass
    try:
        while p.poll() is None:
            try:
                _check_cancel()
            except SyncError:
                p.kill()
                raise
            if time.time() - t0 > timeout:
                p.kill()
                raise SyncError("ffmpeg timeout")
            if on_line:
                on_line(out_chunks)
            time.sleep(0.4)
    finally:
        for th in threads:
            th.join(timeout=2)
    rc, ob, eb = p.returncode, b"".join(out_chunks), b"".join(err_chunks)
    try:
        log(f"CMD rc={rc} {time.time() - t0:.1f}s out={len(ob)}B :: {_short_cmd(cmd)}"
            + (f"\n      stderr: {eb.decode('utf-8', 'ignore')[-500:].strip()}" if rc != 0 or (not ob and eb) else ""))
    except Exception:
        pass
    return rc, ob, eb


async def aprobe(path: str, timeout: int = 60) -> dict:
    """probe() ka ASYNC roop — thread-pool use nahi karta (pool bhara ho to bhi turant chalta hai)."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        proc = await asyncio.create_subprocess_exec(
            ffprobe, "-v", "error", "-show_entries",
            "stream=index,codec_type,codec_name,channels,sample_rate,duration,r_frame_rate,width,height:"
            "stream_tags=language,title:format=duration", "-of", "json", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        raise SyncError("ffprobe timeout — file padhne mein bahut der lagi")
    except FileNotFoundError:
        raise SyncError("ffprobe install nahi hai")
    return _parse_probe(out.decode("utf-8", "ignore"))


# ───────────────────────── ffprobe ─────────────────────────
def probe(path: str) -> dict:
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    out = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "stream=index,codec_type,codec_name,channels,sample_rate,duration,r_frame_rate,width,height:"
         "stream_tags=language,title:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=90,
    )
    return _parse_probe(out.stdout)


def _parse_probe(text: str) -> dict:
    try:
        data = json.loads(text or "{}")
    except Exception as e:
        raise SyncError(f"ffprobe fail: {e}")
    info = {"duration": 0.0, "audio": [], "video": [], "sub": 0}
    try:
        info["duration"] = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        pass
    for st in data.get("streams") or []:
        t = st.get("codec_type")
        tags = st.get("tags") or {}
        if t == "audio":
            try:
                _sr = int(st.get("sample_rate") or 48000)
            except (TypeError, ValueError):
                _sr = 48000
            info["audio"].append({"index": st.get("index"), "codec": st.get("codec_name"), "sample_rate": _sr,
                                  "channels": st.get("channels") or 2,
                                  "lang": (tags.get("language") or "und").lower(),
                                  "title": tags.get("title") or ""})
        elif t == "video":
            info["video"].append({"index": st.get("index"), "w": st.get("width"), "h": st.get("height")})
        elif t == "subtitle":
            info["sub"] += 1
        if not info["duration"]:
            try:
                info["duration"] = max(info["duration"], float(st.get("duration") or 0))
            except (TypeError, ValueError):
                pass
    return info


# ───────────────────────── signals ─────────────────────────
def _np():
    try:
        import numpy as np
        return np
    except Exception as e:  # noqa: BLE001
        raise SyncError(f"numpy install nahi hai: {e}")


def _run_raw(cmd: list, timeout: int = 600) -> bytes:
    _rc, out, _err = _popen_wait(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    return out or b""


# ───────────── corrupt / adhoori file ke liye: tolerant decode + auto-repair ─────────────
# Telegram se aayi fan file kabhi-kabhi adhoori / beech mein toot-phooti hoti hai: ffmpeg rc=69 ("error rate
# exceeds") deta hai aur 0 frames. In flags se ffmpeg kharab packets chhod ke aage badhta hai.
_TOL_IN = ["-err_detect", "ignore_err", "-fflags", "+discardcorrupt+genpts"]
_TOL_GLOBAL = ["-max_error_rate", "1.0"]
_TMP_FILES: list = []
_REPAIRED: dict = {}


def _repair(path: str):
    """File ko stream-copy se naye container (mkv) mein dobara likho — toote index / kharab mp4 structure theek ho jaate
    hain aur jo data padha ja sakta hai wahi bachta hai. Return naya path ya None."""
    path = str(path)
    if path in _REPAIRED:
        return _REPAIRED[path]
    ff = shutil.which("ffmpeg") or "ffmpeg"
    out = path + ".repaired.mkv"
    cmd = [ff, "-nostdin", "-v", "error", *_TOL_GLOBAL, *_TOL_IN, "-i", path,
           "-map", "0:v:0?", "-map", "0:a?", "-c", "copy", "-sn", "-dn", "-y", out]
    res = None
    try:
        rc, _o, _e = _popen_wait(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
        if os.path.isfile(out) and os.path.getsize(out) > 1_000_000:
            _TMP_FILES.append(out)
            res = out
            log(f"repair: {os.path.basename(path)} -> {os.path.basename(out)} ({os.path.getsize(out) / 1048576:.1f}MB, rc={rc})")
        else:
            log(f"repair: fail rc={rc} (output nahi bana / bahut chhota)")
            try:
                os.remove(out)
            except OSError:
                pass
    except SyncError:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"repair: exception {e!r}")
    _REPAIRED[path] = res
    return res


def cleanup_temp():
    for f in _TMP_FILES:
        try:
            os.remove(f)
        except OSError:
            pass
    _TMP_FILES.clear()
    _REPAIRED.clear()


def integrity(path: str, probes=(0.05, 0.25, 0.5, 0.75, 0.92), seg: float = 6.0):
    """Download poora aaya ya nahi — file ke 5 jagah chhota audio (ya video) tukda strict decode karke dekho.
    Return (good, total, detail). Adhoori / zero-filled (sparse) download mein beech ke tukde decode nahi hote."""
    ff = shutil.which("ffmpeg") or "ffmpeg"
    info = probe(path)
    dur = info.get("duration") or 0.0
    if dur < 30:
        return 0, 0, "duration nahi mili"
    use_audio = bool(info["audio"])
    good = 0
    for f in probes:
        _check_cancel()
        t0 = max(0.0, min(dur * f, dur - seg - 1))
        if use_audio:
            cmd = [ff, "-nostdin", "-v", "error", "-ss", f"{t0:.2f}", "-t", f"{seg:.1f}", "-i", str(path),
                   "-map", "0:a:0", "-vn", "-sn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"]
            _rc, out, _e = _popen_wait(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            ok = len(out) // 2 >= 8000 * seg * 0.8 and _rc == 0
        else:
            cmd = [ff, "-nostdin", "-v", "error", "-ss", f"{t0:.2f}", "-t", f"{seg:.1f}", "-i", str(path),
                   "-map", "0:v:0", "-an", "-sn", "-vf", "fps=2,scale=16:16,format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
            _rc, out, _e = _popen_wait(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            ok = len(out) >= 256 * 2 * seg * 0.6 and _rc == 0
        good += 1 if ok else 0
    return good, len(probes), f"{good}/{len(probes)} jagah decode ok (duration {dur:.0f}s)"


def _diagnose(path: str):
    """Sab fail hone par log mein file ki halat likho (kitna decode hota hai)."""
    try:
        ff = shutil.which("ffmpeg") or "ffmpeg"
        rc, _o, e = _popen_wait([ff, "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0?", "-vn", "-f", "null", "-"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=240)
        lines = (e or b"").decode("utf-8", "ignore").splitlines()
        log(f"diagnose {os.path.basename(str(path))}: audio full-decode rc={rc}, error lines={len(lines)}"
            + ("\n      " + "\n      ".join(lines[:6]) if lines else ""))
    except SyncError:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"diagnose exception {e!r}")


def _frames_to_sig(raw: bytes):
    np = _np()
    fsz = 32 * 18
    n = len(raw) // fsz
    if n < FPS * 5:
        return None, None, n
    fr = np.frombuffer(raw[: n * fsz], dtype=np.uint8).reshape(n, fsz).astype(np.float32)
    motion = np.zeros(n, dtype=np.float32)
    motion[1:] = np.abs(fr[1:] - fr[:-1]).mean(axis=1)
    bright = fr.mean(axis=1)
    bchg = np.zeros(n, dtype=np.float32)
    bchg[1:] = np.abs(bright[1:] - bright[:-1])
    return motion, bchg, n


def video_signal(path: str, start: float, dur: float):
    """(motion, bright_change) — dono float32 arrays, FPS Hz. Khaali ho to (None, None).
    Tareeke (pehla chale to aage nahi): strict exact-ts → strict simple-seek → tolerant (kharab packets skip) →
    auto-repaired copy."""
    ff = shutil.which("ffmpeg") or "ffmpeg"
    st = max(0.0, start)
    vf = "scale=32:18:flags=area,format=gray"
    tail = ["-an", "-sn", "-dn", "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "gray", "-"]

    def _cmd(p, mode, tol):
        pre = [ff, "-nostdin", "-v", "error"] + (_TOL_GLOBAL if tol else [])
        inp = (_TOL_IN if tol else [])
        if mode == "exact-ts":
            return (pre + inp + ["-copyts", "-ss", f"{st:.3f}", "-t", f"{dur:.3f}", "-i", str(p)] + tail[:5]
                    + ["-vf", f"fps=fps={FPS}:start_time={st:.3f}:round=near,{vf}"] + tail[5:])
        if mode == "simple-seek":
            return (pre + inp + ["-ss", f"{st:.3f}", "-t", f"{dur:.3f}", "-i", str(p)] + tail[:5]
                    + ["-vf", f"fps={FPS},{vf}"] + tail[5:])
        return (pre + inp + ["-i", str(p), "-ss", f"{st:.3f}", "-t", f"{dur:.3f}"] + tail[:5]
                + ["-vf", f"fps={FPS},{vf}"] + tail[5:])

    attempts = [("exact-ts", path, False), ("simple-seek", path, False),
                ("exact-ts", path, True), ("simple-seek", path, True)]
    if st <= 2400:
        attempts.append(("full-decode", path, True))

    def _try(name, p, tol):
        raw = _run_raw(_cmd(p, name, tol))
        m, b, n = _frames_to_sig(raw)
        std = float(m.std()) if m is not None else -1.0
        log(f"video_signal[{name}{'+tolerant' if tol else ''}] {os.path.basename(str(p))} @{st:.0f}s+{dur:.0f}s "
            f"-> frames={n} bytes={len(raw)} motion_std={std:.3f}")
        if m is not None and std > 1e-3:
            return m, b
        return None

    for name, p, tol in attempts:
        r = _try(name, p, tol)
        if r:
            return r
    fixed = _repair(path)                                  # sab fail — file ko repair-remux karke dekho
    if fixed:
        for name, tol in (("simple-seek", True), ("full-decode", True)):
            if name == "full-decode" and st > 2400:
                continue
            r = _try(name, fixed, tol)
            if r:
                return r
    return None, None


def audio_signal(path: str, audio_idx: int, start: float, dur: float):
    """Audio ka loudness-change envelope (ENV_RATE Hz). Return float32 array ya None."""
    np = _np()
    ff = shutil.which("ffmpeg") or "ffmpeg"
    sr = 8000
    raw = b""

    def _get(p, idx, tol):
        return _run_raw([ff, "-nostdin", "-v", "error"] + (_TOL_GLOBAL + _TOL_IN if tol else [])
                        + ["-ss", f"{max(0.0, start):.3f}", "-t", f"{dur:.3f}", "-i", str(p),
                           "-map", f"0:a:{idx}", "-vn", "-sn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"])

    idxs = (audio_idx, 0) if audio_idx else (0,)
    for tol in (False, True):
        for idx in idxs:
            raw = _get(path, idx, tol)
            if len(raw) // 2 >= sr * 5:
                break
        if len(raw) // 2 >= sr * 5:
            break
    if len(raw) // 2 < sr * 5:
        fixed = _repair(path)
        if fixed:
            for idx in idxs:
                raw = _get(fixed, idx, True)
                if len(raw) // 2 >= sr * 5:
                    break
    n = len(raw) // 2
    log(f"audio_signal {os.path.basename(str(path))} @{start:.0f}s+{dur:.0f}s -> samples={n}")
    if n < sr * 5:
        return None
    x = np.frombuffer(raw[: n * 2], dtype=np.int16).astype(np.float32)
    step = sr // ENV_RATE
    m = (len(x) // step) * step
    env = np.abs(x[:m]).reshape(-1, step).mean(axis=1)
    le = np.log1p(env)                       # dhimi awaaz bhi ginti mein
    k = max(1, ENV_RATE // 5)                # 0.2s smoothing
    le = np.convolve(le, np.ones(k, dtype=np.float32) / k, mode="same")
    d = np.zeros_like(le)
    d[1:] = np.abs(le[1:] - le[:-1])
    return d.astype(np.float32)


# ───────────────────────── normalized cross-correlation ─────────────────────────
def _ncc(t, s):
    """t (n,), s (m>=n). Return ncc array (m-n+1)."""
    np = _np()
    n, m = len(t), len(s)
    t0 = t - t.mean()
    tn = math.sqrt(float((t0 * t0).sum())) + 1e-9
    cs = np.concatenate(([0.0], np.cumsum(s, dtype=np.float64)))
    cs2 = np.concatenate(([0.0], np.cumsum(s.astype(np.float64) ** 2)))
    sum_s = cs[n:] - cs[:-n]
    sum_s2 = cs2[n:] - cs2[:-n]
    var = np.maximum(sum_s2 - sum_s ** 2 / n, 1e-9)
    L = 1 << int(math.ceil(math.log2(m + n)))
    corr = np.fft.irfft(np.fft.rfft(s, L) * np.fft.rfft(t0[::-1], L), L)[n - 1: m]
    return (corr / (np.sqrt(var) * tn)).astype(np.float64)


def _best_peak(ncc, rate: float):
    """(index_float, peak, second_peak) — parabolic sub-sample refine, doosra peak ±1s ke bahar."""
    np = _np()
    k = int(np.argmax(ncc))
    p1 = float(ncc[k])
    idx = float(k)
    if 0 < k < len(ncc) - 1:
        a, b, c = float(ncc[k - 1]), float(ncc[k]), float(ncc[k + 1])
        den = (a - 2 * b + c)
        if abs(den) > 1e-12:
            idx = k + 0.5 * (a - c) / den
    ex = int(rate)                                   # 1 second
    masked = ncc.copy()
    masked[max(0, k - ex): k + ex + 1] = -1.0
    p2 = float(masked.max()) if len(masked) else -1.0
    return idx, p1, p2


@dataclass
class WinResult:
    center: float                  # original timeline ka beech (sec)
    lag: float                     # fan_t - orig_t (sec)
    score: float
    margin: float
    method: str                    # "video" / "audio"


@dataclass
class SyncResult:
    ok: bool = False
    a: float = 1.0                 # fan_t = a*T + c   (tempo)
    c: float = 0.0                 # sec
    method: str = ""
    confidence: float = 0.0
    windows: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    drift: bool = False
    segments: list = field(default_factory=list)   # [(orig_start, orig_end, lag)] — lag None = original audio
    timeline: bool = False         # True = timeline_sync engine ka result

    def lag_at(self, T: float) -> float:
        return (self.a - 1.0) * T + self.c


# Aam tempo farak (fan_t = a * orig_t): PAL speedup 25fps vs 23.976 / 24 / 25 fps conversions
A_CANDIDATES = (1.0, 23.976 / 25.0, 25.0 / 23.976, 24.0 / 25.0, 25.0 / 24.0, 23.976 / 24.0, 24.0 / 23.976)


def _resample(sig, a: float):
    """Fan signal ko 'original ke time-line' pe laao: u = (fan_t)/a  (tempo a ke hisaab se)."""
    if abs(a - 1.0) < 1e-9:
        return sig
    np = _np()
    n = int(len(sig) / a)
    return np.interp(np.arange(n) * a, np.arange(len(sig)), sig).astype(np.float32)


def _search(o_sigs: list, f_sigs: list, rate: float, a: float, f_start: float, o_start: float, dur: float):
    """NCC search. Return (lag_at_window_center, score, margin) ya None."""
    acc = None
    for ot, ft in zip(o_sigs, f_sigs):
        ft = _resample(ft, a)
        if len(ft) < len(ot) or ot.std() < 1e-6:
            if abs(a - 1.0) < 1e-9:
                log(f"_search skip: len(orig)={len(ot)} len(fan)={len(ft)} orig_std={float(ot.std()):.5f}")
            continue
        v = _ncc(ot, ft)
        acc = v if acc is None else (acc[: len(v)] + v[: len(acc)]) / 2.0
    if acc is None:
        return None
    idx, p1, p2 = _best_peak(acc, rate)
    if idx < 0.5 * rate or idx > (len(acc) - 1) - 0.5 * rate:
        log(f"_search a={a:.4f}: peak search-range ke kinare pe (idx={idx:.0f}/{len(acc)}) — reject")
        return None
    fan_center = f_start + a * (idx / rate + dur / 2.0)
    return fan_center - (o_start + dur / 2.0), p1, p1 - p2


def _fan_range(o_start, dur, lag_max, f_dur, a_lo=0.95, a_hi=1.05):
    f0 = max(0.0, a_lo * o_start - lag_max)
    f1 = min(f_dur, a_hi * (o_start + dur) + lag_max)
    return f0, f1 - f0


def _win(orig, fan, o_aidx, f_aidx, o_start, dur, lag_max, f_dur, a_list, use_video, use_audio):
    """Ek window ke liye video + audio dono se (a, lag, score, margin, method) ki best list."""
    f0, fl = _fan_range(o_start, dur, lag_max, f_dur)
    if fl < dur * 0.6:
        return []
    out = []
    if use_video:
        om, ob = video_signal(orig, o_start, dur)
        fm, fb = video_signal(fan, f0, fl)
        if om is None or fm is None:
            log(f"VIDEO signal missing: orig={'ok' if om is not None else 'NONE'} fan={'ok' if fm is not None else 'NONE'}")
        if om is not None and fm is not None:
            for a in a_list:
                r = _search([om, ob], [fm, fb], FPS, a, f0, o_start, dur)
                if r:
                    out.append((a, r[0], r[1], r[2], "video"))
    if use_audio:
        oa = audio_signal(orig, o_aidx, o_start, dur)
        fa = audio_signal(fan, f_aidx, f0, fl)
        if oa is None or fa is None:
            log(f"AUDIO signal missing: orig={'ok' if oa is not None else 'NONE'} fan={'ok' if fa is not None else 'NONE'}")
        if oa is not None and fa is not None:
            for a in a_list:
                r = _search([oa], [fa], ENV_RATE, a, f0, o_start, dur)
                if r:
                    out.append((a, r[0], r[1], r[2], "audio"))
    return out


def analyze(orig: str, fan: str, orig_audio_idx: int = 0, fan_audio_idx: int = 0,
            lag_max: float = DEFAULT_LAG_MAX, progress=None) -> SyncResult:
    """Offset + drift nikalo. progress(text) optional (thread se bulaya jaata hai)."""
    try:
        res = _analyze(orig, fan, orig_audio_idx, fan_audio_idx, lag_max, progress)
        if not res.timeline:
            res.warnings.append("Timeline engine nahi chal paya — purana tareeka laga, gayab scene mein original audio "
                                "NAHI bhara gaya (wajah log mein)")
        return res
    finally:
        cleanup_temp()                    # auto-repair ki temp files hatao


def _analyze(orig: str, fan: str, orig_audio_idx: int = 0, fan_audio_idx: int = 0,
             lag_max: float = DEFAULT_LAG_MAX, progress=None) -> SyncResult:
    err, res = None, None
    try:
        res = _analyze_core(orig, fan, orig_audio_idx, fan_audio_idx, lag_max, progress)
    except SyncError as e:
        m = str(e)
        if m == "Cancelled" or not any(k in m for k in ("Alag-alag", "Dono file", "Sirf kamzor")):
            raise
        err = e

    # ── r34: frame-by-frame timeline (cut / promo / aage-peeche scene sab; gayab hissa = original audio) ──
    try:
        from . import timeline_sync as TS
        first = res.a if (res is not None and res.drift) else 1.0
        speeds = list(dict.fromkeys((first,) + A_CANDIDATES))   # sabse fit speed sasta test karke chunti hai
        tl = TS.analyze_isolated(__import__(__name__, fromlist=["x"]), orig, fan, speeds, progress)
    except SyncError as e:
        if str(e) == "Cancelled":
            raise
        log(f"timeline: SyncError {e}")
        tl = None
    except Exception as e:  # noqa: BLE001
        log(f"timeline: exception {e!r}")
        tl = None
    if tl is not None:
        segments, a, conf = tl
        lags = [x[2] for x in segments if x[2] is not None]
        out = SyncResult(ok=True, a=a, c=lags[0], method="video-timeline", confidence=conf,
                         segments=segments, drift=abs(a - 1.0) > 0.0003, timeline=True)
        gaps = sum(x[1] - x[0] for x in segments if x[2] is None)
        if gaps:
            out.warnings.append(f"{gaps:.1f}s ke scene fan dub mein nahi mile — wahan original (pehla) audio lagaya")
        return out

    if res is not None:
        if res.drift or abs(res.a - 1.0) > 0.0003:
            return res                                   # tempo-farak wali file mein tukdon wala sync nahi
        cons = [w for w in res.windows if w.score >= 0.30 and w.margin >= 0.08]
        if len(cons) >= 3 and all(abs(w.lag - res.c) < 0.25 for w in cons):
            return res                                   # teeno jagah ek hi offset — promo/cut nahi
    try:
        oi, fi = probe(orig), probe(fan)
        seg = _segment_analysis(orig, fan, orig_audio_idx, fan_audio_idx, oi["duration"], fi["duration"], lag_max, progress)
    except SyncError as e:
        if str(e) == "Cancelled":
            raise
        log(f"segments: SyncError {e}")
        seg = None
    except Exception as e:  # noqa: BLE001
        log(f"segments: exception {e!r}")
        seg = None
    if seg is None:
        if err is not None:
            raise err
        return res
    segments, info, warns = seg
    if res is None:
        res = SyncResult(ok=True, a=1.0, c=segments[0][2], method="video-segments",
                         confidence=sum(i[2] for i in info) / len(info))
    if len(segments) > 1:
        res.segments = [tuple(x) for x in segments]
        res.a, res.c, res.drift = 1.0, segments[0][2], False
        res.windows = [WinResult(i[0], i[1], i[2], i[3], "video") for i in info]
        res.confidence = sum(i[2] for i in info) / len(info)
        res.method = res.method or "video-segments"
        res.warnings = [w for w in res.warnings if not w.startswith(("Sirf 1 jagah", "Alag jagah alag offset"))] + warns
    elif res is not None and err is not None:
        res.c = segments[0][2]
    return res


def _analyze_core(orig: str, fan: str, orig_audio_idx: int = 0, fan_audio_idx: int = 0,
                  lag_max: float = DEFAULT_LAG_MAX, progress=None) -> SyncResult:
    res = SyncResult()
    oi, fi = probe(orig), probe(fan)
    od, fd = oi["duration"], fi["duration"]
    if od < 30 or fd < 30:
        raise SyncError("File bahut chhoti / duration nahi mili")
    base = min(od, fd)
    win = max(40.0, min(120.0, base * 0.25))
    starts = []
    for f in WIN_FRACS:
        s = min(max(5.0, base * f - win / 2), max(5.0, od - win - 2))
        if all(abs(s - x) > win * 0.8 for x in starts):
            starts.append(s)
    if not starts:
        starts = [5.0]
    has_ov = bool(oi["video"]) and bool(fi["video"])
    has_oa = bool(oi["audio"]) and bool(fi["audio"])
    if not (has_ov or has_oa):
        raise SyncError("Video/audio stream nahi mila")

    # ── Step 1: beech ke window pe saare tempo candidates aazmao ──
    mid = starts[len(starts) // 2]
    if progress:
        progress("🔎 Step 1/3 — offset + speed farak dhundh raha hoon (video/audio match)...")
    log(f"analyze: orig_dur={od:.1f}s fan_dur={fd:.1f}s win={win:.0f}s starts={[round(x) for x in starts]} "
        f"has_video={has_ov} has_audio={has_oa} lag_max={lag_max}")
    cands = []
    _order = [mid] + [x for x in starts if x != mid]      # beech wala fail ho to doosri jagah (fan file adhoori ho sakti hai)
    for _n, _s in enumerate(_order):
        _check_cancel()
        cands = _win(orig, fan, orig_audio_idx, fan_audio_idx, _s, win, lag_max, fd, A_CANDIDATES, has_ov, has_oa)
        if cands:
            if _n:
                log(f"step1: beech ka window fail tha, window @{_s:.0f}s se signal mila")
            break
    if not cands:
        _diagnose(fan)
        raise SyncError("Signal nahi bana — fan-dub file ka video/audio decode nahi ho raha (file adhoori / kharab download "
                        "lag rahi hai). Fan file dobara bhejo (ya kisi aur player se chala ke check karo). Detail log file mein hai.")
    log("step1 top candidates: " + "; ".join(
        f"a={c[0]:.4f} lag={c[1]:+.2f}s score={c[2]:.2f} margin={c[3]:.2f} {c[4]}"
        for c in sorted(cands, key=lambda c: -(c[2] + c[3]))[:4]))

    def _rank(c):                      # score + margin dono
        return c[2] + c[3]

    base1 = [c for c in cands if c[0] == 1.0]
    best_all = max(cands, key=_rank)
    best1 = max(base1, key=_rank) if base1 else None
    # tempo tabhi maano jab 1.0 se saaf behtar ho
    a_sel = best_all[0] if (best1 is None or _rank(best_all) > _rank(best1) + 0.25) else 1.0
    a_list = (a_sel,)

    # ── Step 2: teeno windows is tempo ke saath ──
    results: list[WinResult] = []
    for n, s0 in enumerate(starts, 1):
        _check_cancel()
        if progress:
            progress(f"🔎 Step 2/3 — jagah {n}/{len(starts)} check ({s0 / 60:.1f} min ke aas-paas)...")
        cand = _win(orig, fan, orig_audio_idx, fan_audio_idx, s0, win, lag_max, fd, a_list, has_ov, has_oa)
        if not cand:
            continue
        ws = [WinResult(s0 + win / 2, c[1], c[2], c[3], c[4]) for c in cand]
        v = [w for w in ws if w.method == "video"]
        au = [w for w in ws if w.method == "audio"]
        if v and au and abs(v[0].lag - au[0].lag) < 0.15:
            v[0].margin += au[0].margin
            v[0].method = "video+audio"
            results.append(v[0])
        else:
            results.append(max(ws, key=lambda w: w.margin))
    res.windows = results
    for w in results:
        log(f"window @{w.center:.0f}s: lag={w.lag:+.3f}s score={w.score:.2f} margin={w.margin:.2f} {w.method}")
    good = [w for w in results if w.score >= 0.30 and w.margin >= 0.08]
    if not good:
        raise SyncError("Dono file ka video/audio match nahi ho paya (alag footage ya bahut alag cut). "
                        "Manual offset ke saath try karo: /sync +2.5 ya /sync -1.2")

    # FIX: alag-alag jagah ke offsets aapas mein MATCH karne chahiye (tempo ke hisaab se), warna galat sync upload hota tha
    pts = [(w.center, w.center + w.lag, w) for w in good]
    cs = [(ft - a_sel * T, w) for T, ft, w in pts]
    best = []
    for c0, _w0 in cs:
        cl = [(c, w) for c, w in cs if abs(c - c0) < 0.5]
        if len(cl) > len(best) or (len(cl) == len(best) and sum(w.score for _c, w in cl) > sum(w.score for _c, w in best)):
            best = cl
    need = 2 if len(results) >= 2 else 1
    strong = any(w.score >= 0.55 and w.margin >= 0.20 for _c, w in best)
    log(f"consensus: offsets={[round(c, 2) for c, _w in cs]} cluster={len(best)} need={need} strong={strong}")
    if len(best) < need and not strong:
        raise SyncError("Alag-alag jagah ka offset aapas mein match nahi hua ("
                        + ", ".join(f"{c:+.2f}s" for c, _w in cs)
                        + ") — fan-dub ka footage alag ho sakta hai / bahut cut hai. Manual: /sync +2.5 ya /sync -1.2")
    if res.windows and all(w.method == "audio" for _c, w in best) and not strong and max(w.score for _c, w in best) < 0.40:
        raise SyncError("Sirf kamzor audio-match mila (video match nahi hua) — bharosemand nahi. Manual offset try karo.")
    inl = [w for _c, w in best]
    res.method = "+".join(sorted({w.method for w in inl}))
    res.confidence = float(sum(w.score for w in inl) / len(inl))

    xs = [w.center for w in inl]
    ys = [w.center + w.lag for w in inl]                  # fan_t
    if len(inl) >= 2 and (max(xs) - min(xs)) > base * 0.3:
        xm, ym = sum(xs) / len(xs), sum(ys) / len(ys)
        den = sum((x - xm) ** 2 for x in xs)
        a_fit = sum((x - xm) * (y - ym) for x, y in zip(xs, ys)) / den if den > 0 else 1.0
        c_fit = ym - a_fit * xm
        resid = max(abs((a_fit * x + c_fit) - y) for x, y in zip(xs, ys))
        # a_fit ko "gol" tempo candidate se jodo (fit noise 10-30ms se ~0.01% galat ho sakta hai)
        snap = min(A_CANDIDATES, key=lambda k: abs(k - a_fit))
        if abs(snap - a_fit) < 0.0008:
            a_fit = snap
            c_fit = sum(y - a_fit * x for x, y in zip(xs, ys)) / len(xs)
            resid = max(abs((a_fit * x + c_fit) - y) for x, y in zip(xs, ys))
        if abs(a_fit - 1.0) > 0.0003 and resid < 0.25 and abs(a_fit - 1.0) < 0.10:
            res.a, res.c, res.drift = a_fit, c_fit, True
            res.warnings.append(f"Speed farak mila: fan audio ko {a_fit:.5f}x tempo se match kiya "
                                f"({'25fps PAL speedup jaisa' if abs(a_fit - 23.976 / 25) < 0.002 else 'frame-rate farak'})")
        else:
            res.a, res.c = 1.0, sum(y - x for x, y in zip(xs, ys)) / len(xs)
            if resid > 0.25 and not (abs(a_fit - 1.0) > 0.0003):
                res.warnings.append(f"Alag jagah alag offset mila (farak {resid:.2f}s) — beech mein cut/ad ho sakta hai; "
                                    "sync approximate hai")
    else:
        res.a, res.c = (a_sel if a_sel != 1.0 else 1.0), (ys[0] - (a_sel if a_sel != 1.0 else 1.0) * xs[0])
        res.warnings.append("Sirf 1 jagah se offset mila — drift check poora nahi ho paya")
        res.drift = a_sel != 1.0
    res.ok = True
    return res



# ───────────────────────── promo / extra part / cut (piecewise sync) ─────────────────────────
# Fan dub mein beech mein channel ka promo (ya extra scene) judaa ho to ek constant offset kaam nahi karta: promo ke baad
# lip-sync khisak jaata hai aur promo ki awaaz bachi rehti hai. Yahan poori timeline scan karke offset ke "jumps" dhundhte
# hain aur fan audio ko tukdon mein kaat ke (promo hata ke) original timeline pe jodte hain.
SEG_W = 12.0          # scan window (sec)
SEG_HOP = 4.0         # scan step (sec)
SEG_TOL = 0.30        # itne se zyada lag badle to naya tukda
SEG_TOPK = 8          # har window ke kitne match yaad rakhne
SEG_MIN_SCORE = 0.35
SEG_UP = 1.0          # offset badhne (promo juda) ki penalty
SEG_DOWN = 3.0        # offset ghatne (cut) ki penalty


def _med(xs):
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else 0.5 * (xs[n // 2 - 1] + xs[n // 2])


def _zs(x):
    np = _np()
    x = x.astype(np.float32)
    return (x - float(x.mean())) / (float(x.std()) + 1e-6)


def _seg_features(orig, fan, oai, fai, od, fd):
    """[(orig_sig, fan_sig)], rate  — video (motion + brightness change) ya na ho to audio envelope."""
    om, ob = video_signal(orig, 0.0, od)
    fm, fb = video_signal(fan, 0.0, fd)
    if om is not None and fm is not None:
        return [(om, fm), (ob, fb)], FPS, "video"
    oa = audio_signal(orig, oai, 0.0, od)
    fa = audio_signal(fan, fai, 0.0, fd)
    if oa is not None and fa is not None:
        return [(oa, fa)], ENV_RATE, "audio"
    return None, 0, ""


def _scan_windows(feats, rate):
    """Original ke har chhote window ko POORI fan file mein dhundho (koi ±lag limit nahi — 3-4 min ke kai promo jud kar
    offset bahut bada ho jaata hai). Har window ke top matches lautao: [(T0, [(lag, score), ...])]."""
    np = _np()
    W, hop = int(SEG_W * rate), int(SEG_HOP * rate)
    nO = min(len(f[0]) for f in feats)
    nF = min(len(f[1]) for f in feats)
    if nO < W or nF < W:
        return []
    size = 1 << int(math.ceil(math.log2(nF + W)))
    fans = []                                       # fan ka FFT + window-variance ek hi baar
    for _o, f in feats:
        f = f[:nF].astype(np.float64)
        cs = np.concatenate(([0.0], np.cumsum(f)))
        cs2 = np.concatenate(([0.0], np.cumsum(f ** 2)))
        su = cs[W:] - cs[:-W]
        var = cs2[W:] - cs2[:-W] - su ** 2 / W
        flat = var < 1e-3 * max(float(np.median(var)), 1e-9)      # bilkul static hissa — match mat maano
        fans.append((np.fft.rfft(f, size), np.sqrt(np.maximum(var, 1e-9)), flat))
    out = []
    for s0 in range(0, nO - W + 1, hop):
        _check_cancel()
        acc, used = np.zeros(nF - W + 1), 0
        for (o, _f), (F_, sd, flat) in zip(feats, fans):
            t = o[s0:s0 + W].astype(np.float64)
            if t.std() < 1e-3:
                continue
            t = t - t.mean()
            corr = np.fft.irfft(F_ * np.fft.rfft(t[::-1], size), size)[W - 1:nF]
            v = corr / (sd * math.sqrt(float((t * t).sum())) + 1e-9)
            v[flat] = 0.0
            acc += v
            used += 1
        if not used:
            continue
        acc /= used
        T0, peaks = s0 / rate, []
        for _ in range(SEG_TOPK):
            k = int(np.argmax(acc))
            p = float(acc[k])
            if p < SEG_MIN_SCORE:
                break
            x = float(k)
            if 0 < k < len(acc) - 1:
                l, m, r = float(acc[k - 1]), p, float(acc[k + 1])
                den = l - 2 * m + r
                if abs(den) > 1e-12:
                    x += max(-0.5, min(0.5, 0.5 * (l - r) / den))
            peaks.append((x / rate - T0, p))
            acc[max(0, k - int(rate)):k + int(rate) + 1] = -1.0
        out.append((T0, peaks))
    return out


def _make_runs(wins):
    """Poori timeline ke liye sabse achha offset-raasta (dynamic programming). Fan dub mein promo JUDTE hain, isliye
    offset ka badhna sasta aur ghatna mehnga — dohraye gaye scenes (OP / flashback) ke jhoothe match kat jaate hain.
    Return runs = [[(T0, lag, score), ...], ...]."""
    np = _np()
    cands = sorted((lag, i) for i, (_t, pk) in enumerate(wins) for lag, _p in pk)
    if not cands:
        return []
    groups = [[cands[0]]]
    for c in cands[1:]:
        if c[0] - groups[-1][-1][0] < 0.1 and c[0] - groups[-1][0][0] < SEG_TOL:
            groups[-1].append(c)
        else:
            groups.append([c])
    lags = np.array([_med([x[0] for x in g]) for g in groups if len({x[1] for x in g}) >= 3])
    if not len(lags):
        return []
    n, K = len(wins), len(lags)
    em = np.full((n, K), -0.02)
    hit = [[None] * K for _ in range(n)]
    for i, (_t, pk) in enumerate(wins):
        for lag, p in pk:
            for j in np.where(np.abs(lags - lag) < SEG_TOL)[0]:
                if hit[i][j] is None or p > hit[i][j][1]:
                    hit[i][j] = (lag, p)
                    em[i, j] = p - SEG_MIN_SCORE
    d = lags[None, :] - lags[:, None]                  # [pichla, naya]
    trans = np.where(d > 0, -SEG_UP, -SEG_DOWN)
    trans[np.abs(d) < SEG_TOL] = -0.3                  # lagbhag same lag ke do groups ke beech phudakna bekaar
    np.fill_diagonal(trans, 0.0)
    score = em[0].copy()
    back = np.zeros((n, K), dtype=np.int32)
    for i in range(1, n):
        _check_cancel()
        tot = score[:, None] + trans
        back[i] = np.argmax(tot, axis=0)
        score = tot[back[i], np.arange(K)] + em[i]
    path = [int(np.argmax(score))]
    for i in range(n - 1, 0, -1):
        path.append(int(back[i][path[-1]]))
    path.reverse()
    runs, last = [], None
    for i, j in enumerate(path):
        if hit[i][j] is None:
            continue
        item = (wins[i][0], hit[i][j][0], hit[i][j][1])
        if runs and (j == last or abs(lags[j] - lags[last]) < SEG_TOL):
            runs[-1].append(item)
        else:
            runs.append([item])
        last = j
    return [r for r in runs if len(r) >= 2]


def _boundary(zfeats, rate, lo_t, hi_t, L1, L2):
    """Jump orig ke kis time pe hua — [lo_t, hi_t] mein wo point jahan L1 se L2 pe badalna sabse achha match de."""
    np = _np()
    i0, i1 = int(lo_t * rate), int(hi_t * rate)
    if i1 <= i0 + 1:
        return 0.5 * (lo_t + hi_t)
    idx = np.arange(i0, i1)
    d1 = np.zeros(len(idx), np.float64)
    d2 = np.zeros(len(idx), np.float64)
    for zo, zf in zfeats:
        for L, d in ((L1, d1), (L2, d2)):
            j = idx + int(round(L * rate))
            valid = (j >= 0) & (j < len(zf)) & (idx < len(zo))
            diff = np.full(len(idx), 1.0)
            diff[valid] = np.abs(zo[idx[valid]] - zf[j[valid]])
            d += diff
    c1 = np.concatenate(([0.0], np.cumsum(d1)))
    c2 = np.concatenate(([0.0], np.cumsum(d2)))
    cost = c1 + (c2[-1] - c2)
    ks = np.where(cost <= float(cost.min()) + 1e-3)[0]
    k = int(ks[len(ks) // 2])
    return (i0 + k) / rate


def _refine_lag(feats, rate, t0, t1, lag0):
    """Ek tukde ke andar lag ko sub-frame tak sahi karo (lag0 ± 1s)."""
    np = _np()
    if t1 - t0 > 120:
        mid = 0.5 * (t0 + t1)
        t0, t1 = mid - 60, mid + 60
    i0, i1 = int(t0 * rate), int(t1 * rate)
    n = i1 - i0
    if n < rate * 8:
        return lag0
    lo = int((t0 + lag0 - 1.0) * rate)
    hi = int((t1 + lag0 + 1.0) * rate)
    if lo < 0 or hi > min(len(f[1]) for f in feats):
        return lag0
    curves = []
    for o, f in feats:
        if i1 > len(o) or float(o[i0:i1].std()) < 1e-3:
            return lag0
        curves.append(_ncc(o[i0:i1], f[lo:hi]))
    ncc = np.mean(curves, axis=0)
    idx, p1, _p2 = _best_peak(ncc, rate)
    lag = (lo + idx) / rate - t0
    return lag if (p1 >= 0.3 and abs(lag - lag0) < 1.0) else lag0


def _segment_analysis(orig, fan, oai, fai, od, fd, lag_max, progress=None):
    """Return (segments, runs_info, warnings) ya None. segments = [(orig_start, orig_end, lag)]."""
    np = _np()
    if progress:
        progress("🔎 Step 2/3 — poori timeline check (promo / extra part / cut dhundh raha hoon)...")
    feats, rate, kind = _seg_features(orig, fan, oai, fai, od, fd)
    if not feats:
        log("segments: signal nahi bana")
        return None
    wins = _scan_windows(feats, rate)
    runs = _make_runs(wins)
    log(f"segments[{kind}]: windows={len(wins)} valid_runs={len(runs)} :: "
        + "; ".join(f"[{r[0][0]:.0f}-{r[-1][0] + SEG_W:.0f}s lag={_med([x[1] for x in r]):+.2f} n={len(r)}]" for r in runs))
    if not runs:
        return None
    zf = [(_zs(o), _zs(f)) for o, f in feats]
    lags = [_med([x[1] for x in r]) for r in runs]
    cuts = [0.0]
    for k in range(len(runs) - 1):
        lo_t = max(cuts[-1], runs[k][-1][0])
        hi_t = max(lo_t, min(od, runs[k + 1][0][0] + SEG_W))
        cuts.append(_boundary(zf, rate, lo_t, hi_t, lags[k], lags[k + 1]))
    cuts.append(od)
    segs, info = [], []
    for k in range(len(runs)):
        t0, t1 = cuts[k], cuts[k + 1]
        c = _refine_lag(feats, rate, t0 + 1.0, t1 - 1.0, lags[k]) if t1 - t0 > 10 else lags[k]
        segs.append([t0, t1, c])
        info.append((0.5 * (t0 + t1), c, float(np.mean([x[2] for x in runs[k]])), 0.1))
    # bahut chhote ya same-lag tukde jodo
    out = []
    for sg in segs:
        if out and abs(out[-1][2] - sg[2]) < SEG_TOL:
            out[-1][1] = sg[1]
        else:
            out.append(sg)
    warns = []
    for a, b in zip(out, out[1:]):
        d = b[2] - a[2]
        mm, ss = int(a[1] // 60), a[1] % 60
        if d > 0:
            warns.append(f"{mm}:{ss:04.1f} pe fan dub mein {d:.1f}s EXTRA hissa (promo/extra scene) mila — hata diya")
        else:
            warns.append(f"{mm}:{ss:04.1f} pe fan dub mein {-d:.1f}s ka hissa KAM hai (cut) — wahan khaali awaaz rahegi")
    for w in warns:
        log("segments: " + w)
    return [tuple(x) for x in out], info, warns



ENGINE = "r35"           # report mein dikhta hai — pata chale bot par kaunsa code chal raha hai


def parse_cut(tok: str):
    """'cut=10:05-12:20' -> (605.0, 740.0) fan file ke time (sec); galat ho to None."""
    m = re.fullmatch(r"cut=((?:\d+:){0,2}\d+(?:\.\d+)?)-((?:\d+:){0,2}\d+(?:\.\d+)?)", tok)
    if not m:
        return None

    def _sec(x):
        t = 0.0
        for p in x.split(":"):
            t = t * 60 + float(p)
        return t

    a, b = _sec(m.group(1)), _sec(m.group(2))
    return (a, b) if b > a else None


def apply_cuts(res, cuts, od: float):
    """User ke bataye fan-dub hisse (fan file ke time) hatao. Shuru ka offset auto wala, baaki sab cuts se banta hai."""
    lag = next((x[2] for x in res.segments if x[2] is not None), res.c) if res.segments else res.c
    first, prev, segs, used = lag, 0.0, [], []
    for fs, fe in sorted(cuts):
        T = fs - lag                      # original ka wo time jahan ye hissa fan mein shuru hota hai
        if T <= prev or T >= od:
            continue
        segs.append((prev, T, lag))
        lag += fe - fs
        prev = T
        used.append((fs, fe))
    segs.append((prev, od, lag))
    res.a, res.c, res.drift, res.timeline = 1.0, first, False, False
    res.segments = segs if len(segs) > 1 else []
    res.windows = []
    res.warnings = [f"Manual cut: fan {int(a // 60)}:{a % 60:04.1f} – {int(b // 60)}:{b % 60:04.1f} hataya" for a, b in used]
    if len(used) < len(cuts):
        res.warnings.append("Kuch cut= range episode ke bahar / overlap thi — ignore ki")
    return res


def lag_for(res, T: float) -> float:
    """Original ke time T pe fan_t - T (segments / tempo dono ka hisaab)."""
    segs = getattr(res, "segments", None) or []
    if segs:
        known = [x for x in segs if x[2] is not None]
        for s0, s1, c in known:
            if s0 <= T < s1:
                return c
        return min(known, key=lambda x: min(abs(T - x[0]), abs(T - x[1])))[2]
    return res.lag_at(T)


def verify_reuse(orig: str, fan: str, res: SyncResult, orig_audio_idx: int, fan_audio_idx: int,
                 ref_dur: float, lag_max: float = DEFAULT_LAG_MAX, progress=None):
    """Doosri quality ki original file pe PEHLE nikala hua sync result dobara kaam karega ya nahi — 2 jagah chhota check.
    Return (ok, detail). ok=False ho to poora analyze() chalana chahiye."""
    oi, fi = probe(orig), probe(fan)
    od, fd = oi["duration"], fi["duration"]
    if od < 30 or fd < 30:
        return False, "duration nahi mili"
    if ref_dur and abs(od - ref_dur) > 1.0:
        return False, f"lambai alag ({od:.1f}s vs {ref_dur:.1f}s)"
    has_ov = bool(oi["video"]) and bool(fi["video"])
    has_oa = bool(oi["audio"]) and bool(fi["audio"])
    if not (has_ov or has_oa):
        return False, "video/audio nahi mila"
    win = 40.0
    pts = []
    segs = getattr(res, "segments", None) or []
    if segs:
        longest = sorted(segs, key=lambda x: x[1] - x[0], reverse=True)[:2]
        pts = [0.5 * (a + b) for a, b, _c in sorted(longest)]
    if len(pts) < 2:
        pts = [od * 0.3, od * 0.75]
    if ref_dur and abs(od - ref_dur) < 0.25:
        pts = pts[-1:]                 # lambai bilkul same (same release ki doosri quality) — 1 jagah check kaafi, fast
    for n, T in enumerate(pts, 1):
        _check_cancel()
        if progress:
            progress(f"♻️ Pehle wale sync ka result check ho raha hai ({n}/{len(pts)})...")
        st = min(max(5.0, T - win / 2), max(5.0, od - win - 2))
        cands = _win(orig, fan, orig_audio_idx, fan_audio_idx, st, win, lag_max, fd, (res.a,), has_ov, has_oa)
        if not cands:
            return False, f"{st / 60:.1f} min pe signal nahi bana"
        best = max(cands, key=lambda c: c[2] + c[3])
        center = st + win / 2
        exp = lag_for(res, center)
        log(f"verify_reuse @{center:.0f}s: found lag={best[1]:+.3f}s expected={exp:+.3f}s score={best[2]:.2f} margin={best[3]:.2f} {best[4]}")
        if best[2] < 0.30 or abs(best[1] - exp) > 0.15:
            return False, f"{center / 60:.1f} min pe offset match nahi ({best[1]:+.2f}s vs {exp:+.2f}s)"
    return True, "ok"


# ───────────────────────── mux ─────────────────────────
_ATEMPO_CACHE: dict = {}


def atempo_delay(a: float, sr: int = 48000) -> float:
    """ffmpeg ka atempo filter awaaz ko ~20-30 ms JALDI (early) kar deta hai. Ek chhote impulse se naap ke
    wapas dete hain (seconds, aam taur pe negative). Naap fail ho to 0."""
    key = (round(a, 5), int(sr))
    if key in _ATEMPO_CACHE:
        return _ATEMPO_CACHE[key]
    d = 0.0
    try:
        np = _np()
        n = int(8 * sr)
        x = np.zeros(n, np.float32)
        t_imp = 4.0
        x[int(t_imp * sr): int(t_imp * sr) + 48] = 0.9
        out = subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(sr),
                              "-ac", "1", "-i", "-", "-af", f"atempo={a:.6f}", "-f", "s16le", "-ar", str(sr), "-"],
                             input=(x * 32767).astype(np.int16).tobytes(), stdout=subprocess.PIPE, timeout=60).stdout
        y = np.abs(np.frombuffer(out, dtype=np.int16).astype(np.float32))
        if len(y):
            d = float(np.argmax(y)) / sr - t_imp / a
            if abs(d) > 0.2:
                d = 0.0
    except Exception:
        d = 0.0
    _ATEMPO_CACHE[key] = d
    return d


# Dub ki awaaz ke liye 96k stereo AAC kaafi hai (pehle 192k tha — audio hi video jitni badi ho jaati thi).
DEFAULT_ABR = "96k"
# mkv ko streaming-friendly banao: seek index (Cues) file ke START mein — warna bade (720p/1080p) mkv Telegram/players
# mein ruk-ruk ke chalte hain, aur seek nahi hota.
_MKV_FLAGS = ["-cues_to_front", "1"]


def _build_segment_filter(segments, manual_shift: float, orig_dur: float, fan_audio_idx: int) -> tuple[str, float]:
    """Har tukde ke liye fan audio ka sahi hissa kaato (promo wala hissa skip), original timeline pe jodo."""
    K = len(segments)
    fade = 0.012
    labels = "".join(f"[x{k}]" for k in range(K))
    chains = [f"[1:a:{fan_audio_idx}]asplit={K}{labels}"]
    outs = []
    for k, (t0, t1, c) in enumerate(segments):
        L = max(0.01, t1 - t0)
        src = t0 + c - manual_shift                       # fan audio mein is tukde ka shuru
        parts = []
        if src >= 0:
            parts.append(f"atrim=start={src:.4f}:end={src + L:.4f}")
            parts.append("asetpts=PTS-STARTPTS")
        else:
            keep = L + src
            parts.append(f"atrim=start=0:end={max(0.01, keep):.4f}")
            parts.append("asetpts=PTS-STARTPTS")
            parts.append(f"adelay={int(round(-src * 1000))}:all=1")
        parts.append("apad")
        parts.append(f"atrim=duration={L:.4f}")
        parts.append("asetpts=PTS-STARTPTS")
        if k > 0:
            parts.append(f"afade=t=in:st=0:d={fade}")
        if k < K - 1:
            parts.append(f"afade=t=out:st={max(0.0, L - fade):.4f}:d={fade}")
        chains.append(f"[x{k}]" + ",".join(parts) + f"[s{k}]")
        outs.append(f"[s{k}]")
    chains.append("".join(outs) + f"concat=n={K}:v=0:a=1[cc]")
    chains.append(f"[cc]apad,atrim=duration={orig_dur:.3f},asetpts=PTS-STARTPTS[fa]")
    return ";".join(chains), segments[0][2] - manual_shift


def build_filter(res: SyncResult, manual_shift: float, orig_dur: float, fan_audio_idx: int,
                 fan_sr: int = 48000) -> tuple[str, float]:
    """Fan audio ka filter chain. manual_shift: + = audio der se (late), − = pehle.
    Return (filter_complex string, final_shift_seconds)."""
    if getattr(res, "segments", None) and len(res.segments) > 1:
        return _build_segment_filter(res.segments, manual_shift, orig_dur, fan_audio_idx)
    a, c = res.a, res.c - res.a * manual_shift          # output T pe fan_t = a*(T-m) + c
    parts = []
    if abs(a - 1.0) > 0.0003:
        parts.append(f"atempo={a:.6f}")
    shift = c / a                                        # tempo ke baad ke time-line pe shift
    if abs(a - 1.0) > 0.0003:
        shift += atempo_delay(a, fan_sr)                 # atempo ki ~20ms jaldi wali galti theek
    if shift > 0.0005:
        parts.append(f"atrim=start={shift:.4f}")
        parts.append("asetpts=PTS-STARTPTS")
    elif shift < -0.0005:
        ms = int(round(-shift * 1000))
        parts.append(f"adelay={ms}:all=1")
    parts.append("apad")
    parts.append(f"atrim=duration={orig_dur:.3f}")
    parts.append("asetpts=PTS-STARTPTS")
    chain = ",".join(parts)
    return f"[1:a:{fan_audio_idx}]{chain}[fa]", shift


def sub_codecs(path: str) -> list:
    """Subtitle streams ke codec naam (order: file mein jaise hain)."""
    ffp = shutil.which("ffprobe") or "ffprobe"
    rc, out, _e = _popen_wait([ffp, "-v", "error", "-select_streams", "s", "-show_entries", "stream=codec_name",
                               "-of", "csv=p=0", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
    return [ln.strip().split(",")[0] for ln in (out or b"").decode("utf-8", "ignore").splitlines() if ln.strip()]


def _sub_args(orig: str) -> list:
    """mp4 ke mov_text subtitles mkv mein copy nahi hote — srt mein badlo (baaki codec copy)."""
    args = []
    try:
        for i, c in enumerate(sub_codecs(orig)):
            if c in ("mov_text", "tx3g"):
                args += [f"-c:s:{i}", "srt"]
    except Exception:
        pass
    return args


def mux_cmd(orig: str, fan: str, out: str, res: SyncResult, mode: str, manual_shift: float,
            orig_info: dict, fan_audio_idx: int = 0, lang: str = "und", title: str = "Fan Dub",
            bitrate: str = DEFAULT_ABR, channels: int = 2, fan_sr: int = 48000) -> tuple[list, float]:
    """mode: 'only' (sirf fan dub) | 'both' (original audio + fan dub, fan default)."""
    ff = shutil.which("ffmpeg") or "ffmpeg"
    if res.timeline:
        from . import timeline_sync as TS
        pcm = str(out) + ".pcm"
        ch = 6 if channels >= 6 else 2
        delay = atempo_delay(res.a, TS.ASR) if res.drift else 0.0
        TS.build_audio(__import__(__name__, fromlist=["x"]), orig, fan, res.segments, fan_audio_idx, ch,
                       orig_info["duration"], manual_shift, res.a, delay, pcm)
        fan_in = ["-f", "s16le", "-ar", str(TS.ASR), "-ac", str(ch), "-i", pcm]
        flt, shift, channels = "[1:a:0]anull[fa]", res.c - manual_shift, ch
    else:
        fan_in = ["-i", str(fan)]
        flt, shift = build_filter(res, manual_shift, orig_info["duration"], fan_audio_idx, fan_sr)
    n_orig_a = len(orig_info["audio"]) if mode == "both" else 0
    # Subtitle/attachment streams original ko DOOBARA (3rd input) kholke lo — sparse subtitle tracks (kai tracks, kam events)
    # same input se aane par ffmpeg ka interleave bigad jaata tha (audio/video file mein sau-sau MB door).
    cmd = [ff, "-nostdin", "-hide_banner", "-v", "error", "-y", "-i", str(orig), *fan_in, "-i", str(orig),
           "-filter_complex", flt, "-map", "0:v"]
    if mode == "both":
        cmd += ["-map", "0:a?"]
    cmd += ["-map", "[fa]", "-map", "2:s?", "-map", "2:t?", "-map_chapters", "0",
            "-c", "copy"] + _sub_args(orig) + [f"-c:a:{n_orig_a}", "aac", f"-b:a:{n_orig_a}", bitrate, f"-ac:a:{n_orig_a}", str(channels),
            f"-metadata:s:a:{n_orig_a}", f"title={title}", f"-metadata:s:a:{n_orig_a}", f"language={lang}"]
    for i in range(n_orig_a):
        cmd += [f"-disposition:a:{i}", "0"]
    cmd += [f"-disposition:a:{n_orig_a}", "default"] + _MKV_FLAGS + [str(out)]
    return cmd, shift


def mux_fast_cmd(orig: str, synced_audio: str, out: str, mode: str, orig_info: dict,
                 lang: str = "hin", title: str = "Fan Dub") -> list:
    """Doosri quality: pehle quality se nikala hua synced audio (.mka) seedha copy — koi filter / re-encode nahi."""
    ff = shutil.which("ffmpeg") or "ffmpeg"
    n_orig_a = len(orig_info["audio"]) if mode == "both" else 0
    cmd = [ff, "-nostdin", "-hide_banner", "-v", "error", "-y", "-i", str(orig), "-i", str(synced_audio), "-i", str(orig),
           "-map", "0:v"]
    if mode == "both":
        cmd += ["-map", "0:a?"]
    cmd += ["-map", "1:a:0", "-map", "2:s?", "-map", "2:t?", "-map_chapters", "0", "-c", "copy"] + _sub_args(orig) + [
            f"-metadata:s:a:{n_orig_a}", f"title={title}", f"-metadata:s:a:{n_orig_a}", f"language={lang}"]
    for i in range(n_orig_a):
        cmd += [f"-disposition:a:{i}", "0"]
    cmd += [f"-disposition:a:{n_orig_a}", "default"] + _MKV_FLAGS + [str(out)]
    return cmd


def extract_audio(src: str, audio_index: int, dst: str) -> bool:
    """Bane hue output se fan-dub audio track (already synced + encoded) bina re-encode ke alag file mein nikalo."""
    ff = shutil.which("ffmpeg") or "ffmpeg"
    rc, _o, _e = _popen_wait([ff, "-nostdin", "-v", "error", "-y", "-i", str(src), "-map", f"0:a:{audio_index}",
                              "-vn", "-sn", "-dn", "-c", "copy", str(dst)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
    return rc == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 10_000


def run_mux(cmd: list, timeout: int = 3600, duration: float = 0.0, progress=None) -> None:
    """ffmpeg mux. progress(percent_int) optional; ❌ Cancel (set_cancel) pe ffmpeg kill."""
    cmd = list(cmd)
    # ffmpeg ke aakhri arg (output) se pehle -progress daalo
    cmd[1:1] = ["-progress", "pipe:1", "-nostats"]

    last = {"pct": -1}

    def _on(chunks):
        if progress is None or duration <= 0 or not chunks:
            return
        txt = chunks[-1].decode("utf-8", "ignore")
        m = None
        for m in re.finditer(r"out_time_(?:us|ms)=(\d+)", txt):
            pass
        if m:
            sec = int(m.group(1)) / 1_000_000.0
            pct = max(0, min(99, int(sec / duration * 100)))
            if pct != last["pct"]:
                last["pct"] = pct
                try:
                    progress(pct)
                except Exception:
                    pass

    rc, _out, err = _popen_wait(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, on_line=_on)
    if rc != 0:
        raise SyncError("ffmpeg mux fail: " + (err or b"").decode("utf-8", "ignore")[-400:])



# ───────────────────────── file health: download / output check + auto-fix ─────────────────────────
def zero_holes(path: str, block: int = 256 * 1024, min_run: int = 2):
    """Adhoora (sparse / zero-filled) download pakdo: lagatar `block*min_run` (512KB+) saaf zeros ka hissa asli
    video/audio data mein nahi hota. Return (holes, zero_mb, first_offset_mb)."""
    holes = zeros = 0
    first = None
    run = 0
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        off = 0
        while True:
            b = f.read(block)
            if not b:
                break
            if len(b) == block and b.count(0) == len(b):
                run += 1
                zeros += 1
                if run == min_run:
                    holes += 1
                    if first is None:
                        first = (off - (min_run - 1) * block) / 1048576.0
            else:
                run = 0
            off += len(b)
    return holes, zeros * block / 1048576.0, first


def mkv_cues_front(path: str) -> bool:
    """mkv mein asli Cues element file ke shuru (pehle 8MB) mein hai? (SeekHead wali entry ko ignore karta hai)"""
    with open(path, "rb") as f:
        head = f.read(8 * 1024 * 1024)
    cid = bytes.fromhex("1C53BB6B")
    i = head.find(cid)
    while i != -1:
        j = i + 4
        if j < len(head):
            first = head[j]
            ln = 1
            mask = 0x80
            while ln <= 8 and not (first & mask):
                ln += 1
                mask >>= 1
            if j + ln < len(head) and head[j + ln] in (0xBB, 0xBF):      # Cues ke andar CuePoint (ya ffmpeg ka CRC-32 element)
                return True
        i = head.find(cid, i + 1)
    return False


def _packet_pos(path: str, sel: str):
    ffp = shutil.which("ffprobe") or "ffprobe"
    rc, out, _e = _popen_wait([ffp, "-v", "error", "-select_streams", sel, "-show_entries", "packet=pts_time,pos",
                               "-of", "csv=p=0", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=300)
    pts = []
    for ln in (out or b"").decode("utf-8", "ignore").splitlines():
        a = ln.split(",")
        if len(a) >= 2 and a[0] not in ("", "N/A") and a[1] not in ("", "N/A"):
            try:
                pts.append((float(a[0]), int(a[1])))
            except ValueError:
                pass
    pts.sort()
    return pts


def interleave_gap_mb(path: str, audio_sel: str = "a:0") -> float:
    """Video aur audio packets file mein kitni door-door hain (MB). Bahut zyada = stream karte waqt ruk-ruk ke chalega."""
    import bisect
    v = _packet_pos(path, "v:0")
    a = _packet_pos(path, audio_sel)
    if not v or not a:
        return 0.0
    vt = [x[0] for x in v]
    worst = 0
    for t, pos in a[::max(1, len(a) // 400)]:
        i = min(bisect.bisect_left(vt, t), len(v) - 1)
        worst = max(worst, abs(v[i][1] - pos))
    return worst / 1048576.0


def validate_output(path: str, exp_dur: float, audio_idx: int = 0, deep_audio: bool = True, video_probes: int = 6):
    """Bani hui file ki jaanch (2 checks ek saath — RAM bachane ke liye). Return (problems, fixable_by_remux, source_bad).
       deep_audio=False: audio full-decode skip (jab audio pehle se jaanchi hui ho, jaise fast path mein).
       video_probes=0: sirf container/interleave/Cues (auto-fix ke baad quick re-check)."""
    import bisect
    from concurrent.futures import ThreadPoolExecutor
    ff = shutil.which("ffmpeg") or "ffmpeg"
    ffp = shutil.which("ffprobe") or "ffprobe"
    problems: list = []
    fixable = False
    source_bad = False
    info = probe(path)
    dur = info.get("duration") or 0.0
    v_idx = (info.get("video") or [{}])[0].get("index")
    a_list = info.get("audio") or []
    a_idx = a_list[audio_idx]["index"] if audio_idx < len(a_list) else None

    def _container():           # packets padho (decode nahi) — container errors
        rc, _o, e = _popen_wait([ff, "-nostdin", "-v", "error", "-i", str(path), "-c", "copy", "-f", "null", "-"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
        return rc, [ln for ln in (e or b"").decode("utf-8", "ignore").splitlines() if ln.strip()]

    def _packets():             # 1 hi ffprobe pass: sab streams ke packet position (interleave check)
        rc, out, _e = _popen_wait([ffp, "-v", "error", "-show_entries", "packet=stream_index,pts_time,pos",
                                   "-of", "csv=p=0", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=600)
        v, a = [], []
        for ln in (out or b"").decode("utf-8", "ignore").splitlines():
            x = ln.split(",")
            if len(x) < 3 or x[1] in ("", "N/A") or x[2] in ("", "N/A"):
                continue
            try:
                si, pt, pos = int(x[0]), float(x[1]), int(x[2])
            except ValueError:
                continue
            if si == v_idx:
                v.append((pt, pos))
            elif si == a_idx:
                a.append((pt, pos))
        v.sort()
        a.sort()
        if not v or not a:
            return 0.0
        vt = [q[0] for q in v]
        worst = 0
        for t, pos in a[::max(1, len(a) // 400)]:
            i = min(bisect.bisect_left(vt, t), len(v) - 1)
            worst = max(worst, abs(v[i][1] - pos))
        return worst / 1048576.0

    def _audio_decode():
        rc, _o, e = _popen_wait([ff, "-nostdin", "-v", "error", "-i", str(path), "-map", f"0:a:{audio_idx}", "-vn", "-f", "null", "-"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
        return [ln for ln in (e or b"").decode("utf-8", "ignore").splitlines() if ln.strip()]

    def _vprobe(fr):
        t0 = max(0.0, min(dur * fr, dur - 10))
        rc, out, _e = _popen_wait([ff, "-nostdin", "-v", "error", "-ss", f"{t0:.2f}", "-t", "8", "-i", str(path),
                                   "-map", "0:v:0", "-an", "-sn", "-vf", "fps=2,scale=16:16,format=gray",
                                   "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
        return rc != 0 or len(out or b"") < 256 * 8 * 2 * 0.6

    fracs = {0: (), 3: (0.1, 0.5, 0.9), 4: (0.05, 0.35, 0.65, 0.95)}.get(video_probes, (0.04, 0.2, 0.4, 0.6, 0.8, 0.95))
    with ThreadPoolExecutor(max_workers=2) as ex:      # 6 ek saath = OOM (1GB plan)
        f_cont = ex.submit(_container)
        f_pkt = ex.submit(_packets)
        f_aud = ex.submit(_audio_decode) if deep_audio else None
        f_vid = [ex.submit(_vprobe, fr) for fr in fracs] if (dur > 60 and info.get("video")) else []
        rc, errs = f_cont.result()
        gap = f_pkt.result()
        ae = f_aud.result() if f_aud else []
        bad = sum(1 for f in f_vid if f.result())

    if exp_dur and abs(dur - exp_dur) > max(2.0, exp_dur * 0.01):
        problems.append(f"duration galat ({dur:.1f}s, honi chahiye {exp_dur:.1f}s)")
        fixable = True
    if path.lower().endswith(".mkv") and not mkv_cues_front(path):
        problems.append("seek index (Cues) file ke end mein — stream karte waqt ruk-ruk ke chalega")
        fixable = True
    if rc != 0 or errs:
        problems.append(f"container mein {len(errs)} error ({(errs[0] if errs else 'rc=%d' % rc)[:90]})")
        if len(errs) >= 10:
            source_bad = True               # data hi kharab — remux se theek nahi hota
        else:
            fixable = True
    gap_limit = max(8.0, os.path.getsize(path) / max(dur, 1.0) * 15 / 1048576.0)     # ~15 sec ka data (high bitrate 1080p ke liye)
    if gap > gap_limit:
        problems.append(f"audio/video file mein {gap:.0f}MB door-door (kharab interleave)")
        fixable = True
    if ae:
        problems.append(f"fan audio decode mein {len(ae)} error")
        if len(ae) >= 10:
            source_bad = True
    if bad:
        problems.append(f"video {bad}/{len(fracs)} jagah decode nahi ho raha")
        source_bad = True
    return problems, fixable, source_bad


def repair_output(path: str) -> bool:
    """Stream-copy remux: timestamps/interleave/Cues theek. File jagah par hi replace hoti hai."""
    ff = shutil.which("ffmpeg") or "ffmpeg"
    tmp = path + ".fix.mkv"
    rc, _o, _e = _popen_wait([ff, "-nostdin", "-v", "error", "-y", "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
                              "-i", str(path), "-map", "0", "-c", "copy", "-max_interleave_delta", "0",
                              "-avoid_negative_ts", "make_zero"] + _MKV_FLAGS + [tmp],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=1800)
    if os.path.isfile(tmp) and os.path.getsize(tmp) > 0.9 * os.path.getsize(path):
        os.replace(tmp, path)
        return True
    try:
        os.remove(tmp)
    except OSError:
        pass
    return False


def sanitize_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "", name).strip() or "synced"
