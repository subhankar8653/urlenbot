"""
timeline_sync.py — /sync ka frame-by-frame timeline engine.

Original video ke har frame ko fan-dub video mein dhundha jaata hai:
  • mil gaya      -> us jagah fan-dub ka audio (fan file mein wo scene kahin bhi ho — aage, peeche, idhar-udhar)
  • nahi mila     -> original file ke PEHLE audio track (Japanese) se utna hi hissa
  • fan mein extra (promo / extra scene) -> original mein hai hi nahi, to apne aap chhoot jaata hai
Audio numpy se seedha disk par joda jaata hai (RAM kam lagti hai, hisse kisi bhi order mein ho sakte hain).
"""

import os
import shutil
import subprocess

FPS = 24
W, H = 32, 18
DIM = W * H
ASR = 48000

COARSE_STEP = 12        # original ka har 12va frame (0.5s) candidate dhundhne ke liye
SEQ = 8                 # 8 coarse frame = 4s ka sequence match
SEQ_MIN = 0.62
MAX_LAGS = 80
SWITCH = 2.5            # ek offset se doosre pe jaane ki penalty (jhoothe jump rokne ke liye)
MIN_SIM, MAX_SIM = 0.45, 0.72
MIN_MATCH_SEC = 1.0     # isse chhota "match" bharosemand nahi
MIN_GAP_SEC = 0.5       # isse chhota "gayab" hissa = sirf noise
MIN_COVERAGE = 0.45     # isse kam original mila to ye engine haar maan leta hai (purana tareeka chalega)


def _np():
    import numpy as np
    return np


