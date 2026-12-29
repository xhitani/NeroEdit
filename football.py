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
import ball_track
import uuid

import numpy as np

DETECTOR_VERSION = "2.0-adaptive-fusion"
print(f"[football] detector {DETECTOR_VERSION} loaded from {__file__}", flush=True)

OUT_W, OUT_H = 1080, 1920
ROAR_WIN = 0.5          # seconds per loudness window
ROAR_MIN_DB = 6.0       # dB above the local median that counts as a roar
REPLAY_WINDOW = 75.0    # events closer than this are one goal (the rest are replays)
SAMPLE_STEP = 0.2       # seconds between tracking samples
BALL_STEP = 0.12         # seconds between ball-detector samples (it is slow)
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
        if mode == "both" and (roar["db"] < 4.0 or roar["t"] < 15):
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
            if b >= a and value >= 9:  # off: most-replayed alone is not a goal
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
        if merged and event["t"] - merged[-1]["t"] <= 45.0:
            old = merged[-1]
            if event["score"] > old["score"]:
                event["t"] = old["t"]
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


def _on_grass(frame, x1, y1, x2, y2):
    """True for a small object with mostly grass around it."""
    import cv2
    size = max(x2 - x1, y2 - y1)
    if size > 0.03 * frame.shape[1]:
        return False
    patch = frame[max(0, int(y1 - 1.5 * size)):int(y2 + 1.5 * size),
                  max(0, int(x1 - 1.5 * size)):int(x2 + 1.5 * size)]
    if patch.size == 0:
        return False
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    return cv2.inRange(hsv, (30, 50, 40), (90, 255, 255)).mean() / 255 > 0.5


