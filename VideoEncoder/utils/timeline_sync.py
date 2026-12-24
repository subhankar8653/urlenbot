"""
timeline_sync.py — /sync ka frame-by-frame timeline engine.

Original video ke har frame ko fan-dub video mein dhundha jaata hai:
  • mil gaya      -> us jagah fan-dub ka audio (fan file mein wo scene kahin bhi ho — aage, peeche, idhar-udhar)
  • nahi mila     -> original file ke PEHLE audio track (Japanese) se utna hi hissa
  • fan mein extra (promo / extra scene) -> original mein hai hi nahi, to apne aap chhoot jaata hai
Audio numpy se seedha disk par joda jaata hai (RAM kam lagti hai, hisse kisi bhi order mein ho sakte hain).

r35: analysis ALAG process mein chalta hai (kam priority, 1 CPU thread, RAM / time par nazar). RAM kam padi to
sirf wahi process band hota hai — bot nahi.
"""

import sys

if __name__ == "__main__":
    sys.path.pop(0)          # utils/ ki files (jaise queue.py) standard library ko na dhakein

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time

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
TIME_LIMIT = int(os.getenv("SYNC_TIMELINE_LIMIT", "600"))       # sec
MIN_FREE_MB = int(os.getenv("SYNC_MIN_FREE_MB", "90"))         # server ki free RAM isse neeche => analysis roko


def _np():
    import numpy as np
    return np


def _features(AS, path, work, tag):
    """Har frame ka normalized descriptor (n, DIM) + informative mask. Logo / hardsub wale kinare kaat ke."""
    np = _np()
    ff = shutil.which("ffmpeg") or "ffmpeg"
    vf = f"fps={FPS}:start_time=0,crop=iw*0.88:ih*0.74:iw*0.06:ih*0.08,scale={W}:{H}:flags=area,format=gray"
    raw_path = os.path.join(work, tag + ".gray")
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
        # disk par rakho: RAM kam pade to kernel in pages ko chhod sakta hai
        feat = np.memmap(os.path.join(work, tag + ".feat"), dtype=np.float32, mode="w+", shape=(n, DIM))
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
        feat.flush()
        return feat, good
    finally:
        try:
            os.remove(raw_path)
        except OSError:
            pass


