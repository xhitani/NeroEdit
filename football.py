"""Football goals -> vertical clips.

1. Find goals: commentary keywords (from the Whisper transcript) fused with crowd-roar
   loudness; replays of an earlier goal are dropped.
2. Cut each goal: build-up + celebration, snapped to shot changes.
3. Reframe to 9:16 by following the action (the cluster of players on the pitch, the ball
   when the optional ball detector is installed), smoothed over the whole shot.
4. Render with a GOAL overlay, normalised audio and fades.

Plugged into the Flask app by register(app, ctx); see podcast_app_directed.py.
"""
import bisect
import json
import os
import re
import subprocess
import tempfile
import threading
import uuid

import numpy as np

DETECTOR_VERSION = "2.0-adaptive-fusion"
print(f"[football] detector {DETECTOR_VERSION} loaded from {__file__}", flush=True)

OUT_W, OUT_H = 1080, 1920
ROAR_WIN = 0.5          # seconds per loudness window
ROAR_MIN_DB = 6.0       # dB above the local median that counts as a roar
REPLAY_WINDOW = 75.0    # events closer than this are one goal (the rest are replays)
SAMPLE_STEP = 0.2       # seconds between tracking samples
BALL_STEP = 0.4         # seconds between ball-detector samples (it is slow)
CUT_DIFF = 18.0         # mean gray-level change between frames that marks a shot change
GREEN_MIN = 0.30        # share of green pixels that makes a frame "play"
PITCH_MIN = 0.12        # a zoomed-in shot still shows at least this much grass
LARGE_BLOB = 0.012      # one figure this share of the frame = a player filling the shot

# ---------------------------------------------------------------- goal words
# Direct goal calls receive a high base score: a goal word should not need a
# coincidentally loud crowd peak to survive.
_ARABIC_DIACRITICS = re.compile(r"[\u064b-\u065f\u0670\u0640]")

def _normalise_token(value):
    value = str(value or "").strip().lower().replace("\u2019", "'")
    value = _ARABIC_DIACRITICS.sub("", value)
    return value.translate(str.maketrans({"أ":"ا", "إ":"ا", "آ":"ا", "ى":"ي"}))

_POS = [
    (re.compile(r"\bg+o{2,}a*l+s?\b|\bgoals?!\b|\bgoal\b(?!\s*(?:kick|line|keeper|difference|mouth|area|post|side))"), 4.8, "goal", True),
    (re.compile(r"\bgol(?:azo)?\b|\bgolo\b|\bgolazo\b"), 4.8, "gol", True),
    (re.compile(r"هدف|جول|اهداف|سجل|يسجل|سجّل|يسجّل"), 4.8, "goal (ar)", True),
    (re.compile(r"\b(?:quel|superbe|magnifique|incroyable|beau) but\b|\bbut[!.]+\b|\bbut pour\b|\bmarqu(?:e|é|ent|ait)\b|\bfile au fond\b|\bc'est dedans\b"), 4.2, "but (fr)", True),
    (re.compile(r"\bback of the net\b|\bfinds? the net\b|\bin the net\b"), 4.0, "net", True),
    (re.compile(r"\b(?:he|she|they) scores?\b|\bscores?!?\b|\bscored\b"), 4.0, "scores", True),
    (re.compile(r"\bit'?s in\b|\bwhat a (?:goal|strike|finish|volley|header)\b"), 3.4, "goal call", False),
    (re.compile(r"\bequali[sz](?:er|es|ed)?\b|\bopener\b|\bbrace\b|\bhat[- ]?trick\b"), 3.0, "milestone", False),
    (re.compile(r"\b(?:top|bottom|far|near) corner\b|\bunbelievable\b|\bincredible\b|\bsensational\b|\bmagnificent\b|\bscreamer\b"), 1.8, "excited commentary", False),
]
_NEG = [
    (re.compile(r"\bsav(?:e|ed|es|ing)\b|\bkeeper saves?\b"), 2.8),
    (re.compile(r"\bwide\b|\bover the bar\b|\bhits? the (?:post|bar|woodwork)\b|\boff the (?:post|bar)\b|\bcrossbar\b|\bwoodwork\b|\bgoal kick\b"), 2.8),
    (re.compile(r"\boffside\b|\bdisallowed\b|\bno goal\b|\bvar\b|\bchalked off\b|\bruled out\b"), 3.2),
    (re.compile(r"\bnearly\b|\balmost\b|\bso close\b|\bcould have\b|\bmiss(?:ed|es)?\b|\bdenied\b"), 1.8),
]


def _even(v):
    return int(v) // 2 * 2


