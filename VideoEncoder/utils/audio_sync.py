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


def set_cancel(fn):
    """fn() -> True ho to chalta hua kaam ruk jaye (SyncError 'Cancelled')."""
    _TL.cancel = fn


def _check_cancel():
    fn = getattr(_TL, "cancel", None)
    if fn is not None and fn():
        raise SyncError("Cancelled")


def _popen_wait(cmd, stdout=None, stderr=None, stdin_data=None, timeout=3600, on_line=None):
    """Popen + har 0.5s cancel check. Return (returncode, stdout_bytes, stderr_bytes)."""
    p = subprocess.Popen(cmd, stdout=stdout, stderr=stderr, stdin=subprocess.PIPE if stdin_data else subprocess.DEVNULL)
    out_chunks, err_chunks = [], []
    t0 = time.time()

    def _pump(pipe, sink):
        try:
            for chunk in iter(lambda: pipe.read(65536), b""):
                sink.append(chunk)
        except Exception:
            pass

    threads = []
    if p.stdout is not None:
        threads.append(threading.Thread(target=_pump, args=(p.stdout, out_chunks), daemon=True))
    if p.stderr is not None:
        threads.append(threading.Thread(target=_pump, args=(p.stderr, err_chunks), daemon=True))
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
    return p.returncode, b"".join(out_chunks), b"".join(err_chunks)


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
    _rc, out, _err = _popen_wait(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
    return out or b""


def video_signal(path: str, start: float, dur: float):
    """(motion, bright_change) — dono float32 arrays, FPS Hz. Khaali ho to (None, None)."""
    np = _np()
    ff = shutil.which("ffmpeg") or "ffmpeg"
    st = max(0.0, start)
    # -copyts + fps start_time: frame i ka time EXACT container-pts st + i/FPS hota hai (warna ~1-2 frame ka bias aata tha)
    raw = _run_raw([ff, "-nostdin", "-v", "error", "-copyts", "-ss", f"{st:.3f}", "-t", f"{dur:.3f}", "-i", str(path),
                    "-an", "-sn", "-dn", "-map", "0:v:0",
                    "-vf", f"fps=fps={FPS}:start_time={st:.3f}:round=near,scale=32:18:flags=area,format=gray",
                    "-f", "rawvideo", "-pix_fmt", "gray", "-"])
    fsz = 32 * 18
    n = len(raw) // fsz
    if n < FPS * 5:
        return None, None
    fr = np.frombuffer(raw[: n * fsz], dtype=np.uint8).reshape(n, fsz).astype(np.float32)
    motion = np.zeros(n, dtype=np.float32)
    motion[1:] = np.abs(fr[1:] - fr[:-1]).mean(axis=1)
    bright = fr.mean(axis=1)
    bchg = np.zeros(n, dtype=np.float32)
    bchg[1:] = np.abs(bright[1:] - bright[:-1])
    return motion, bchg


def audio_signal(path: str, audio_idx: int, start: float, dur: float):
    """Audio ka loudness-change envelope (ENV_RATE Hz). Return float32 array ya None."""
    np = _np()
    ff = shutil.which("ffmpeg") or "ffmpeg"
    sr = 8000
    raw = _run_raw([ff, "-nostdin", "-v", "error", "-ss", f"{max(0.0, start):.3f}", "-t", f"{dur:.3f}", "-i", str(path),
                    "-map", f"0:a:{audio_idx}", "-vn", "-sn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"])
    n = len(raw) // 2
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
            continue
        v = _ncc(ot, ft)
        acc = v if acc is None else (acc[: len(v)] + v[: len(acc)]) / 2.0
    if acc is None:
        return None
    idx, p1, p2 = _best_peak(acc, rate)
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
        if om is not None and fm is not None:
            for a in a_list:
                r = _search([om, ob], [fm, fb], FPS, a, f0, o_start, dur)
                if r:
                    out.append((a, r[0], r[1], r[2], "video"))
    if use_audio:
        oa = audio_signal(orig, o_aidx, o_start, dur)
        fa = audio_signal(fan, f_aidx, f0, fl)
        if oa is not None and fa is not None:
            for a in a_list:
                r = _search([oa], [fa], ENV_RATE, a, f0, o_start, dur)
                if r:
                    out.append((a, r[0], r[1], r[2], "audio"))
    return out


def analyze(orig: str, fan: str, orig_audio_idx: int = 0, fan_audio_idx: int = 0,
            lag_max: float = DEFAULT_LAG_MAX, progress=None) -> SyncResult:
    """Offset + drift nikalo. progress(text) optional (thread se bulaya jaata hai)."""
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
    cands = _win(orig, fan, orig_audio_idx, fan_audio_idx, mid, win, lag_max, fd, A_CANDIDATES, has_ov, has_oa)
    if not cands:
        raise SyncError("Signal nahi bana (file padh nahi payi)")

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
    good = [w for w in results if w.score >= 0.30 and w.margin >= 0.08]
    if not good:
        raise SyncError("Dono file ka video/audio match nahi ho paya (alag footage ya bahut alag cut). "
                        "Manual offset ke saath try karo: /sync +2.5 ya /sync -1.2")

    # outlier hatao (lag = fan_t - T; tempo ke saath lag badhta hai, isliye expected line se compare)
    pts = [(w.center, w.center + w.lag, w) for w in good]
    exp_c = sorted(ft - a_sel * T for T, ft, _ in pts)[len(pts) // 2]
    inl = [w for T, ft, w in pts if abs((ft - a_sel * T) - exp_c) < 1.0]
    if not inl:
        inl = [max(good, key=lambda w: w.margin)]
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


def build_filter(res: SyncResult, manual_shift: float, orig_dur: float, fan_audio_idx: int,
                 fan_sr: int = 48000) -> tuple[str, float]:
    """Fan audio ka filter chain. manual_shift: + = audio der se (late), − = pehle.
    Return (filter_complex string, final_shift_seconds)."""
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


def mux_cmd(orig: str, fan: str, out: str, res: SyncResult, mode: str, manual_shift: float,
            orig_info: dict, fan_audio_idx: int = 0, lang: str = "und", title: str = "Fan Dub",
            bitrate: str = "192k", channels: int = 2, fan_sr: int = 48000) -> tuple[list, float]:
    """mode: 'only' (sirf fan dub) | 'both' (original audio + fan dub, fan default)."""
    ff = shutil.which("ffmpeg") or "ffmpeg"
    flt, shift = build_filter(res, manual_shift, orig_info["duration"], fan_audio_idx, fan_sr)
    n_orig_a = len(orig_info["audio"]) if mode == "both" else 0
    cmd = [ff, "-nostdin", "-hide_banner", "-v", "error", "-y", "-i", str(orig), "-i", str(fan),
           "-filter_complex", flt, "-map", "0:v"]
    if mode == "both":
        cmd += ["-map", "0:a?"]
    cmd += ["-map", "[fa]", "-map", "0:s?", "-map", "0:t?", "-map_chapters", "0",
            "-c", "copy", f"-c:a:{n_orig_a}", "aac", f"-b:a:{n_orig_a}", bitrate, f"-ac:a:{n_orig_a}", str(channels),
            f"-metadata:s:a:{n_orig_a}", f"title={title}", f"-metadata:s:a:{n_orig_a}", f"language={lang}"]
    for i in range(n_orig_a):
        cmd += [f"-disposition:a:{i}", "0"]
    cmd += [f"-disposition:a:{n_orig_a}", "default", str(out)]
    return cmd, shift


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


def sanitize_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "", name).strip() or "synced"