def _ball_fn(base):
    """Ball detector. Uses models/football-ball.pt (trained on football video, run on overlapping
    tiles) if present, else models/yolov8s.pt. Returns [(x, y, confidence)] for every detection."""
    tuned_path = os.path.join(base, "models", "football-ball.pt")
    path = tuned_path if os.path.isfile(tuned_path) else os.path.join(base, "models", "yolov8s.pt")
    if not os.path.isfile(path):
        return None
    try:
        from ultralytics import YOLO
        model = YOLO(path)
    except Exception as e:  # noqa: BLE001
        print(f"[football] ball detector unavailable: {e}", flush=True)
        return None
    tuned = path == tuned_path
    ids = [k for k, v in model.names.items() if "ball" in str(v).lower()] if tuned else [32]
    print(f"[football] ball model: {os.path.basename(path)}", flush=True)

    def fn(frame):
        h, w = frame.shape[:2]
        if not tuned:
            r = model.predict(frame, imgsz=1280, conf=0.15, classes=ids, verbose=False, device=0)[0]
            return [((b.xyxy[0][0] + b.xyxy[0][2]) / 2, (b.xyxy[0][1] + b.xyxy[0][3]) / 2, float(b.conf[0]))
                    for b in r.boxes]
        xs = sorted({0, max(0, (w - 640) // 2), max(0, w - 640)})
        ys = sorted({0, max(0, h - 640)})
        tiles = [(x, y) for y in ys for x in xs]
        res = model.predict([frame[y:y + 640, x:x + 640] for x, y in tiles], imgsz=640, conf=0.12,
                            classes=ids, verbose=False, device=0)
        out = []
        for r, (x, y) in zip(res, tiles):
            for b in r.boxes:
                x1, y1, x2, y2 = b.xyxy[0].tolist()
                out.append((x + (x1 + x2) / 2, y + (y1 + y2) / 2, float(b.conf[0])))
        return out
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


def _pitch_filter(frame, balls):
    """Keep ball detections that sit on the pitch (or just above it, if confident)."""
    import cv2
    if not balls:
        return balls
    h, w = frame.shape[:2]
    sw = 192
    sh = max(2, int(sw * h / w))
    hsv = cv2.cvtColor(cv2.resize(frame, (sw, sh), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV)
    hue = hsv[..., 0]
    cand = (hsv[..., 1] > 40) & (hsv[..., 2] > 30) & (hue >= 25) & (hue <= 100)
    if cand.mean() < 0.08:
        return []
    peak = int(np.bincount(hue[cand].ravel(), minlength=180).argmax())
    m = cv2.inRange(hsv, (max(0, peak - 14), 35, 30), (min(179, peak + 14), 255, 255))
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11)))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(m)
    if n < 2:
        return []
    big = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    pitch = ((lab == big) * 255).astype(np.uint8)
    if float(pitch.mean()) / 255.0 < 0.15:
        return []
    cnts, _ = cv2.findContours(pitch, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    filled = np.zeros_like(pitch)
    cv2.drawContours(filled, cnts, -1, 255, -1)
    k = int(0.25 * sh) * 2 + 1
    air = cv2.dilate(filled, cv2.getStructuringElement(cv2.MORPH_RECT, (1, k)))
    r = max(4, int(0.04 * sw))
    out = []
    for b in balls:
        x, y, c = int(float(b[0]) * sw / w), int(float(b[1]) * sh / h), float(b[2])
        if not (0 <= x < sw and 0 <= y < sh):
            continue
        if filled[y, x]:
            win = pitch[max(0, y - r):y + r + 1, max(0, x - r):x + r + 1]
            if float(win.mean()) / 255.0 >= 0.2:
                out.append(b)
        elif air[y, x] and c >= 0.5:
            out.append(b)
    return out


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
    recent = []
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
            if prev is not None:
                diff = float(np.mean(np.abs(tiny - prev)))
                usual = float(np.median(recent)) if recent else 0.0
                if diff > CUT_DIFF and diff > 2.5 * usual and (not cuts or t - cuts[-1] >= 0.5):
                    shot += 1
                    cuts.append(t)
                    next_s = t
                if diff > 1.0:                      # ignore repeated frames
                    recent = (recent + [diff])[-12:]
            prev = tiny
            frame_shot.append(shot)
            if t >= next_s - 1e-6:
                s = _sample(frame, small_w, small_h, back, t, shot, face_fn)
                if ball_fn is not None and s["kind"] in ("wide", "player") and t >= next_b - 1e-6:
                    bs = _pitch_filter(frame, ball_fn(frame) or [])
                    s["balls"] = bs
                    s["ball"] = max(bs, key=lambda q: q[2])[:2] if bs else None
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


def _ball_blend(ts, target, ball, ok, W):
    """Lean toward the ball, bridging missed samples so the crop never flips back and forth."""
    idx = np.flatnonzero(ok & (np.abs(ball - target) < 0.45 * W))
    if not len(idx):
        return target
    off = np.interp(ts, ts[idx], ball[idx] - target[idx])
    gap = np.min(np.abs(ts[:, None] - ts[idx][None, :]), axis=1)
    return target + 0.9 * np.clip((1.4 - gap) / 0.6, 0, 1) * off


def _steady(raw, other, W):
    """No pitch in view: hold one position; move only when faces stay elsewhere for about 1 s."""
    out = raw.copy()
    n, i = len(raw), 0
    while i < n:
        if not other[i]:
            i += 1
            continue
        j = i
        while j < n and other[j]:
            j += 1
        run = raw[i:j]
        first = run[~np.isnan(run)][:10]
        cur = float(np.median(first)) if len(first) else W / 2.0
        for k in range(i, j):
            win = raw[max(i, k - 3):min(j, k + 4)]
            win = win[~np.isnan(win)]
            if (len(win) >= 4 and abs(np.median(win) - cur) > 0.15 * W
                    and np.median(np.abs(win - np.median(win))) < 0.06 * W):
                cur = float(np.median(win))
            out[k] = cur
        i = j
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
        raw = _steady(raw, np.array([s["kind"] == "other" for s in ss]), W)
        ok = ~np.isnan(raw)
        target = np.interp(ts, ts[ok], raw[ok]) if ok.any() else np.full(len(ts), W / 2.0)
        from ball_path import best_path
        dets = [[(float(b[0]), float(b[1]), float(b[2])) for b in (s.get("balls") or [])] for s in ss]
        if len(ss) >= 10:   # drop anything that sits still on screen: logos, scoreboard
            seen = {}
            for ds in dets:
                for key in {(round(d[0] / 8), round(d[1] / 8)) for d in ds}:
                    seen[key] = seen.get(key, 0) + 1
            dets = [[d for d in ds if seen[(round(d[0] / 8), round(d[1] / 8))] < 0.5 * len(ss)] for ds in dets]
        path = best_path(dets, [0] * len(ss), W, 1.0 / SAMPLE_STEP)
        ball = np.array([path[i][0] if i in path else np.nan for i in range(len(ss))], dtype=float)
        wide_hit = [i in path and not is_player[i] for i in range(len(ss))]
        ok = np.array([i in path and any(wide_hit[max(0, i - 10):i + 11]) for i in range(len(ss))], dtype=bool)
        target = _ball_blend(ts, target, ball, ok, W)
        print(f"[football] shot {sh}: ball used in {int(ok.sum())} of {len(ss)} samples", flush=True)
        mix = _gauss((is_player & ~ok).astype(float), 0.4 / SAMPLE_STEP)
        med = _medfilt(target, 5)
        wide_s = _gauss(med, 0.25 / SAMPLE_STEP)
        play_s = _gauss(_deadzone(_gauss(med, 0.9 / SAMPLE_STEP), 0.12 * crop_w), 0.3 / SAMPLE_STEP)
        final = _gauss(mix * play_s + (1 - mix) * wide_s, 0.2 / SAMPLE_STEP)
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
    step = 1.2 * crop_w / fps                     # at most one crop-width per second
    for i in range(1, n):
        if shots[i] == shots[i - 1]:
            out[i] = out[i - 1] + max(-step, min(step, out[i] - out[i - 1]))
    return np.clip(out, half, W - half), labels




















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
CLIPS_DIR = os.environ.get("CLIPS_BUTS_DIR", "/opt/clips-buts")
CLIPS_PY = os.path.join(CLIPS_DIR, ".venv", "bin", "python")


def _render_clips(video, a, b, goal_t, out, ass, o, ctx):
    """Vertical clip with the clips-buts camera, in its own process so Stop still works."""
    import signal
    import time
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "camera_runner.py")
    cmd = [CLIPS_PY, runner, CLIPS_DIR, os.path.abspath(video), f"{a:.3f}", f"{b:.3f}", f"{goal_t:.3f}",
           os.path.abspath(out), os.path.abspath(ass) if ass else "",
           "1" if o["normalize"] else "0", "1" if o["fade"] else "0"]
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            while proc.poll() is None:
                if ctx.cancelled():
                    raise ctx.JobCancelled()
                time.sleep(0.5)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        log.seek(0)
        lines = log.read().decode(errors="replace").strip().splitlines()
    for line in lines:
        if line.startswith("camera:"):
            print("[football]", line, flush=True)
    if proc.returncode:
        raise RuntimeError("football camera failed: " + " | ".join(lines[-4:]))


def run_goal_job(jid, o, ctx, resume=False):
    ctx.begin(jid)
    job_dir = os.path.join(ctx.OUT_DIR, jid)
    os.makedirs(job_dir, exist_ok=True)
    try:
        ctx.update_job(jid, status="running", step="Downloading the match...", pct=4)
        video, title, heat, _vtt = ctx.download(o["url"], jid, False)
        ctx.check_cancel()
        ctx.update_job(jid, title=title or o["url"], heatmap=bool(heat))
        saved = (ctx.get_job(jid) or {}) if resume else {}
        segs = []
        goals = saved.get("goals") or []
        done = list(saved.get("clips") or [])
        if not goals:
            segs = []
            if o["detect"] == "both":
                ctx.update_job(jid, step=f"Transcribing the commentary (Whisper {o['whisper']}); "
                                         "a full match takes a while...", pct=10)
                segs = ctx.transcribe(video, title, o["whisper"], "")
            ctx.check_cancel()
            ctx.update_job(jid, step="Listening for crowd roars...", pct=45)
            roars = find_roars(video, ctx, o["sensitivity"])
            goals, debug = find_goals(segs, roars, heat, o)
            import goal_timing
            goals, notes = goal_timing.pick(video, segs, goals, _window_rms(video, ctx), ROAR_WIN,
                                            ctx, o.get("count", 5), _keyword_events(segs))
            debug += notes
            import json as _json
            ctx.update_job(jid, events=debug[:160], goals=_json.loads(_json.dumps(goals, default=float)))
        if not goals:
            ctx.update_job(jid, status="done", pct=100,
                           step="No goal candidates passed the threshold. Expand diagnostics below; "
                                "the downloaded source was kept so you can retry without downloading again.")
            return

        import cv2
        used, clips = set(), list(done)
        have = {c.get("title") for c in done}
        for idx, g in enumerate(goals, 1):
            ctx.check_cancel()
            if f"Goal {idx} at {_fmt(g['t'])}" in have:
                continue
            pct = 50 + int(45 * (idx - 1) / len(goals))
            label = f"Goal {idx} at {_fmt(g['t'])}"
            ctx.update_job(jid, step=f"Analysing the camera work for {label}...", pct=pct)
            lead = g["t"] - g["start"] if "start" in g else o["lead"]
            tail = g["end"] - g["t"] if "end" in g else o["tail"]
            snap = (1.5, 1.5) if "start" in g else (5.0, 3.5)
            lo, hi = max(0.0, g["t"] - lead - 6.0), g["t"] + tail + 4.0
            an = analyze(video, lo, hi, ctx, ctx.BASE, use_ball=o["ball"] and not os.path.isfile(CLIPS_PY))
            a = _snap(g["t"] - lead, an["cuts"], snap[0])
            b = _snap(g["t"] + tail, an["cuts"], snap[1])
            a, b = max(an["t0"], a), min(an["t0"] + len(an["frame_shot"]) / an["fps"], b)
            if b - a < 6.0:
                a, b = max(an["t0"], g["t"] - lead), g["t"] + tail
            ass = None
            if o["goal_text"] or o["overlay"]:
                ass = os.path.join(job_dir, f"{idx:02d}_goal.ass")
                write_goal_ass(ass, g["t"] - a, "GOAL!" if o["goal_text"] else "", o["overlay"])
            filename = ctx.unique_filename(f"goal {idx} {_fmt(g['t']).replace(':', 'm')}s", idx, used)
            out_path = os.path.join(job_dir, filename)
            ctx.update_job(jid, step=f"Rendering {label}...", pct=pct + 4)
            portrait = an["W"] / an["H"] < 1.2
            debug_file = None
            if o["framing"] == "follow" and not portrait and os.path.isfile(CLIPS_PY):
                _render_clips(video, a, b, g["t"], out_path, ass, o, ctx)
            elif o["framing"] == "follow" and not portrait:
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

    # jobs whose worker died with a restart: mark them interrupted instead of "running"
    try:
        for _d in os.listdir(ctx.OUT_DIR):
            if re.fullmatch(r"[0-9a-f]{8}", _d):
                _j = ctx.get_job(_d)
                if _j and _j.get("status") in ("queued", "running"):
                    _msg = "Interrupted by a restart. Press Resume to continue." \
                        if _j.get("opts") else "Interrupted by a restart."
                    ctx.update_job(_d, status="interrupted", step=_msg)
    except Exception:
        pass

    KEEP_DAYS = 7

    def _expire_old():
        import time as _t
        now = _t.time()
        try:
            names = os.listdir(ctx.OUT_DIR)
        except OSError:
            return
        for _d in names:
            if not re.fullmatch(r"[0-9a-f]{8}", _d):
                continue
            try:
                _j = ctx.get_job(_d)
                if not _j or _j.get("expired"):
                    continue
                if not (_j.get("opts") or _j.get("url") or _j.get("goals")):
                    continue
                born = _j.get("created") or os.path.getmtime(os.path.join(ctx.OUT_DIR, _d))
                if now - born < KEEP_DAYS * 86400:
                    continue
                if _d in getattr(ctx, "running_ids", lambda: set())():
                    continue
                fields = dict(opts=None, url=None, goals=None, expired=True)
                if _j.get("status") == "interrupted":
                    fields["step"] = "Expired: saved link was removed after 7 days."
                ctx.update_job(_d, **fields)
            except Exception:
                pass

    _expire_old()

    def _expire_loop():
        import time as _t
        while True:
            _t.sleep(3600)
            _expire_old()

    threading.Thread(target=_expire_loop, daemon=True).start()

    @app.route("/api/football/jobs/<jid>/resume", methods=["POST"])
    def football_resume(jid):
        if not re.fullmatch(r"[0-9a-f]{8}", jid):
            return jsonify({"error": "Bad job id"}), 400
        j = ctx.get_job(jid)
        if not j:
            return jsonify({"error": "Job not found"}), 404
        if j.get("status") not in ("interrupted", "error"):
            return jsonify({"error": "This job is not resumable"}), 409
        if j.get("expired"):
            return jsonify({"error": "This job is older than 7 days and its saved link was removed. Start it again with Find goals."}), 410
        o = j.get("opts")
        if not o:
            o = parse_opts(request.get_json(silent=True) or {})
            if not re.match(r"^https?://", o["url"], re.I):
                return jsonify({"error": "This job was created before resume support. Paste the match URL in the box at the top, then press Resume."}), 400
            ctx.update_job(jid, opts=o)
        if ctx.running_jobs():
            return jsonify({"error": "Another job is still running; wait for it or stop it first"}), 409
        ctx.update_job(jid, status="queued", cancelled=False, step="Resuming...")
        threading.Thread(target=run_goal_job, args=(jid, o, ctx, True), daemon=True).start()
        return jsonify({"id": jid, "status": "queued"}), 202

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
               "heatmap": False, "clips": [], "kind": "football", "events": [], "opts": o,
               "url": o["url"], "created": __import__("time").time()}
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
:root{color-scheme:dark;--bg:#000;--panel:#0b0b0f;--elev:#14141a;--line:#24242d;--fg:#dcdbe1;--mut:#8a8997;--acc:#d19a52;--bad:#d97a7a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 system-ui,sans-serif;-webkit-font-smoothing:antialiased}
header{border-bottom:1px solid var(--line);padding:16px 24px}
.wrap{max-width:1180px;margin:0 auto}
.top{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap}
h1{font-size:1.3rem;margin:0;display:flex;align-items:center;gap:10px}
.chip{font-size:.75rem;color:var(--mut);background:var(--elev);border:1px solid var(--line);border-radius:99px;padding:2px 10px;font-weight:500}
.jobs{display:flex;gap:6px;align-items:center;border:1px solid var(--line);border-radius:10px;padding:6px 10px;background:var(--panel);font-size:.75rem;color:var(--mut)}
.jobs input,.jobs select{width:120px}
.urlrow{display:flex;gap:12px;margin-top:14px}
input,select{padding:9px 11px;border:1px solid var(--line);border-radius:9px;background:var(--bg);color:var(--fg);font-size:.9rem;transition:border-color .18s}
input:hover,select:hover{border-color:#3a3948}
input[type=url]{flex:1;padding:13px 14px;background:var(--panel)}
input[type=number]{width:84px}
input[type=text]{width:100%}
input[type=checkbox],input[type=radio]{accent-color:var(--acc)}
:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
::placeholder{color:#6c6b79}
button{font:inherit;cursor:pointer;transition:filter .18s,background .18s}
button:hover:not(:disabled){filter:brightness(1.12)}
button:disabled{opacity:.45;cursor:not-allowed}
#go{background:var(--acc);color:#08080b;font-weight:700;border:0;border-radius:10px;padding:0 24px}
.stop{background:none;color:var(--bad);border:1px solid var(--bad);border-radius:9px;padding:8px 14px;margin-top:12px}
main{padding:28px 24px 64px}
.grid{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);gap:24px;align-items:start}
@media(max-width:900px){.grid{grid-template-columns:1fr}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:16px;box-shadow:inset 0 1px 0 rgba(255,255,255,.035),0 12px 32px rgba(0,0,0,.6)}
.tabs{display:flex;gap:4px;padding:10px 12px 0;border-bottom:1px solid var(--line)}
.tab{background:none;border:0;border-bottom:2px solid transparent;color:var(--mut);padding:10px 14px}
.tab.on{color:var(--acc);border-color:var(--acc)}
.pane{padding:20px;display:none;gap:16px;flex-direction:column}
.pane.on{display:flex}
.row{display:flex;gap:16px;flex-wrap:wrap}
label{display:flex;flex-direction:column;gap:6px;font-size:.8rem;color:var(--mut)}
label.inl{flex-direction:row;align-items:center;gap:8px;font-size:.9rem;color:var(--fg)}
.mon{padding:20px}
.mon small{color:var(--acc);letter-spacing:.06em;font-weight:600;font-size:.7rem}
#step{font-size:1.05rem;margin:6px 0 14px}
.bar{height:8px;background:var(--elev);border-radius:5px;overflow:hidden}
.bar>div{height:100%;background:var(--acc);width:0;transition:width .4s}
.err{color:var(--bad);white-space:pre-wrap;margin-top:10px}
.mut{color:var(--mut);font-size:.8rem}
details{margin-top:14px}
pre{white-space:pre-wrap;font-size:.78rem;color:var(--mut);margin:8px 0 0;max-height:240px;overflow:auto}
h2{font-size:1.15rem;margin:36px 0 12px}
.clips{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:16px}
.clip{padding:14px}
video{width:100%;aspect-ratio:9/16;background:#000;border-radius:10px;filter:brightness(.92)}
video:hover{filter:none}
.meta{font-size:.78rem;color:var(--mut);margin:8px 0}
.txt{font-size:.82rem;max-height:6em;overflow:auto;white-space:pre-wrap;color:var(--mut)}
a.dl{display:inline-block;margin:8px 14px 0 0;color:var(--acc);font-weight:600;font-size:.85rem}
.empty{padding:40px;text-align:center;color:var(--mut);border:1px dashed var(--line);border-radius:16px}
.presets{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:14px 20px 0}
.presets button{background:var(--elev);color:var(--fg);border:1px solid var(--line);border-radius:99px;padding:6px 14px;font-size:.82rem}
details.adv{margin-top:0;border:1px solid var(--line);border-radius:10px;padding:10px 14px}
details.adv summary{cursor:pointer;color:var(--mut);font-size:.85rem}
details.adv[open] summary{margin-bottom:12px}
details.adv .row+label{margin-top:12px}
details.adv label.inl{margin-top:8px}
</style></head><body>
<header><div class="wrap">
  <div class="top">
    <h1>⚽ Football goals <span class="chip" id="state">Idle</span></h1>
    <div class="jobs">JOBS
      <select id="recent"><option value="">Recent IDs...</option></select>
      <input id="jobid" placeholder="Job ID"><button id="load" type="button" style="background:var(--elev);color:var(--fg);border:0;border-radius:7px;padding:6px 10px">Load</button>
    </div>
  </div>
  <div class="urlrow"><input id="url" type="url" placeholder="Paste a match or highlights URL..." autofocus><button id="go">Find goals</button></div>
</div></header>
<main><div class="wrap">
<div class="grid">
  <section class="card">
    <div class="presets"><span class="mut">Preset</span>
      <button type="button" data-preset="fast">Fast</button>
      <button type="button" data-preset="balanced">Balanced</button>
      <button type="button" data-preset="best">Best camera</button>
      <span class="mut" id="speed"></span></div>
    <div class="tabs"><button class="tab on" data-t="p1">Detection</button><button class="tab" data-t="p2">Framing &amp; camera</button><button class="tab" data-t="p3">Overlay &amp; polish</button></div>
    <div class="pane on" id="p1">
      <div class="row">
        <label>Goals (max)<input id="count" type="number" min="1" max="30" value="5"></label>
        <label>Build-up before the goal (sec)<input id="lead" type="number" min="4" max="40" value="14"></label>
        <label>Celebration after (sec)<input id="tail" type="number" min="3" max="30" value="9"></label>
        <label>Order<select id="order"><option value="time">As they happened</option><option value="best">Best first</option></select></label>
      </div>
      <details class="adv"><summary>Advanced detection</summary>
        <div class="row">
          <label>Sensitivity<select id="sens"><option value="strict">Strict</option><option value="normal">Normal</option><option value="loose" selected>Loose</option></select></label>
          <label>Whisper<select id="whisper"><option value="tiny">tiny (fastest)</option><option value="base">base</option><option value="small" selected>small</option></select></label>
        </div>
        <label>Detect goals from<select id="detect"><option value="both" selected>Commentary + crowd (recommended)</option><option value="crowd">Crowd only (any language)</option></select></label>
      </details>
    </div>
    <div class="pane" id="p2">
      <label>Camera style<select id="camstyle">
        <option value="best">Best: follow the ball, zoom on the shooter (slower)</option>
        <option value="fast">Fast: follow the players, zoom on the shooter</option>
        <option value="ball">Ball always: chase the ball, even in close-ups (slower)</option>
        <option value="custom" disabled>Custom (see Fine-tune)</option>
      </select></label>
      <label class="inl"><input type="radio" name="framing" value="follow" checked> Follow the action (9:16 crop)</label>
      <label class="inl"><input type="radio" name="framing" value="blur"> Blurred top and bottom (fit)</label>
      <label class="inl"><input type="radio" name="framing" value="bars"> Black bars (fit)</label>
      <details class="adv"><summary>Fine-tune</summary>
        <label class="inl"><input type="checkbox" id="pro" checked> Pro camera: frame the player when the broadcast zooms in, stop chasing the ball</label>
        <label class="inl"><input type="checkbox" id="ball"> Also detect the ball (slow; needs ultralytics and a ball model)</label>
        <label class="inl"><input type="checkbox" id="debug"> Save a camera preview picture next to each clip</label>
      </details>
    </div>
    <div class="pane" id="p3">
      <label class="inl"><input type="checkbox" id="goaltext" checked> Show “GOAL!” at the goal</label>
      <label>Extra text under it (optional)<input id="overlay" type="text" maxlength="60" placeholder="e.g. Messi 23'"></label>
      <label class="inl"><input type="checkbox" id="norm" checked> Even out loudness</label>
      <label class="inl"><input type="checkbox" id="fade" checked> Fade audio in and out</label>
      <label class="inl"><input type="checkbox" id="delsrc"> Delete the downloaded match when done (saves disk)</label>
      <p class="mut">Only use videos you own or have permission to reuse.</p>
    </div>
  </section>
  <aside class="card mon">
    <small>PIPELINE MONITOR</small>
    <div id="step">No active job</div>
    <div class="bar"><div id="fill"></div></div>
    <div class="err" id="err"></div>
    <button id="stop" class="stop" hidden>■ Stop job</button>
    <button id="resume" class="stop" hidden>▶ Resume job</button>
    <details id="evbox" hidden><summary class="mut">Everything it detected (GOAL marks the ones it cut)</summary><pre id="events"></pre></details>
  </aside>
</div>
<h2>Generated goal clips</h2>
<div class="empty" id="empty">No clips yet. Paste a match link above and click Find goals, or load a saved Job ID.</div>
<div class="clips" id="clips"></div>
</div></main>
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
document.querySelectorAll('.tab').forEach(t => t.onclick = () => {
  document.querySelectorAll('.tab,.pane').forEach(x => x.classList.remove('on'));
  t.classList.add('on'); $(t.dataset.t).classList.add('on');
});
let timer = null, jobId = null, shown = 0;
function recent(add){
  let ids = [];
  try{ ids = JSON.parse(localStorage.getItem('fbJobs') || '[]'); if(add){ ids = [add].concat(ids.filter(i => i !== add)).slice(0, 12); localStorage.setItem('fbJobs', JSON.stringify(ids)); } }catch(e){}
  $('recent').replaceChildren(el('option', {value:'', text:'Recent IDs...'}), ...ids.map(i => el('option', {value:i, text:i})));
}
recent();
$('recent').onchange = () => { if($('recent').value) $('jobid').value = $('recent').value; };
function finish(){ clearInterval(timer); $('resume').hidden = true; $('go').disabled = false; $('stop').hidden = true; $('stop').disabled = false; $('stop').textContent = '■ Stop job'; }
function begin(id){
  clearInterval(timer); jobId = id; shown = 0; recent(id);
  $('clips').textContent = ''; $('err').textContent = ''; $('events').textContent = ''; $('evbox').hidden = true; $('empty').hidden = false;
  $('state').textContent = 'Running'; $('stop').hidden = false; $('fill').style.width = '0';
  timer = setInterval(poll, 1500); poll();
}
async function poll(){
  const r = await fetch('/api/jobs/' + jobId);
  if(!r.ok){ finish(); $('state').textContent = 'Idle'; $('step').textContent = 'Job not found'; return; }
  const j = await r.json();
  $('step').textContent = (j.title ? j.title + ' - ' : '') + j.step;
  $('fill').style.width = j.pct + '%';
  if(j.url && !$('url').value) $('url').value = j.url;
  $('err').textContent = j.status === 'error' && !j.cancelled ? (j.step || '') : '';
  if(j.events && j.events.length){ $('evbox').hidden = false; $('events').textContent = j.events.join('\n'); }
  while(shown < j.clips.length){
    const c = j.clips[shown++];
    $('empty').hidden = true;
    const d = el('div', {class:'card clip'});
    d.append(el('video', {controls:'', preload:'metadata', src:c.url}));
    d.append(el('div', {class:'meta', text:c.title + ' | ' + c.start + 's-' + c.end + 's | score ' + c.score}));
    d.append(el('div', {class:'txt', text:c.reason + (c.text ? '\n\n' + c.text : '')}));
    d.append(el('a', {class:'dl', href:c.url, download:'', text:'Download MP4'}));
    if(c.debug) d.append(el('a', {class:'dl', href:c.debug, target:'_blank', text:'Camera preview'}));
    $('clips').append(d);
  }
  if(j.status === 'done' || j.status === 'error' || j.status === 'interrupted'){
    finish();
    $('state').textContent = j.status === 'done' ? 'Done' : (j.status === 'interrupted' ? 'Interrupted' : 'Error');
    $('resume').hidden = j.expired || !(j.status === 'interrupted' || (j.status === 'error' && j.cancelled));
  }
}
$('load').onclick = () => { const v = $('jobid').value.trim(); if(v) begin(v); };
$('go').onclick = async () => {
  $('go').disabled = true; $('state').textContent = 'Starting'; $('step').textContent = 'Starting...';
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
  if(!r.ok){ $('state').textContent = 'Idle'; $('step').textContent = 'Could not start'; $('err').textContent = j.error; $('go').disabled = false; return; }
  begin(j.id);
};
$('stop').onclick = async () => {
  if(!jobId || !confirm('Stop this job? Clips that are already finished are kept.')) return;
  $('stop').disabled = true; $('stop').textContent = 'Stopping...';
  await fetch('/api/jobs/' + jobId + '/cancel', {method:'POST'});
};
$('resume').onclick = async () => {
  if(!jobId) return;
  $('resume').disabled = true;
  const body = {
    url: $('url').value, count: +$('count').value, detect: $('detect').value, sensitivity: $('sens').value,
    whisper: $('whisper').value, lead: +$('lead').value, tail: +$('tail').value, order: $('order').value,
    framing: document.querySelector('input[name=framing]:checked').value, ball: $('ball').checked,
    pro_camera: $('pro').checked, debug: $('debug').checked,
    goal_text: $('goaltext').checked, overlay: $('overlay').value, normalize: $('norm').checked,
    fade: $('fade').checked, delete_source: $('delsrc').checked
  };
  const r = await fetch('/api/football/jobs/' + jobId + '/resume', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const j = await r.json();
  $('resume').disabled = false;
  if(!r.ok){ $('err').textContent = j.error || 'Could not resume'; return; }
  begin(jobId);
};
(function(){
  var IDS = ['count','sens','whisper','detect','lead','tail','order','pro','ball','debug','goaltext','overlay','norm','fade','delsrc'];
  var KEY = 'fbOpts';
  function put(id, v){ var e = $(id); if(!e) return; if(e.type === 'checkbox') e.checked = !!v; else e.value = v; }
  function save(){
    var o = {};
    IDS.forEach(function(i){ var e = $(i); if(e) o[i] = e.type === 'checkbox' ? e.checked : e.value; });
    var f = document.querySelector('input[name=framing]:checked'); if(f) o.framing = f.value;
    try{ localStorage.setItem(KEY, JSON.stringify(o)); }catch(x){}
  }
  function restore(){
    var o = {};
    try{ o = JSON.parse(localStorage.getItem(KEY) || '{}') || {}; }catch(x){}
    IDS.forEach(function(i){ if(i in o) put(i, o[i]); });
    if(o.framing){ var r = document.querySelector('input[name=framing][value="' + o.framing + '"]'); if(r) r.checked = true; }
  }
  function syncStyle(){
    var b = $('ball').checked, p = $('pro').checked;
    $('camstyle').value = (b && p) ? 'best' : ((!b && p) ? 'fast' : ((b && !p) ? 'ball' : 'custom'));
  }
  function speed(){
    var heavy = [], s = 0;
    if($('detect').value === 'both'){
      var w = $('whisper').value;
      s += w === 'small' ? 4 : (w === 'base' ? 2 : 1);
      if(w === 'small') heavy.push('Whisper small');
    }
    if($('ball').checked){ s += 4; heavy.push('the ball detector'); }
    if($('debug').checked) s += 1;
    var lvl = s <= 3 ? 'Fast' : (s <= 6 ? 'Medium' : 'Slow');
    $('speed').textContent = 'Speed: ' + lvl + (heavy.length ? ' (' + heavy.join(' and ') + ' take the most time)' : '');
  }
  var PRESETS = {
    fast: {detect:'crowd', whisper:'tiny', lead:12, tail:8, ball:false, pro:true},
    balanced: {detect:'both', whisper:'base', lead:14, tail:9, ball:false, pro:true},
    best: {detect:'both', whisper:'small', lead:16, tail:10, ball:true, pro:true}
  };
  var CAM = {best:[true, true], fast:[false, true], ball:[true, false]};
  document.querySelectorAll('[data-preset]').forEach(function(b){
    b.onclick = function(){
      var p = PRESETS[b.getAttribute('data-preset')];
      Object.keys(p).forEach(function(k){ put(k, p[k]); });
      var r = document.querySelector('input[name=framing][value=follow]'); if(r) r.checked = true;
      syncStyle(); speed(); save();
    };
  });
  $('camstyle').addEventListener('change', function(){
    var c = CAM[this.value];
    if(c){ $('ball').checked = c[0]; $('pro').checked = c[1]; }
  });
  var card = document.querySelector('section.card');
  ['change', 'input'].forEach(function(ev){
    card.addEventListener(ev, function(){ syncStyle(); speed(); save(); });
  });
  restore(); syncStyle(); speed();
})();
</script></body></html>
"""