def _candidate_lags(AS, o, og, f, progress=None):
    """Poori fan file mein 4s ke sequences dhundho -> possible offsets (frames mein)."""
    np = _np()
    idx = np.arange(0, len(o), COARSE_STEP)
    nf = len(f) - (SEQ - 1) * COARSE_STEP
    if len(idx) < SEQ or nf <= 0:
        return []
    rows_cache = {}                     # sirf chalu window ki similarity rows RAM mein (server 1GB ka)
    votes = []
    starts = range(0, len(idx) - SEQ + 1, SEQ // 2)
    for n_done, s in enumerate(starts):
        AS._check_cancel()
        if progress and n_done % 40 == 0:
            progress(f"🔎 Timeline — scene dhundh raha hoon {n_done * 100 // len(starts)}%")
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


def _speed_score(AS, o, og, f):
    """12 jagah ke 4s tukde fan file mein dhundh ke average match — sasta, sirf speed chunne ke liye."""
    np = _np()
    span = SEQ * COARSE_STEP
    scores, pts = [], []
    for s in np.linspace(FPS * 5, max(FPS * 5, len(o) - span - FPS * 5), 12).astype(int):
        AS._check_cancel()
        ix = s + np.arange(SEQ) * COARSE_STEP
        ix = ix[(ix < len(o))]
        ix = ix[og[ix]]
        if len(ix) < SEQ // 2:
            continue
        sim = o[ix] @ f.T
        nf = len(f) - span
        if nf <= 0:
            return 0.0
        acc = sum(sim[k, i - s: i - s + nf] for k, i in enumerate(ix)) / len(ix)
        lag = int(np.argmax(acc)) - int(s)
        best, blag = 0.0, lag
        for d in range(-COARSE_STEP, COARSE_STEP + 1):      # exact frame pe poore 4s jaancho
            tt = np.arange(s, min(len(o), s + span))
            tt = tt[(tt + lag + d >= 0) & (tt + lag + d < len(f))]
            if len(tt) >= FPS:
                v = float((o[tt] * f[tt + lag + d]).sum(axis=1).mean())
                if v > best:
                    best, blag = v, lag + d
        scores.append(best)
        if best >= SEQ_MIN:
            pts.append((int(s), blag))
    scores.sort(reverse=True)
    score = float(np.mean(scores[:8])) if scores else 0.0    # cut wale hisse score na girayein
    # sahi speed pe ek hi tukde ke andar offset nahi khisakta
    slopes = [abs(l2 - l1) / (s2 - s1) for (s1, l1), (s2, l2) in zip(pts, pts[1:]) if s2 > s1 and abs(l2 - l1) < 3 * FPS]
    return score, (float(np.median(slopes)) if slopes else 1.0)


def analyze(AS, orig, fan, speeds, work, progress=None):
    """Return (segments[(t0, t1, lag_sec|None)], a, confidence) ya None.  Fan ka time = original time + lag
    (speed `a` wali file mein ye atempo=a ke BAAD ka time hai)."""
    np = _np()
    if progress:
        progress("🔎 Timeline — original video ke frames padh raha hoon...")
    o, og = _features(AS, orig, work, "o")
    if o is None:
        return None
    if progress:
        progress("🔎 Timeline — fan dub video ke frames padh raha hoon...")
    f_raw, fg_raw = _features(AS, fan, work, "f")
    if f_raw is None:
        return None

    def _at(a):
        if abs(a - 1.0) < 1e-6:
            return f_raw, fg_raw
        ix = np.minimum((np.arange(int(len(f_raw) / a)) * a).round().astype(int), len(f_raw) - 1)
        fm = np.memmap(os.path.join(work, "fa.feat"), dtype=np.float32, mode="w+", shape=(len(ix), DIM))
        for i in range(0, len(ix), 4096):
            fm[i:i + 4096] = f_raw[ix[i:i + 4096]]
        return fm, fg_raw[ix]

    # speed PEHLE chuno (sasta test) — poora analysis sirf ek baar chalta hai
    a = speeds[0]
    if len(speeds) > 1:
        if progress:
            progress("🔎 Timeline — video speed check...")
        res = {k: _speed_score(AS, o, og, _at(k)[0]) for k in speeds}
        top = max(v[0] for v in res.values())
        near = [k for k in speeds if res[k][0] >= top - 0.02]
        a = min(near, key=lambda k: (round(res[k][1], 4), speeds.index(k)))
        AS.log("timeline speeds: " + " ".join(f"{k:.4f}={v[0]:.3f}/{v[1]:.4f}" for k, v in res.items()) + f" -> {a:.4f}")

    f, fg = _at(a)
    lags = _candidate_lags(AS, o, og, f, progress)
    if not lags:
        AS.log(f"timeline a={a:.4f}: koi offset nahi mila")
        return None
    if progress:
        progress("🔎 Timeline — scenes jod raha hoon...")
    states, sim, thr = _path(AS, o, og, f, fg, lags)
    segs = _segments(states, lags, sim)
    cover = sum(s[1] - s[0] for s in segs if s[2] is not None) / len(o)
    vals = [sim[s0:s1, lags.index(lag)][og[s0:s1]] for s0, s1, lag in segs if lag is not None and lag in lags]
    conf = float(np.median(np.concatenate(vals))) if vals and sum(len(v) for v in vals) else 0.0
    AS.log(f"timeline a={a:.4f}: lags={len(lags)} thr={thr:.2f} coverage={cover:.2f} conf={conf:.2f} :: "
           + "; ".join(f"[{x / FPS:.2f}-{y / FPS:.2f} " + ("ORIG]" if l is None else f"{l / FPS:+.3f}]")
                       for x, y, l in segs[:80]))
    if cover < MIN_COVERAGE:
        return None
    return [(x / FPS, y / FPS, None if l is None else l / FPS) for x, y, l in segs], a, conf


# ───────────────────────── alag process (bot ko bachane ke liye) ─────────────────────────
def _free_mb():
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def analyze_isolated(AS, orig, fan, speeds, progress=None):
    """analyze() ko child process mein chalao. Result ya None; wajah hamesha log mein."""
    work = tempfile.mkdtemp(prefix="tl_", dir=os.path.dirname(os.path.abspath(str(orig))))
    msg_path, res_path = os.path.join(work, "msg.txt"), os.path.join(work, "result.json")
    env = dict(os.environ, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
               MALLOC_ARENA_MAX="2")
    proc = None
    try:
        with open(os.path.join(work, "err.txt"), "wb") as err:
            proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), str(orig), str(fan), work] + [repr(s) for s in speeds],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, env=env, start_new_session=True)
        t0, seen, low = time.time(), 0, None

        def _drain():
            nonlocal seen
            if not os.path.isfile(msg_path):
                return
            with open(msg_path, "rb") as fh:
                fh.seek(seen)
                data = fh.read()
            data = data[:data.rfind(b"\n") + 1]
            seen += len(data)
            for line in data.decode("utf-8", "ignore").splitlines():
                if line.startswith("P ") and progress:
                    progress(line[2:])
                elif line.startswith("L "):
                    AS.log(line[2:])

        while proc.poll() is None:
            AS._check_cancel()
            _drain()
            free = _free_mb()
            if free is not None:
                low = free if low is None else min(low, free)
                if free < MIN_FREE_MB:
                    AS.log(f"timeline: free RAM {free}MB — analysis roka (bot bachane ke liye)")
                    return None
            if time.time() - t0 > TIME_LIMIT:
                AS.log(f"timeline: {TIME_LIMIT}s se zyada laga — roka")
                return None
            time.sleep(0.5)
        _drain()
        AS.log(f"timeline process rc={proc.returncode} time={time.time() - t0:.0f}s lowest_free={low}MB")
        if proc.returncode != 0 or not os.path.isfile(res_path):
            with open(os.path.join(work, "err.txt"), "rb") as fh:
                AS.log("timeline stderr: " + fh.read()[-800:].decode("utf-8", "ignore"))
            return None
        with open(res_path) as fh:
            data = json.load(fh)
        if not data:
            return None
        segs, a, conf = data
        return [tuple(x) for x in segs], a, conf
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)       # child + uske ffmpeg
            except OSError:
                pass
            proc.wait()
        shutil.rmtree(work, ignore_errors=True)