def _features(AS, path):
    """Har frame ka normalized descriptor (n, DIM) + informative mask. Logo / hardsub wale kinare kaat ke."""
    np = _np()
    ff = shutil.which("ffmpeg") or "ffmpeg"
    vf = f"fps={FPS}:start_time=0,crop=iw*0.88:ih*0.74:iw*0.06:ih*0.08,scale={W}:{H}:flags=area,format=gray"
    raw_path = str(path) + ".gray"
    try:
        rc, _o, _e = AS._popen_wait(
            [ff, "-nostdin", "-v", "error", *AS._TOL_GLOBAL, *AS._TOL_IN, "-i", str(path), "-map", "0:v:0",
             "-an", "-sn", "-dn", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "gray", "-y", raw_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=1800)
        n = os.path.getsize(raw_path) // DIM if os.path.isfile(raw_path) else 0
        if n > FPS * 3600:                  # 1 ghante se lambi (movie) — RAM ke liye purana tareeka
            AS.log("timeline: file 1 ghante se lambi, skip")
            return None, None
        if n < FPS * 30:
            AS.log(f"timeline: frames kam ({n}) rc={rc} {os.path.basename(str(path))}")
            return None, None
        raw = np.memmap(raw_path, dtype=np.uint8, mode="r", shape=(n, DIM))
        feat = np.empty((n, DIM), dtype=np.float32)
        good = np.zeros(n, dtype=bool)
        for i in range(0, n, 4096):
            x = raw[i:i + 4096].astype(np.float32)
            x -= x.mean(axis=1, keepdims=True)
            norm = np.sqrt((x * x).sum(axis=1))
            ok = norm > 4.0 * np.sqrt(DIM)          # kaala / safed / ek-rang frame = koi pehchan nahi
            x /= np.maximum(norm, 1e-6)[:, None]
            x[~ok] = 0.0
            feat[i:i + 4096] = x
            good[i:i + 4096] = ok
        del raw
        return feat, good
    finally:
        try:
            os.remove(raw_path)
        except OSError:
            pass


def _candidate_lags(AS, o, og, f):
    """Poori fan file mein 4s ke sequences dhundho -> possible offsets (frames mein)."""
    np = _np()
    idx = np.arange(0, len(o), COARSE_STEP)
    nf = len(f) - (SEQ - 1) * COARSE_STEP
    if len(idx) < SEQ or nf <= 0:
        return []
    rows_cache = {}                     # sirf chalu window ki similarity rows RAM mein (server 1GB ka)
    votes = []
    for s in range(0, len(idx) - SEQ + 1, SEQ // 2):
        AS._check_cancel()
        rows = [k for k in range(SEQ) if og[idx[s + k]]]
        if len(rows) < SEQ // 2:
            continue
        # sequence mein kuch hilna chahiye, warna static shot kahin bhi "match" ho jaata hai
        q = o[idx[s:s + SEQ]][rows]
        if float((q @ q.T).min()) > 0.97:
            continue
        for r in [r for r in rows_cache if r < s]:
            del rows_cache[r]
        new = [s + k for k in rows if s + k not in rows_cache]
        if new:
            for r, v in zip(new, o[idx[new]] @ f.T):
                rows_cache[r] = v
        acc = np.zeros(nf, dtype=np.float32)
        for k in rows:
            acc += rows_cache[s + k][k * COARSE_STEP:k * COARSE_STEP + nf]
        acc /= len(rows)
        for _ in range(2):
            j = int(np.argmax(acc))
            p = float(acc[j])
            if p < SEQ_MIN:
                break
            # sub-step refine: aas-paas ke har frame offset ko poore 4s pe jaancho
            t = np.arange(int(idx[s]), min(len(o), int(idx[s]) + SEQ * COARSE_STEP))
            lag0 = j - int(idx[s])
            best, blag = -2.0, lag0
            for lag in range(lag0 - COARSE_STEP, lag0 + COARSE_STEP + 1):
                tt = t[(t + lag >= 0) & (t + lag < len(f))]
                if len(tt) < FPS:
                    continue
                v = float((o[tt] * f[tt + lag]).sum(axis=1).mean())
                if v > best:
                    best, blag = v, lag
            votes.append((blag, best))
            acc[max(0, j - FPS * 2):j + FPS * 2] = -1.0
    # paas-paas ke votes ek offset; zyada vote wale pehle
    groups = []
    for lag, sc in sorted(votes):
        if groups and lag - groups[-1][-1][0] <= 1 and lag - groups[-1][0][0] <= 3:
            groups[-1].append((lag, sc))
        else:
            groups.append([(lag, sc)])
    groups = [g for g in groups if len(g) >= 2 or g[0][1] >= 0.85]
    groups.sort(key=lambda g: -sum(s for _l, s in g))
    return [max(g, key=lambda x: x[1])[0] for g in groups[:MAX_LAGS]]


def _path(AS, o, og, f, fg, lags):
    """Viterbi: har original frame ko ek offset (state 0..K-1) ya GAP (state K) do."""
    np = _np()
    n, K = len(o), len(lags)
    sim = np.full((n, K), -1.0, dtype=np.float32)
    for k, lag in enumerate(lags):
        AS._check_cancel()
        t0, t1 = max(0, -lag), min(n, len(f) - lag)
        if t1 > t0:
            sim[t0:t1, k] = np.einsum("ij,ij->i", o[t0:t1], f[t0 + lag:t1 + lag])
    best = sim.max(axis=1)
    typical = float(np.median(best[og])) if og.any() else 0.0
    thr = min(MAX_SIM, max(MIN_SIM, typical - 0.3))
    em = np.zeros((n, K + 1), dtype=np.float32)
    em[:, :K] = np.clip(sim - thr, -0.45, 0.3)
    em[~og, :K] = 0.0                                     # kaala frame: kisi taraf vote nahi
    em[:, :K][sim <= -1.0] = -0.45                        # fan file ke bahar
    score = em[0].copy()
    back = np.zeros((n, K + 1), dtype=np.int16)
    stay = np.arange(K + 1, dtype=np.int16)
    for t in range(1, n):
        j = int(score.argmax())
        jump = score[j] - SWITCH
        sw = score < jump
        back[t] = np.where(sw, j, stay)
        score = np.where(sw, jump, score) + em[t]
        if not t % 4096:
            AS._check_cancel()
    states = np.zeros(n, dtype=np.int32)
    states[-1] = int(score.argmax())
    for t in range(n - 1, 0, -1):
        states[t - 1] = back[t, states[t]]
    return states, sim, thr


def _segments(states, lags, sim):
    """states -> [[start_frame, end_frame, lag_frames | None]] (chhote tukde saaf karke)."""
    K = len(lags)
    segs = []
    for t, s in enumerate(states.tolist()):
        lag = None if s == K else lags[s]
        if segs and segs[-1][2] == lag:
            segs[-1][1] = t + 1
        else:
            segs.append([t, t + 1, lag])

    def _merge(xs):
        out = []
        for s in xs:
            a = out[-1] if out else None
            if a and (a[2] == s[2] or (a[2] is not None and s[2] is not None and abs(a[2] - s[2]) <= 1)):
                if s[1] - s[0] > a[1] - a[0]:
                    a[2] = s[2]
                a[1] = s[1]
            else:
                out.append(list(s))
        return out

    segs = _merge(segs)
    for s in segs:                                        # bahut chhota match = gap
        if s[2] is not None and s[1] - s[0] < MIN_MATCH_SEC * FPS:
            s[2] = None
    segs = _merge(segs)
    for i, s in enumerate(segs):                          # bahut chhota gap = padosi offset
        if s[2] is None and s[1] - s[0] < MIN_GAP_SEC * FPS and len(segs) > 1:
            nb = segs[i - 1] if i else segs[i + 1]
            s[2] = nb[2]
    return _merge(segs)


def analyze(AS, orig, fan, speeds, progress=None):
    """Return (segments[(t0, t1, lag_sec|None)], a, confidence) ya None.  Fan ka time = original time + lag
    (speed `a` wali file mein ye atempo=a ke BAAD ka time hai)."""
    np = _np()
    if progress:
        progress("🔎 Timeline — dono video ke saare frames padh raha hoon...")
    o, og = _features(AS, orig)
    if o is None:
        return None
    f_raw, fg_raw = _features(AS, fan)
    if f_raw is None:
        return None
    best = None
    for a in speeds:
        AS._check_cancel()
        if abs(a - 1.0) < 1e-6:
            f, fg = f_raw, fg_raw
        else:
            ix = np.minimum((np.arange(int(len(f_raw) / a)) * a).round().astype(int), len(f_raw) - 1)
            f, fg = f_raw[ix], fg_raw[ix]
        if progress:
            progress("🔎 Timeline — original ke har scene ko fan dub mein dhundh raha hoon...")
        lags = _candidate_lags(AS, o, og, f)
        if not lags:
            AS.log(f"timeline a={a:.4f}: koi offset nahi mila")
            continue
        states, sim, thr = _path(AS, o, og, f, fg, lags)
        segs = _segments(states, lags, sim)
        matched = sum(s[1] - s[0] for s in segs if s[2] is not None)
        cover = matched / len(o)
        vals = []
        for s0, s1, lag in segs:
            if lag is not None:
                k = lags.index(lag) if lag in lags else None
                if k is not None:
                    vals.append(sim[s0:s1, k][og[s0:s1]])
        conf = float(np.median(np.concatenate(vals))) if vals and sum(len(v) for v in vals) else 0.0
        AS.log(f"timeline a={a:.4f}: lags={len(lags)} thr={thr:.2f} coverage={cover:.2f} conf={conf:.2f} :: "
               + "; ".join(f"[{x / FPS:.2f}-{y / FPS:.2f} " + ("ORIG]" if l is None else f"{l / FPS:+.3f}]")
                           for x, y, l in segs[:80]))
        # speed galat ho to offset seedhi (chhote-chhote kadam) ki tarah badalta hai — tab agli speed aazmao
        stairs = sum(1 for p, q in zip(segs, segs[1:])
                     if p[2] is not None and q[2] is not None and 0 < abs(q[2] - p[2]) <= FPS // 2)
        rank = cover - 0.01 * stairs
        if best is None or rank > best[0]:
            best = (rank, segs, a, conf, cover)
        if cover >= 0.7 and stairs < 4:
            break
    if best is None or best[4] < MIN_COVERAGE:
        return None
    _r, segs, a, conf, _c = best
    return [(x / FPS, y / FPS, None if l is None else l / FPS) for x, y, l in segs], a, conf


# ───────────────────────── audio assembly ─────────────────────────
def _decode(AS, src, idx, ch, dst, af=""):
    ff = shutil.which("ffmpeg") or "ffmpeg"
    chain = "aresample=async=1:first_pts=0" + (f",{af}" if af else "")
    AS._popen_wait([ff, "-nostdin", "-v", "error", *AS._TOL_GLOBAL, *AS._TOL_IN, "-i", str(src), "-map", f"0:a:{idx}",
                    "-vn", "-sn", "-dn", "-af", chain, "-ac", str(ch), "-ar", str(ASR), "-f", "s16le", "-y", dst],
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=1800)
    return os.path.getsize(dst) // (2 * ch) if os.path.isfile(dst) else 0


def build_audio(AS, orig, fan, segments, fan_idx, ch, duration, shift, a, delay, dst):
    """Final audio (raw s16le, 48k, `ch` channel) dst mein likho. shift: + = fan audio der se.
    Return original-track se bhare gaye seconds."""
    np = _np()
    fan_pcm, org_pcm = dst + ".fan", dst + ".org"
    try:
        nf = _decode(AS, fan, fan_idx, ch, fan_pcm, f"atempo={a:.6f}" if abs(a - 1.0) > 0.0003 else "")
        if nf < ASR:
            raise AS.SyncError("Fan-dub audio decode nahi hua")
        F = np.memmap(fan_pcm, dtype=np.int16, mode="r", shape=(nf, ch))
        has_gap = any(s[2] is None for s in segments)
        O, no = None, 0
        if has_gap and AS.probe(orig)["audio"]:
            no = _decode(AS, orig, 0, ch, org_pcm)        # pehla audio track = original (Japanese)
            if no:
                O = np.memmap(org_pcm, dtype=np.int16, mode="r", shape=(no, ch))
        total = int(round(duration * ASR))
        out = np.memmap(dst, dtype=np.int16, mode="w+", shape=(total, ch))
        fade = int(0.015 * ASR)

        def _put(src, start, x0, x1):
            L = x1 - x0
            buf = np.zeros((L, ch), dtype=np.float32)
            lo, hi = max(0, -start), min(L, len(src) - start)
            if hi > lo:
                buf[lo:hi] = src[start + lo:start + hi]
            return buf

        # original track ki loudness fan dub ke barabar (shared BGM/SFX wale hisson se naapa)
        gain = 1.0
        if O is not None:
            rf, ro = [], []
            for t0, t1, lag in segments:
                if lag is None:
                    continue
                for T in np.arange(t0, t1 - 1.0, 5.0):
                    i, j = int(T * ASR), int((T + lag + delay - shift) * ASR)
                    if 0 <= i < no - ASR and 0 <= j < nf - ASR:
                        ro.append(float(np.sqrt(np.mean(O[i:i + ASR].astype(np.float32) ** 2))))
                        rf.append(float(np.sqrt(np.mean(F[j:j + ASR].astype(np.float32) ** 2))))
            if ro and np.median(ro) > 30 and np.median(rf) > 30:
                gain = float(min(2.0, max(0.5, np.median(rf) / np.median(ro))))
        filled = 0.0
        for t0, t1, lag in segments:
            AS._check_cancel()
            x0, x1 = int(round(t0 * ASR)), min(total, int(round(t1 * ASR)))
            if t1 >= duration - 0.25:
                x1 = total
            if x1 <= x0:
                continue
            if lag is None:
                filled += (x1 - x0) / ASR
                if O is None:
                    continue
                buf = _put(O, x0, x0, x1) * gain
            else:
                buf = _put(F, x0 + int(round((lag + delay - shift) * ASR)), x0, x1)
            n = min(fade, len(buf) // 2)
            if n:
                ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)[:, None]
                if x0 > 0:
                    buf[:n] *= ramp
                if x1 < total:
                    buf[-n:] *= ramp[::-1]
            out[x0:x1] = np.clip(buf, -32768, 32767).astype(np.int16)
        out.flush()
        del out, F, O
        AS.log(f"timeline audio: orig-fill={filled:.1f}s gain={gain:.2f}")
        return filled
    finally:
        for p in (fan_pcm, org_pcm):
            try:
                os.remove(p)
            except OSError:
                pass