def _fmt(t):
    m, s = divmod(int(max(0, t)), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _keyword_events(segs):
    """Extract timestamped goal calls from Whisper's word-level transcript."""
    toks = []
    for seg in segs or []:
        words = seg.get("words") or []
        if words:
            for w in words:
                if w.get("s") is None:
                    continue
                token = _normalise_token(w.get("w"))
                if token:
                    toks.append((token, float(w["s"])))
        elif seg.get("text") and seg.get("start") is not None:
            # Fallback for subtitle/segment-only transcripts (less precise timing).
            for token in re.findall(r"[^\s]+", _normalise_token(seg["text"])):
                toks.append((token, float(seg["start"])))
    if not toks:
        return []
    toks.sort(key=lambda x: x[1])
    joined = " ".join(t for t, _ in toks)
    offsets, pos = [], 0
    for token, _ in toks:
        offsets.append(pos)
        pos += len(token) + 1

    def at(char_pos):
        return toks[max(0, bisect.bisect_right(offsets, char_pos) - 1)][1]

    positive, negative = [], []
    for rx, weight, label, direct in _POS:
        for match in rx.finditer(joined):
            positive.append({"t": at(match.start()), "weight": weight,
                             "label": label, "direct": direct})
    for rx, weight in _NEG:
        negative.extend((at(m.start()), weight) for m in rx.finditer(joined))

    positive.sort(key=lambda e: e["t"])
    result = []
    for hit in positive:
        nearby_neg = sum(w for t, w in negative if abs(t-hit["t"]) <= 4.0)
        nearby_pos = sum(e["weight"] for e in positive
                         if e is not hit and abs(e["t"]-hit["t"]) <= 5.0)
        score = hit["weight"] + min(1.2, nearby_pos * 0.2) - nearby_neg
        # A direct goal call survives without crowd confirmation, unless clearly negated.
        if hit["direct"] and nearby_neg < 2.8:
            score = max(score, hit["weight"])
        if score > 0:
            result.append({"t": hit["t"], "score": score,
                           "label": hit["label"], "direct": hit["direct"]})

    # Collapse several recognised words from one excited sentence into one event.
    kept = []
    for event in sorted(result, key=lambda e: (-e["score"], e["t"])):
        if all(abs(event["t"] - old["t"]) > 7.0 for old in kept):
            kept.append(event)
    return sorted(kept, key=lambda e: e["t"])


# ---------------------------------------------------------------- crowd roar
def _window_rms(video, ctx):
    """Read half-second RMS windows with bounded memory, even for long matches."""
    win_bytes = int(4000 * ROAR_WIN) * 2
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", video, "-vn", "-ac", "1", "-ar", "4000", "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    rms, carry = [], b""
    try:
        while True:
            chunk = proc.stdout.read(win_bytes * 2000)
            if not chunk:
                break
            carry += chunk
            usable = len(carry) // win_bytes * win_bytes
            if usable:
                x = np.frombuffer(carry[:usable], dtype=np.int16).astype(np.float32)
                rms.extend(np.sqrt((x.reshape(-1, win_bytes // 2) ** 2).mean(axis=1)).tolist())
                carry = carry[usable:]
            if ctx.cancelled():
                proc.kill()
                raise ctx.JobCancelled()
    finally:
        proc.stdout.close()
        proc.wait()
    if proc.returncode:
        raise RuntimeError("FFmpeg could not read match audio; check that the downloaded video has an audio track")
    return np.asarray(rms, dtype=np.float32)


def find_roars(video, ctx, sensitivity="normal"):
    """Adaptive crowd peaks. Threshold is dB above a rolling local loudness baseline."""
    rms = _window_rms(video, ctx)
    n = len(rms)
    if n < 10:
        return []
    db = 20.0 * np.log10(rms + 1.0)
    # 90-second rolling median removes broadcast-wide loudness/compression differences.
    k = max(3, int(90 / ROAR_WIN) | 1)
    padded = np.pad(db, k // 2, mode="edge")
    baseline = np.median(np.lib.stride_tricks.sliding_window_view(padded, k), axis=1)
    delta = db - baseline
    smooth_n = max(3, int(1.5 / ROAR_WIN))
    smooth = np.convolve(delta, np.ones(smooth_n) / smooth_n, mode="same")
    # Adaptive robust floor plus a sensitivity-specific minimum.
    med = float(np.median(smooth))
    mad = float(np.median(np.abs(smooth - med))) * 1.4826
    floors = {"strict": 5.0, "normal": 3.4, "loose": 2.2}
    threshold = max(floors.get(sensitivity, 3.4), med + 2.8 * mad)
    sep = max(1, int(12 / ROAR_WIN))
    peaks = []
    for i in np.argsort(-smooth):
        i = int(i)
        if smooth[i] < threshold:
            break
        lo, hi = max(0, i-2), min(n, i+3)
        if smooth[i] < float(np.max(smooth[lo:hi])):
            continue
        if all(abs(i - r["i"]) > sep for r in peaks):
            peaks.append({"i": i, "t": i * ROAR_WIN + ROAR_WIN / 2,
                          "db": float(smooth[i]), "threshold": threshold})
    return sorted(peaks, key=lambda r: r["t"])


# ---------------------------------------------------------------- goal list
def _heat_bonus(heat, t):
    for h in heat or []:
        try:
            if float(h.get("start_time", 0)) <= t <= float(h.get("end_time", 0)):
                return 2.5 * max(0.0, min(1.0, float(h.get("value", 0))) - 0.4) / 0.6
        except (TypeError, ValueError):
            continue
    return 0.0


def find_goals(segs, roars, heat, opts):
    """Fuse commentary, adaptive crowd peaks and YouTube heatmap; return goals + audit log."""
    sensitivity = opts.get("sensitivity", "normal")
    threshold = {"strict": 6.0, "normal": 4.3, "loose": 3.0}.get(sensitivity, 4.3)
    events, used_roars = [], set()
    speech = np.array(sorted(float(w["s"]) for sg in (segs or [])
                             for w in (sg.get("words") or []) if w.get("s") is not None))

    def talking(t):
        return bool(len(speech)) and bool(np.any(np.abs(speech - t) <= 8.0))

    mode = opts.get("detect", "both")
    if mode == "both":
        for kw in _keyword_events(segs):
            candidates = [(i, r) for i, r in enumerate(roars)
                          if kw["t"] - 4.0 <= r["t"] <= kw["t"] + 12.0]
            best = max(candidates, key=lambda x: x[1]["db"], default=None)
            db = best[1]["db"] if best else 0.0
            if best:
                used_roars.add(best[0])
            heat_score = _heat_bonus(heat, kw["t"])
            score = kw["score"] + 0.22 * min(db, 12.0) + heat_score
            events.append({"t": kw["t"], "kw": kw["label"], "roar": db,
                           "score": score, "source": "commentary", "direct": kw.get("direct", False)})

    # Crowd-only events are candidates in both modes; in fused mode they are down-weighted
    # when commentary is clearly active, but not discarded (commentators may misspeak).
    for i, roar in enumerate(roars):
        if mode == "both" and i in used_roars:
            continue
        penalty = 0.65 if mode == "both" and talking(roar["t"]) else 0.0
        heat_score = _heat_bonus(heat, roar["t"])
        score = 1.45 + 0.55 * min(roar["db"], 12.0) - penalty + heat_score
        events.append({"t": max(0.0, roar["t"] - 1.0), "kw": "", "roar": roar["db"],
                       "score": score, "source": "crowd", "direct": False})

    # Heatmap-only candidates help when both audio channels are poor; only strong peaks qualify.
    for h in heat or []:
        try:
            a, b, value = float(h.get("start_time", 0)), float(h.get("end_time", 0)), float(h.get("value", 0))
            if b >= a and value >= 0.72:
                t = (a + b) / 2.0
                if all(abs(t - e["t"]) > 12.0 for e in events):
                    events.append({"t": t, "kw": "", "roar": 0.0,
                                   "score": 1.0 + 3.8 * min(1.0, value),
                                   "source": "heatmap", "direct": False})
        except (TypeError, ValueError):
            continue

    events.sort(key=lambda e: e["t"])
    # Merge only near-identical moments (not every goal in a 75-second window).
    merged = []
    for event in events:
        if merged and event["t"] - merged[-1]["t"] <= 12.0:
            old = merged[-1]
            if event["score"] > old["score"]:
                event["roar"] = max(event.get("roar", 0), old.get("roar", 0))
                if not event.get("kw"):
                    event["kw"] = old.get("kw", "")
                merged[-1] = event
            else:
                old["roar"] = max(old.get("roar", 0), event.get("roar", 0))
                if not old.get("kw") and event.get("kw"):
                    old["kw"] = event["kw"]
                old["score"] = max(old["score"], event["score"])
        else:
            merged.append(dict(event))

    qualified = [e for e in merged if e["score"] >= threshold]
    qualified.sort(key=lambda e: -e["score"])
    selected = qualified[:opts.get("count", 5)]
    if opts.get("order", "time") == "time":
        selected.sort(key=lambda e: e["t"])

    debug = [f"Diagnostics: {len(speech)} transcript word timestamps, {len(roars)} crowd peaks, "
             f"{len(heat or [])} heatmap segments; mode={mode}, threshold={threshold:.1f}."]
    selected_ids = {id(e) for e in selected}
    # Identify selected events by stable time/source rather than object identity.
    selected_keys = {(round(e["t"], 2), e.get("source")) for e in selected}
    for event in merged:
        chosen = (round(event["t"], 2), event.get("source")) in selected_keys
        status = "GOAL" if chosen else ("BELOW" if event["score"] < threshold else "LIMIT")
        debug.append(f"{status:5} {_fmt(event['t'])} score={event['score']:.1f} "
                     f"source={event.get('source','?')} commentary={event.get('kw') or '-'} "
                     f"crowd=+{event.get('roar',0):.1f}dB")
    if not merged:
        debug.append("No candidates: no goal keywords, no crowd peaks and no strong heatmap peaks.")
    return selected, debug


# ---------------------------------------------------------------- tracking
def _face_fn(base):
    """Median face x (in the small frame) or None; used for close-ups with no pitch."""
    try:
        import director
        detect, close, _backend = director._make_detector(base)
    except Exception:  # noqa: BLE001
        return None, (lambda: None)
    clock = [0]

    def fn(small):
        clock[0] += 200
        try:
            faces = detect(small, clock[0])
        except Exception:  # noqa: BLE001
            return None
        return float(np.median([x + w / 2 for x, _y, w, _h in faces])) if faces else None
    return fn, close


def _ball_fn(base):
    """Optional ball detector (ultralytics + models/yolov8s.pt). Slow, and generic COCO
    models often miss a broadcast-size ball, so it only refines the player-cluster target."""
    path = os.path.join(base, "models", "yolov8s.pt")
    if not os.path.isfile(path):
        return None
    try:
        from ultralytics import YOLO
        model = YOLO(path)
    except Exception as e:  # noqa: BLE001
        print(f"[football] ball detector unavailable: {e}", flush=True)
        return None

    def fn(frame):
        res = model.predict(frame, imgsz=1280, conf=0.15, classes=[32], verbose=False, device="cpu")[0]
        best = None
        for b in res.boxes:
            conf = float(b.conf[0])
            x1, y1, x2, y2 = b.xyxy[0].tolist()
            if best is None or conf > best[2]:
                best = ((x1 + x2) / 2, (y1 + y2) / 2, conf)
        return best
    return fn


def _sample(frame, small_w, small_h, back, t, shot, face_fn):
    """One tracking sample. kind: "wide" (small players, follow the play), "player" (the
    broadcast zoomed in on someone: frame him, ignore the ball) or "other" (crowd, bench...)."""
    import cv2
    small = cv2.resize(frame, (small_w, small_h), interpolation=cv2.INTER_AREA)
    green = cv2.inRange(cv2.cvtColor(small, cv2.COLOR_BGR2HSV), (35, 40, 40), (90, 255, 255))
    gr = float(np.count_nonzero(green)) / green.size
    s = {"t": t, "shot": shot, "green": gr, "cx": None, "ball": None, "kind": "other", "blob": None}
    if gr >= PITCH_MIN:
        pitch = cv2.morphologyEx(green, cv2.MORPH_CLOSE, np.ones((31, 31), np.uint8))
        fg = cv2.morphologyEx(cv2.bitwise_and(pitch, cv2.bitwise_not(green)),
                              cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        cols = np.count_nonzero(fg, axis=0)
        total = int(cols.sum())
        if total >= 25:                                         # centre of everything on the pitch
            median = float(np.searchsorted(np.cumsum(cols) / total, 0.5))
            mode = float(np.argmax(np.convolve(cols, np.ones(41) / 41.0, mode="same")))
            s["cx"] = (0.5 * median + 0.5 * mode) * back
        # A zoomed-in player is far bigger than the holes closed above, so look for him separately:
        # a large non-grass shape with a body-like outline, surrounded by grass.
        nong = cv2.morphologyEx(cv2.bitwise_not(green), cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        count, lab, stats, cents = cv2.connectedComponentsWithStats(nong, connectivity=8)
        figs = []
        for i in range(1, count):
            x, y, w, h, area = (int(v) for v in stats[i])
            if area < LARGE_BLOB * small_w * small_h:
                continue
            if not (0.2 <= w / max(h, 1) <= 1.6) or area / float(w * h) < 0.3:
                continue                                        # lines, arcs, banners: not a body
            comp = (lab == i).astype(np.uint8)
            ring = cv2.dilate(comp, np.ones((15, 15), np.uint8)) & (1 - comp)
            if ring.any() and float(np.count_nonzero(green[ring > 0])) / np.count_nonzero(ring) >= 0.45:
                figs.append((float(area), float(cents[i][0])))
        if figs:
            # the operator keeps his subject in the middle: of the big figures, take the central one
            top = max(a for a, _ in figs)
            subject = min((f for f in figs if f[0] >= 0.5 * top), key=lambda f: abs(f[1] - small_w / 2.0))
            s["kind"] = "player"
            s["blob"] = subject[1] * back
        elif gr >= GREEN_MIN:
            s["kind"] = "wide"
    if s["kind"] == "other" and face_fn is not None:            # celebration, bench, crowd
        fx = face_fn(small)
        if fx is not None:
            s["cx"] = fx * back
    return s


def analyze(video, t0, t1, ctx, base, use_ball=False):
    """One pass over [t0, t1]: shot changes (every frame) and tracking samples."""
    import cv2
    cap = cv2.VideoCapture(video)
    if not cap.isOpened():
        raise RuntimeError("could not open the video for tracking")
    W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    cap.set(cv2.CAP_PROP_POS_MSEC, t0 * 1000.0)
    first = (cap.get(cv2.CAP_PROP_POS_FRAMES) or 0.0) / fps
    small_w = 480
    small_h = max(2, int(H * small_w / W))
    back = W / small_w
    face_fn, close = _face_fn(base)
    ball_fn = _ball_fn(base) if use_ball else None
    frame_shot, cuts, samples = [], [], []
    prev, shot, next_s, next_b, n = None, 0, 0.0, 0.0, 0
    try:
        while True:
            if ctx.cancelled():
                raise ctx.JobCancelled()
            ok, frame = cap.read()
            if not ok:
                break
            t = first + n / fps
            n += 1
            if t > t1:
                break
            tiny = cv2.cvtColor(cv2.resize(frame, (96, 54), interpolation=cv2.INTER_AREA),
                                cv2.COLOR_BGR2GRAY).astype(np.float32)
            if prev is not None and float(np.mean(np.abs(tiny - prev))) > CUT_DIFF:
                shot += 1
                cuts.append(t)
                next_s = t
            prev = tiny
            frame_shot.append(shot)
            if t >= next_s - 1e-6:
                s = _sample(frame, small_w, small_h, back, t, shot, face_fn)
                if ball_fn is not None and s["kind"] == "wide" and t >= next_b - 1e-6:
                    b = ball_fn(frame)
                    s["ball"] = (b[0], b[1]) if b else None
                    next_b = t + BALL_STEP
                samples.append(s)
                next_s = t + SAMPLE_STEP
    finally:
        cap.release()
        close()
    if not frame_shot:
        raise RuntimeError("OpenCV could not decode this video (an unusual codec such as AV1?). "
                           "Download it again in H.264, or re-encode it with ffmpeg.")
    return {"W": W, "H": H, "fps": fps, "t0": first, "frame_shot": frame_shot,
            "cuts": cuts, "samples": samples}


def _medfilt(x, k=5):
    if len(x) < k:
        return x
    xp = np.pad(x, k // 2, mode="edge")
    return np.median(np.lib.stride_tricks.sliding_window_view(xp, k), axis=1)


def _gauss(x, sigma):
    if len(x) < 3:
        return x
    r = int(3 * sigma) + 1
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    return np.convolve(np.pad(x, r, mode="edge"), k / k.sum(), mode="valid")


def _snap(t, cuts, tol):
    near = [c for c in cuts if abs(c - t) <= tol]
    return min(near, key=lambda c: abs(c - t)) if near else t


def _clean_runs(flags, min_on=3, max_gap=4):
    """Debounce: a zoom-in must last min_on samples, and short dropouts inside it are ignored."""
    f = np.array(flags, dtype=bool)
    n, i = len(f), 0
    while i < n:
        if not f[i]:
            j = i
            while j < n and not f[j]:
                j += 1
            if i > 0 and j < n and (j - i) < max_gap:
                f[i:j] = True
            i = j
        else:
            i += 1
    i = 0
    while i < n:
        if f[i]:
            j = i
            while j < n and f[j]:
                j += 1
            if (j - i) < min_on:
                f[i:j] = False
            i = j
        else:
            i += 1
    return f


def _deadzone(x, dz):
    """Virtual tripod: hold still until the target leaves +-dz, then follow just enough."""
    out, cam = np.empty_like(x), x[0]
    for i, v in enumerate(x):
        if v - cam > dz:
            cam = v - dz
        elif cam - v > dz:
            cam = v + dz
        out[i] = cam
    return out


def _track(an, a, b, pro=True):
    """(crop-centre x per output frame in [a, b), label per frame: WIDE / PLAYER / OTHER).

    WIDE: follow the play (player group, plus the ball if detected).
    PLAYER: the broadcast zoomed in on a player: frame him with a steady tripod, ignore the ball."""
    W, H, fps = an["W"], an["H"], an["fps"]
    crop_w = OUT_W * H / OUT_H
    half = crop_w / 2.0
    n = max(1, int(round((b - a) * fps)))
    by_shot = {}
    for s in an["samples"]:
        by_shot.setdefault(s["shot"], []).append(s)
    series = {}
    for sh, ss in by_shot.items():
        ts = np.array([s["t"] for s in ss])
        is_player = _clean_runs([s["kind"] == "player" for s in ss]) if pro else np.zeros(len(ss), bool)
        raw = np.array([np.nan if s["cx"] is None else s["cx"] for s in ss], dtype=float)
        blob = np.array([np.nan if s["blob"] is None else s["blob"] for s in ss], dtype=float)
        use_blob = is_player & ~np.isnan(blob)
        raw[use_blob] = blob[use_blob]
        ok = ~np.isnan(raw)
        target = np.interp(ts, ts[ok], raw[ok]) if ok.any() else np.full(len(ts), W / 2.0)
        ball = np.array([np.nan if s["ball"] is None else s["ball"][0] for s in ss], dtype=float)
        bok = ~np.isnan(ball) & ~is_player                      # no ball chasing in player shots
        if bok.any():
            bok &= np.abs(ball - target) < 0.45 * W
            if bok.any():
                target = np.where(bok, 0.7 * np.where(bok, ball, 0.0) + 0.3 * target, target)
        med = _medfilt(target, 5)
        wide_s = _gauss(med, 0.55 / SAMPLE_STEP)
        play_s = _gauss(_deadzone(_gauss(med, 0.9 / SAMPLE_STEP), 0.12 * crop_w), 0.3 / SAMPLE_STEP)
        final = _gauss(np.where(is_player, play_s, wide_s), 0.25 / SAMPLE_STEP)
        series[sh] = (ts, final, is_player, [s["kind"] for s in ss])
    out = np.empty(n)
    shots = np.empty(n, dtype=int)
    labels = []
    for i in range(n):
        t = a + i / fps
        k = int(min(max(round((t - an["t0"]) * fps), 0), len(an["frame_shot"]) - 1))
        sh = an["frame_shot"][k]
        shots[i] = sh
        ts, xs, ip, kinds = series.get(sh) or next(iter(series.values()))
        out[i] = np.interp(t, ts, xs)
        j = int(np.argmin(np.abs(ts - t)))
        labels.append("PLAYER" if ip[j] else ("WIDE" if kinds[j] == "wide" else "OTHER"))
    step = crop_w / fps                     # at most one crop-width per second
    for i in range(1, n):
        if shots[i] == shots[i - 1]:
            out[i] = out[i - 1] + max(-step, min(step, out[i] - out[i - 1]))
    return np.clip(out, half, W - half), labels


def build_track(an, a, b, pro=True):
    return _track(an, a, b, pro)[0]


def write_debug_sheet(video, a, b, an, cx, labels, path, n=8):
    """A picture of the camera work: source frames with the crop box and the shot type."""
    import cv2
    cap = cv2.VideoCapture(video)
    fps, half = an["fps"], (OUT_W * an["H"] / OUT_H) / 2.0
    colors = {"PLAYER": (255, 200, 0), "WIDE": (0, 220, 255), "OTHER": (190, 190, 190)}
    tiles = []
    for k in range(n):
        i = int((len(cx) - 1) * (k + 0.5) / n)
        cap.set(cv2.CAP_PROP_POS_MSEC, (a + i / fps) * 1000.0)
        ok, fr = cap.read()
        if not ok:
            continue
        col = colors[labels[i]]
        cv2.rectangle(fr, (int(cx[i] - half), 0), (int(cx[i] + half), fr.shape[0] - 1), col, max(3, fr.shape[1] // 200))
        for thick, c in ((6, (0, 0, 0)), (2, col)):
            cv2.putText(fr, f"{labels[i]}  {i / fps:.1f}s", (16, 44), cv2.FONT_HERSHEY_SIMPLEX,
                        max(0.8, fr.shape[1] / 900), c, thick, cv2.LINE_AA)
        tiles.append(cv2.resize(fr, (480, max(2, int(480 * fr.shape[0] / fr.shape[1])))))
    cap.release()
    if not tiles:
        return False
    if len(tiles) % 2:
        tiles.append(np.zeros_like(tiles[0]))
    rows = [np.hstack(tiles[i:i + 2]) for i in range(0, len(tiles), 2)]
    cv2.imwrite(path, np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 80])
    return True


# ---------------------------------------------------------------- rendering
def _ass_time(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def write_goal_ass(path, rel_goal, label, extra):
    head = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
        "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Goal,DejaVu Sans,130,&H0000E6FF,&H0000E6FF,&H00000000,&H64000000,-1,0,0,0,100,100,2,0,1,8,0,8,40,40,230,0\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    text = label.replace("{", "(").replace("}", ")")
    if extra:
        text += "\\N{\\fs58}" + extra.replace("{", "(").replace("}", ")")
    start = max(0.0, rel_goal - 0.3)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(head + f"Dialogue: 1,{_ass_time(start)},{_ass_time(start + 3.2)},Goal,,0,0,0,,"
                 "{\\fad(150,300)}" + text + "\n")


def render_follow(video, a, b, out, ass, an, cx, o, ctx):
    """Read the source with OpenCV, apply the smoothed virtual camera, pipe to ffmpeg."""
    import cv2
    H = an["H"]
    fps = an["fps"]
    n = len(cx)
    dur = n / fps
    scale = OUT_H / H
    half = OUT_W / scale / 2.0
    af = []
    if o["normalize"]:
        af.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    if o["fade"]:
        af += ["afade=t=in:st=0:d=0.15", f"afade=t=out:st={max(0.0, dur - 0.25):.2f}:d=0.25"]
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
           "-s", f"{OUT_W}x{OUT_H}", "-r", f"{fps:.5f}", "-i", "-",
           "-ss", f"{a:.3f}", "-t", f"{dur:.3f}", "-i", video, "-map", "0:v"]
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                            "stream=index", "-of", "csv=p=0", video], capture_output=True, text=True)
    has_audio = bool(probe.stdout.strip())
    if has_audio:
        cmd += ["-map", "1:a:0"]
        if af:
            cmd += ["-af", ",".join(af)]
    else:
        cmd += ["-an"]
    if ass:
        esc = ass.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
        cmd += ["-vf", f"subtitles='{esc}'"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-t", f"{dur:.3f}", out]
    err = tempfile.TemporaryFile()
    try:
        cap = cv2.VideoCapture(video)
        cap.set(cv2.CAP_PROP_POS_MSEC, a * 1000.0)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err)
        try:
            last = None
            for i in range(n):
                if ctx.cancelled():
                    proc.kill()
                    raise ctx.JobCancelled()
                ok, frame = cap.read()
                if ok:
                    last = frame
                elif last is None:
                    break
                m = np.float32([[scale, 0, -(cx[i] - half) * scale], [0, scale, 0]])
                img = cv2.warpAffine(last, m, (OUT_W, OUT_H), flags=cv2.INTER_LINEAR,
                                     borderMode=cv2.BORDER_REPLICATE)
                try:
                    proc.stdin.write(img.tobytes())
                except BrokenPipeError:
                    break
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            rc = proc.wait()
        finally:
            cap.release()
            if proc.poll() is None:
                proc.kill()
        if rc != 0:
            err.seek(0)
            tail = err.read().decode(errors="replace").strip().splitlines()[-4:]
            raise RuntimeError("football render failed: " + " | ".join(tail))
    finally:
        err.close()


# ---------------------------------------------------------------- the job
def run_goal_job(jid, o, ctx):
    ctx.begin(jid)
    job_dir = os.path.join(ctx.OUT_DIR, jid)
    os.makedirs(job_dir, exist_ok=True)
    try:
        ctx.update_job(jid, status="running", step="Downloading the match...", pct=4)
        video, title, heat, _vtt = ctx.download(o["url"], jid, False)
        ctx.check_cancel()
        ctx.update_job(jid, title=title or o["url"], heatmap=bool(heat))
        segs = []
        if o["detect"] == "both":
            ctx.update_job(jid, step=f"Transcribing the commentary (Whisper {o['whisper']}); "
                                     "a full match takes a while...", pct=10)
            segs = ctx.transcribe(video, title, o["whisper"], "")
        ctx.check_cancel()
        ctx.update_job(jid, step="Listening for crowd roars...", pct=45)
        roars = find_roars(video, ctx, o["sensitivity"])
        goals, debug = find_goals(segs, roars, heat, o)
        ctx.update_job(jid, events=debug[:160])
        if not goals:
            ctx.update_job(jid, status="done", pct=100,
                           step="No goal candidates passed the threshold. Expand diagnostics below; "
                                "the downloaded source was kept so you can retry without downloading again.")
            return

        import cv2
        used, clips = set(), []
        for idx, g in enumerate(goals, 1):
            ctx.check_cancel()
            pct = 50 + int(45 * (idx - 1) / len(goals))
            label = f"Goal {idx} at {_fmt(g['t'])}"
            ctx.update_job(jid, step=f"Analysing the camera work for {label}...", pct=pct)
            lo, hi = max(0.0, g["t"] - o["lead"] - 6.0), g["t"] + o["tail"] + 4.0
            an = analyze(video, lo, hi, ctx, ctx.BASE, use_ball=o["ball"])
            a = _snap(g["t"] - o["lead"], an["cuts"], 5.0)
            b = _snap(g["t"] + o["tail"], an["cuts"], 3.5)
            a, b = max(an["t0"], a), min(an["t0"] + len(an["frame_shot"]) / an["fps"], b)
            if b - a < 6.0:
                a, b = max(an["t0"], g["t"] - o["lead"]), g["t"] + o["tail"]
            ass = None
            if o["goal_text"] or o["overlay"]:
                ass = os.path.join(job_dir, f"{idx:02d}_goal.ass")
                write_goal_ass(ass, g["t"] - a, "GOAL!" if o["goal_text"] else "", o["overlay"])
            filename = ctx.unique_filename(f"goal {idx} {_fmt(g['t']).replace(':', 'm')}s", idx, used)
            out_path = os.path.join(job_dir, filename)
            ctx.update_job(jid, step=f"Rendering {label}...", pct=pct + 4)
            portrait = an["W"] / an["H"] < 1.2
            debug_file = None
            if o["framing"] == "follow" and not portrait:
                cx, labels = _track(an, a, b, o["pro_camera"])
                render_follow(video, a, b, out_path, ass, an, cx, o, ctx)
                if o["debug"]:
                    debug_file = f"{idx:02d}_debug.jpg"
                    if not write_debug_sheet(video, a, b, an, cx, labels, os.path.join(job_dir, debug_file)):
                        debug_file = None
            else:
                ro = dict(o, frame="bars" if o["framing"] == "bars" else "blur", crop_x=50.0,
                          track_faces=False, captions=False, title_overlay=False)
                ctx.render_clip(video, a, b, out_path, ass, ro, track_expr=None)
            if ass:
                try:
                    os.remove(ass)
                except OSError:
                    pass
            why = (f"Commentary: {g['kw']}" if g["kw"] else "Crowd roar only") + \
                  f" | crowd +{g['roar']:.1f} dB | score {g['score']:.1f}" + \
                  (f" | {g.get('replays', 0)} replay(s) skipped" if g.get("replays", 0) else "")
            near = " ".join(s["text"] for s in segs if g["t"] - 8 <= s.get("start", -99) <= g["t"] + 8)
            clips.append({"file": filename, "url": f"/files/{jid}/{filename}", "start": round(a, 2),
                          "end": round(b, 2), "score": f"{g['score']:.1f}", "title": label,
                          "reason": why, "text": near[:400], "debug_file": debug_file,
                          "debug": f"/football/debug/{jid}/{debug_file}" if debug_file else ""})
            ctx.update_job(jid, clips=list(clips))
        if o["delete_source"]:
            ctx.remove_sources(jid)
        ctx.update_job(jid, status="done", pct=100, step=f"Done: {len(clips)} goal clip(s)", clips=clips)
    except ctx.JobCancelled:
        if o["delete_source"]:
            ctx.remove_sources(jid)
        kept = (ctx.get_job(jid) or {}).get("clips") or []
        keep = {c.get("file") for c in kept} | {c.get("debug_file") for c in kept}
        for name in os.listdir(job_dir):
            if name.endswith((".mp4", ".ass", ".jpg")) and name not in keep:
                try:
                    os.remove(os.path.join(job_dir, name))
                except OSError:
                    pass
        ctx.update_job(jid, status="error", cancelled=True, pct=100,
                       step=f"Stopped by you ({len(kept)} finished clip(s) kept)")
    except Exception as e:  # noqa: BLE001
        if o["delete_source"]:
            ctx.remove_sources(jid)
        ctx.update_job(jid, status="error", step=str(e), pct=100)
    finally:
        ctx.end(jid)


# ---------------------------------------------------------------- web
def _num(v, lo, hi, default):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def _choice(v, allowed, default):
    return v if v in allowed else default


def parse_opts(p):
    return {
        "url": str(p.get("url") or "").strip(),
        "count": int(_num(p.get("count"), 1, 30, 5)),
        "detect": _choice(p.get("detect"), ("both", "crowd"), "both"),
        "sensitivity": _choice(p.get("sensitivity"), ("strict", "normal", "loose"), "loose"),
        "whisper": _choice(p.get("whisper"), ("tiny", "base", "small"), "small"),
        "lead": _num(p.get("lead"), 4, 40, 14.0),
        "tail": _num(p.get("tail"), 3, 30, 9.0),
        "order": _choice(p.get("order"), ("time", "best"), "time"),
        "framing": _choice(p.get("framing"), ("follow", "blur", "bars"), "follow"),
        "ball": bool(p.get("ball", False)),
        "pro_camera": bool(p.get("pro_camera", True)),
        "debug": bool(p.get("debug", False)),
        "goal_text": bool(p.get("goal_text", True)),
        "overlay": str(p.get("overlay") or "").strip()[:60],
        "normalize": bool(p.get("normalize", True)),
        "fade": bool(p.get("fade", True)),
        "delete_source": bool(p.get("delete_source", False)),
    }


def register(app, ctx):
    from flask import Response, jsonify, request

    @app.route("/football")
    def football_page():
        return Response(PAGE, mimetype="text/html; charset=utf-8")

    @app.route("/football/debug/<jid>/<name>")
    def football_debug(jid, name):
        from flask import abort, send_from_directory
        if not re.fullmatch(r"[0-9a-f]{8}", jid) or not re.fullmatch(r"\d{2}_debug\.jpg", name):
            abort(404)
        return send_from_directory(os.path.join(ctx.OUT_DIR, jid), name)

    @app.route("/api/football/jobs", methods=["POST"])
    def football_create():
        o = parse_opts(request.get_json(silent=True) or {})
        if not re.match(r"^https?://", o["url"], re.I):
            return jsonify({"error": "A valid http(s) video URL is required"}), 400
        if not getattr(ctx, "url_ok", lambda u: True)(o["url"]):
            return jsonify({"error": "That address is not a public website (private-network addresses are blocked)"}), 400
        if ctx.running_jobs():
            return jsonify({"error": "Another job is still running; wait for it or stop it first"}), 409
        jid = uuid.uuid4().hex[:8]
        rec = {"id": jid, "status": "queued", "step": "Queued...", "pct": 0, "title": o["url"],
               "heatmap": False, "clips": [], "kind": "football", "events": []}
        with ctx.JOBS_LOCK:
            ctx.JOBS[jid] = dict(rec)
        job_dir = os.path.join(ctx.OUT_DIR, jid)
        os.makedirs(job_dir, exist_ok=True)
        ctx.save_meta(job_dir, rec)
        threading.Thread(target=run_goal_job, args=(jid, o, ctx), daemon=True).start()
        return jsonify({"id": jid, "status": "queued"}), 202


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Football goals</title>
<style>
:root{--bg:#0b0b0b;--fg:#ececec;--card:#151515;--line:#2b2b2b;--acc:#f5a000;--mut:#9a9a9a;--bad:#ff6b6b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}
main{max-width:980px;margin:0 auto;padding:24px 16px 64px}
a.back{color:var(--mut);text-decoration:none;font-size:.9rem}
h1{font-size:1.6rem;margin:8px 0 4px}
.sub{color:var(--mut);margin:0 0 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:16px}
input[type=url],input[type=text]{width:100%;padding:12px;border:1px solid var(--line);border-radius:8px;background:#0f0f0f;color:var(--fg);font-size:1rem}
input[type=number],select{padding:7px;border:1px solid var(--line);border-radius:6px;background:#0f0f0f;color:var(--fg);font-size:.9rem}
input[type=number]{width:74px}
fieldset{border:1px solid var(--line);border-radius:8px;margin:12px 0 0;padding:10px 12px}
legend{font-size:.85rem;color:var(--mut);padding:0 6px}
.row{display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin-top:8px}
label{display:flex;gap:6px;align-items:center;font-size:.9rem}
.mut{color:var(--mut);font-size:.8rem}
button{background:var(--acc);color:#111;font-weight:700;border:0;border-radius:8px;padding:12px 22px;font-size:1rem;cursor:pointer}
button.stop{background:transparent;color:var(--bad);border:1px solid var(--bad)}
button:disabled{opacity:.5;cursor:wait}
.bar{height:8px;background:var(--line);border-radius:4px;overflow:hidden;margin-top:10px}
.bar>div{height:100%;background:var(--acc);width:0;transition:width .4s}
.err{color:var(--bad);white-space:pre-wrap}
.clips{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px}
video{width:100%;aspect-ratio:9/16;background:#000;border-radius:8px}
.meta{font-size:.8rem;color:var(--mut);margin:6px 0}
.txt{font-size:.85rem;max-height:6.5em;overflow:auto;white-space:pre-wrap}
a.dl{display:inline-block;margin-top:6px;color:var(--acc);font-weight:600}
pre{white-space:pre-wrap;font-size:.8rem;color:var(--mut);margin:8px 0 0}
</style></head><body><main>
<a class="back" href="/">← Podcast clipper</a>
<h1>⚽ Football goals</h1>
<p class="sub">Paste a match or highlights URL. It finds the goals and cuts each one as a vertical clip.</p>
<div class="card">
  <input id="url" type="url" placeholder="https://www.youtube.com/watch?v=..." autofocus>
  <div class="row">
    <label>Goals (max) <input id="count" type="number" min="1" max="30" value="5"></label>
    <label>Detect goals from
      <select id="detect"><option value="both" selected>Commentary + crowd (recommended)</option><option value="crowd">Crowd only (any language)</option></select></label>
    <label>Sensitivity
      <select id="sens"><option value="strict">Strict</option><option value="normal">Normal</option><option value="loose" selected>Loose</option></select></label>
    <label>Whisper
      <select id="whisper"><option value="tiny">tiny (fastest)</option><option value="base">base</option><option value="small" selected>small</option></select></label>
  </div>
  <div class="row">
    <label>Build-up before the goal (sec) <input id="lead" type="number" min="4" max="40" value="14"></label>
    <label>Celebration after (sec) <input id="tail" type="number" min="3" max="30" value="9"></label>
    <label>Order <select id="order"><option value="time">As they happened</option><option value="best">Best first</option></select></label>
  </div>
  <fieldset><legend>Framing</legend>
    <div class="row">
      <label><input type="radio" name="framing" value="follow" checked> Follow the action (9:16 crop)</label>
      <label><input type="radio" name="framing" value="blur"> Blurred top and bottom (fit)</label>
      <label><input type="radio" name="framing" value="bars"> Black bars (fit)</label>
    </div>
    <div class="row"><label><input type="checkbox" id="pro" checked> Pro camera: when the broadcast zooms in on a player, frame the player and stop chasing the ball</label></div>
    <div class="row"><label><input type="checkbox" id="ball"> Also detect the ball (slow; needs ultralytics and models/yolov8s.pt)</label></div>
    <div class="row"><label><input type="checkbox" id="debug"> Save a camera preview picture next to each clip (crop box + shot type)</label></div>
  </fieldset>
  <fieldset><legend>Overlay</legend>
    <div class="row">
      <label><input type="checkbox" id="goaltext" checked> Show “GOAL!” at the goal</label>
      <input id="overlay" type="text" maxlength="60" placeholder="Extra text under it (optional), e.g. Messi 23'" style="flex:1;min-width:220px">
    </div>
  </fieldset>
  <fieldset><legend>Polish</legend>
    <div class="row">
      <label><input type="checkbox" id="norm" checked> Even out loudness</label>
      <label><input type="checkbox" id="fade" checked> Fade audio in and out</label>
      <label><input type="checkbox" id="delsrc"> Delete the downloaded match when done (saves disk)</label>
    </div>
  </fieldset>
  <div class="row"><button id="go">Find goals</button><button id="stop" class="stop" hidden>■ Stop job</button></div>
  <p class="mut">Only use videos you own or have permission to reuse. A full match is a big download and the commentary takes a while to transcribe; “Crowd only” skips that step.</p>
</div>
<div class="card" id="status" hidden>
  <div id="step"></div>
  <div class="bar"><div id="fill"></div></div>
  <div class="err" id="err"></div>
</div>
<details class="card" id="evbox" hidden><summary>Everything it detected (GOAL marks the ones it cut)</summary><pre id="events"></pre></details>
<div class="clips" id="clips"></div>
<script>
const $ = id => document.getElementById(id);
function el(tag, attrs, ...kids){
  const e = document.createElement(tag);
  for(const [k, v] of Object.entries(attrs || {})){
    if(k === 'class') e.className = v; else if(k === 'text') e.textContent = v; else e.setAttribute(k, v);
  }
  for(const c of kids) e.append(c);
  return e;
}
let timer = null, jobId = null, shown = 0;
function finish(){ clearInterval(timer); $('go').disabled = false; $('stop').hidden = true; $('stop').disabled = false; $('stop').textContent = '■ Stop job'; }
async function poll(){
  const r = await fetch('/api/jobs/' + jobId);
  if(!r.ok){ finish(); return; }
  const j = await r.json();
  $('step').textContent = (j.title ? j.title + ' - ' : '') + j.step;
  $('fill').style.width = j.pct + '%';
  $('err').textContent = j.status === 'error' && !j.cancelled ? (j.step || '') : '';
  if(j.events && j.events.length){ $('evbox').hidden = false; $('events').textContent = j.events.join('\n'); }
  while(shown < j.clips.length){
    const c = j.clips[shown++];
    const d = el('div', {class:'card'});
    d.append(el('video', {controls:'', preload:'metadata', src:c.url}));
    d.append(el('div', {class:'meta', text:c.title + ' | ' + c.start + 's-' + c.end + 's | score ' + c.score}));
    d.append(el('div', {class:'txt', text:c.reason + (c.text ? '\n\n' + c.text : '')}));
    d.append(el('a', {class:'dl', href:c.url, download:'', text:'Download MP4'}));
    if(c.debug) d.append(el('a', {class:'dl', href:c.debug, target:'_blank', style:'margin-left:14px', text:'Camera preview'}));
    $('clips').append(d);
  }
  if(j.status === 'done' || j.status === 'error') finish();
}
$('go').onclick = async () => {
  $('clips').textContent = ''; shown = 0; $('err').textContent = ''; $('events').textContent = ''; $('evbox').hidden = true;
  $('status').hidden = false; $('step').textContent = 'Starting...'; $('fill').style.width = '0';
  $('go').disabled = true;
  const body = {
    url: $('url').value, count: +$('count').value, detect: $('detect').value, sensitivity: $('sens').value,
    whisper: $('whisper').value, lead: +$('lead').value, tail: +$('tail').value, order: $('order').value,
    framing: document.querySelector('input[name=framing]:checked').value, ball: $('ball').checked,
    pro_camera: $('pro').checked, debug: $('debug').checked,
    goal_text: $('goaltext').checked, overlay: $('overlay').value, normalize: $('norm').checked,
    fade: $('fade').checked, delete_source: $('delsrc').checked
  };
  const r = await fetch('/api/football/jobs', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const j = await r.json();
  if(!r.ok){ $('step').textContent = 'Could not start'; $('err').textContent = j.error; $('go').disabled = false; return; }
  jobId = j.id; $('stop').hidden = false;
  timer = setInterval(poll, 1500); poll();
};
$('stop').onclick = async () => {
  if(!jobId || !confirm('Stop this job? Clips that are already finished are kept.')) return;
  $('stop').disabled = true; $('stop').textContent = 'Stopping...';
  await fetch('/api/jobs/' + jobId + '/cancel', {method:'POST'});
};
</script></main></body></html>
"""