def _child(argv):
    orig, fan, work, speeds = argv[0], argv[1], argv[2], [float(x) for x in argv[3:]]
    try:
        os.nice(10)                                       # bot ke baaki kaam pehle
        with open("/proc/self/oom_score_adj", "w") as fh:
            fh.write("1000")                              # RAM khatam ho to kernel pehle ISE mare, bot ko nahi
    except OSError:
        pass
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "audio_sync_child", os.path.join(os.path.dirname(os.path.abspath(__file__)), "audio_sync.py"))
    AS = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = AS
    spec.loader.exec_module(AS)
    out = open(os.path.join(work, "msg.txt"), "a", buffering=1, encoding="utf-8")

    class _Log:
        def add(self, m):
            out.write("".join(f"L {x}\n" for x in str(m).splitlines()))

    AS.set_log(_Log())
    try:
        res = analyze(AS, orig, fan, speeds, work, lambda t: out.write(f"P {t}\n"))
        with open(os.path.join(work, "result.json"), "w") as fh:
            json.dump(res, fh)
    finally:
        AS.cleanup_temp()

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
        fade, CHUNK = int(0.015 * ASR), 10 * ASR

        def _put(src, start, L):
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
        filled, pos = 0.0, 0
        with open(dst, "wb") as out:                       # 10-10 sec karke likho — RAM mein poora hissa kabhi nahi
            def _silence(upto):
                nonlocal pos
                while pos < upto:
                    n = min(CHUNK, upto - pos)
                    out.write(bytes(n * ch * 2))
                    pos += n

            for t0, t1, lag in segments:
                x0, x1 = max(pos, int(round(t0 * ASR))), min(total, int(round(t1 * ASR)))
                if t1 >= duration - 0.25:
                    x1 = total
                if x1 <= x0:
                    continue
                _silence(x0)
                src = O if lag is None else F
                off = 0 if lag is None else int(round((lag + delay - shift) * ASR))
                vol = gain if lag is None else 1.0
                if lag is None:
                    filled += (x1 - x0) / ASR
                if src is None:
                    _silence(x1)
                    continue
                n = min(fade, (x1 - x0) // 2)
                for c0 in range(x0, x1, CHUNK):
                    AS._check_cancel()
                    c1 = min(x1, c0 + CHUNK)
                    buf = _put(src, c0 + off, c1 - c0) * vol
                    if n:                                   # jod par 15ms fade (click na aaye)
                        p = np.arange(c0, c1)
                        env = np.ones(len(p), dtype=np.float32)
                        if x0 > 0:
                            env = np.minimum(env, (p - x0) / n)
                        if x1 < total:
                            env = np.minimum(env, (x1 - 1 - p) / n)
                        buf *= env.astype(np.float32)[:, None]
                    out.write(np.clip(buf, -32768, 32767).astype(np.int16).tobytes())
                    pos = c1
            _silence(total)
        del F, O
        AS.log(f"timeline audio: orig-fill={filled:.1f}s gain={gain:.2f}")
        return filled
    finally:
        for p in (fan_pcm, org_pcm):
            try:
                os.remove(p)
            except OSError:
                pass


if __name__ == "__main__":
    _child(sys.argv[1:])
