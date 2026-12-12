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

OUT_W, OUT_H = 1080, 1920
ROAR_WIN = 0.5          # seconds per loudness window
ROAR_MIN_DB = 6.0       # dB above the local median that counts as a roar
REPLAY_WINDOW = 75.0    # events closer than this are one goal (the rest are replays)
SAMPLE_STEP = 0.2       # seconds between tracking samples
BALL_STEP = 0.4         # seconds between ball-detector samples (it is slow)
CUT_DIFF = 18.0         # mean gray-level change between frames that marks a shot change
GREEN_MIN = 0.30        # share of green pixels that makes a frame "play"

# ---------------------------------------------------------------- goal words
_POS = [
    (re.compile(r"\bg+o{2,}a*l+s?\b"), 3.0, "gooal"),
    (re.compile(r"\bgoals?!"), 3.0, "goal!"),
    (re.compile(r"\bgoal\b(?!\s*(?:kick|line|keeper|difference|mouth|area|post|side))"), 1.5, "goal"),
    (re.compile(r"\bgol(?:azo)?\b|\bgolo\b"), 3.0, "gol"),
    (re.compile("هدف|جول"), 3.0, "goal (ar)"),
    (re.compile(r"\bback of the net\b|\bfinds? the net\b|\bin the net\b"), 3.0, "net"),
    (re.compile(r"\b(?:he|she|they) scores?\b|\bscores!|\bscored\b"), 2.5, "scores"),
    (re.compile(r"\bit'?s in\b"), 2.0, "it's in"),
    (re.compile(r"\bequali[sz]er\b|\bopener\b|\bbrace\b|\bhat[- ]?trick\b"), 1.5, "milestone"),
    (re.compile(r"\bwhat a (?:goal|strike|finish|hit|shot|volley|header)\b"), 1.5, "what a ..."),
    (re.compile(r"\b(?:top|bottom|far|near) corner\b"), 1.0, "corner"),
    (re.compile(r"\bunbelievable\b|\bincredible\b|\bsensational\b|\bmagnificent\b|\bscreamer\b"), 1.0, "superlative"),
]
_NEG = [
    (re.compile(r"\bsav(?:e|ed|es|ing)\b"), 3.0),
    (re.compile(r"\bwide\b|\bover the bar\b|\bhits? the (?:post|bar|woodwork)\b|\boff the (?:post|bar)\b"
                r"|\bcrossbar\b|\bwoodwork\b|\bgoal kick\b"), 3.0),
    (re.compile(r"\boffside\b|\bdisallowed\b|\bno goal\b|\bvar\b|\bchalked off\b|\bruled out\b"), 3.0),
    (re.compile(r"\bnearly\b|\balmost\b|\bso close\b|\bcould have\b|\bmiss(?:ed|es)?\b|\bdenied\b"), 2.0),
]


def _even(v):
    return int(v) // 2 * 2


def _fmt(t):
    m, s = divmod(int(max(0, t)), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _keyword_events(segs):
    """Goal calls in the commentary: [{"t", "score", "label"}], strongest first within 8 s."""
    toks = []
    for seg in segs:
        for w in seg.get("words") or []:
            if w.get("s") is None:
                continue
            t = str(w.get("w") or "").strip().lower().replace("\u2019", "'")
            if t:
                toks.append((t, float(w["s"])))
    if not toks:
        return []
    text = " ".join(t for t, _ in toks)
    offs, pos = [], 0
    for t, _ in toks:
        offs.append(pos)
        pos += len(t) + 1

    def at(ch):
        return toks[max(0, bisect.bisect_right(offs, ch) - 1)][1]

    pos_hits = sorted((at(m.start()), wt, label)
                      for rx, wt, label in _POS for m in rx.finditer(text))
    neg_hits = sorted((at(m.start()), wt) for rx, wt in _NEG for m in rx.finditer(text))
    scored = []
    for i, (t, wt, label) in enumerate(pos_hits):
        near = sum(w2 for j, (t2, w2, _l) in enumerate(pos_hits) if j != i and abs(t2 - t) <= 6.0)
        neg = sum(w2 for t2, w2 in neg_hits if abs(t2 - t) <= 6.0)
        sc = wt + min(3.0, 0.5 * near) - neg
        if sc > 0:
            scored.append({"t": t, "score": sc, "label": label})
    scored.sort(key=lambda e: -e["score"])
    kept = []
    for e in scored:
        if all(abs(e["t"] - k["t"]) > 8.0 for k in kept):
            kept.append(e)
    return sorted(kept, key=lambda e: e["t"])


# ---------------------------------------------------------------- crowd roar
def _read_audio(video, ctx):
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", video, "-vn", "-ac", "1", "-ar", "4000", "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    buf = bytearray()
    try:
        while True:
            chunk = proc.stdout.read(1 << 20)
            if not chunk:
                break
            buf += chunk
            if ctx.cancelled():
                proc.kill()
                raise ctx.JobCancelled()
    finally:
        proc.stdout.close()
        proc.wait()
    return np.frombuffer(bytes(buf[: len(buf) // 2 * 2]), dtype=np.int16)


def find_roars(video, ctx):
    """Crowd roars: [{"t", "db"}] where db = loudness above the local (90 s) median."""
    x = _read_audio(video, ctx).astype(np.float32)
    win = int(4000 * ROAR_WIN)
    n = len(x) // win
    if n < 10:
        return []
    rms = np.sqrt((x[: n * win].reshape(n, win) ** 2).mean(axis=1)) + 1.0
    db = 20.0 * np.log10(rms)
    k = int(90 / ROAR_WIN) | 1
    padded = np.pad(db, k // 2, mode="edge")
    base = np.median(np.lib.stride_tricks.sliding_window_view(padded, k), axis=1)
    excess = np.convolve(db - base, np.ones(6) / 6.0, mode="same")
    roars, sep = [], int(20 / ROAR_WIN)
    for i in np.argsort(-excess):
        if excess[i] < ROAR_MIN_DB:
            break
        if all(abs(int(i) - int(r["i"])) > sep for r in roars):
            roars.append({"i": int(i), "t": float(i) * ROAR_WIN + ROAR_WIN / 2, "db": float(excess[i])})
    return sorted(roars, key=lambda r: r["t"])


# ---------------------------------------------------------------- goal list
def _heat_bonus(heat, t):
    for h in heat or []:
        if h.get("start_time", 0) <= t <= h.get("end_time", 0):
            return 2.5 * max(0.0, float(h.get("value", 0)) - 0.4) / 0.6
    return 0.0


def find_goals(segs, roars, heat, opts):
    """Goals, best first, plus one debug line per detected event."""
    thr = {"strict": 5.0, "normal": 3.5, "loose": 2.0}[opts["sensitivity"]]
    events, used = [], set()
    if opts["detect"] == "both":
        for kw in _keyword_events(segs):
            best = None
            for ri, r in enumerate(roars):
                if kw["t"] - 3.0 <= r["t"] <= kw["t"] + 9.0 and (best is None or r["db"] > roars[best]["db"]):
                    best = ri
            db = roars[best]["db"] if best is not None else 0.0
            if best is not None:
                used.add(best)
            events.append({"t": kw["t"], "kw": kw["label"], "roar": db,
                           "score": kw["score"] + 0.35 * min(db, 14.0) + _heat_bonus(heat, kw["t"])})
        for ri, r in enumerate(roars):
            if ri not in used:
                events.append({"t": r["t"] - 1.5, "kw": "", "roar": r["db"],
                               "score": 0.30 * min(r["db"], 14.0) - 0.5 + _heat_bonus(heat, r["t"])})
    else:
        for r in roars:
            events.append({"t": r["t"] - 1.5, "kw": "", "roar": r["db"],
                           "score": 0.5 * min(r["db"], 14.0) + _heat_bonus(heat, r["t"])})
    events.sort(key=lambda e: e["t"])
    clusters, cur = [], []
    for e in events:
        if cur and e["t"] - cur[-1]["t"] > REPLAY_WINDOW:
            clusters.append(cur)
            cur = []
        cur.append(e)
    if cur:
        clusters.append(cur)
    goals = []
    for cl in clusters:
        top = max(e["score"] for e in cl)
        first = next(e for e in cl if e["score"] >= 0.6 * top)       # the live moment, not the replay
        goals.append(dict(first, replays=len(cl) - 1))
    goals = [g for g in goals if g["score"] >= thr]
    goals.sort(key=lambda g: -g["score"])
    goals = goals[: opts["count"]]
    if opts["order"] == "time":
        goals.sort(key=lambda g: g["t"])
    chosen = {id(g) for g in goals}
    debug = []
    for e in events:
        tag = "GOAL " if any(abs(e["t"] - g["t"]) < 0.01 for g in goals) else "     "
        debug.append(f"{tag}{_fmt(e['t'])}  score {e['score']:.1f}  "
                     f"commentary: {e['kw'] or '-'}  crowd: +{e['roar']:.1f} dB")
    return goals, debug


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
    import cv2
    small = cv2.resize(frame, (small_w, small_h), interpolation=cv2.INTER_AREA)
    green = cv2.inRange(cv2.cvtColor(small, cv2.COLOR_BGR2HSV), (35, 40, 40), (90, 255, 255))
    gr = float(np.count_nonzero(green)) / green.size
    s = {"t": t, "shot": shot, "green": gr, "cx": None, "ball": None}
    if gr >= GREEN_MIN:                                         # play: follow the players
        pitch = cv2.morphologyEx(green, cv2.MORPH_CLOSE, np.ones((31, 31), np.uint8))
        fg = cv2.morphologyEx(cv2.bitwise_and(pitch, cv2.bitwise_not(green)),
                              cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        cols = np.count_nonzero(fg, axis=0)
        total = int(cols.sum())
        if total >= 25:
            median = float(np.searchsorted(np.cumsum(cols) / total, 0.5))
            mode = float(np.argmax(np.convolve(cols, np.ones(41) / 41.0, mode="same")))
            s["cx"] = (0.5 * median + 0.5 * mode) * back
    elif face_fn is not None:                                   # close-up: follow the faces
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
                if ball_fn is not None and s["green"] >= GREEN_MIN and t >= next_b - 1e-6:
                    b = ball_fn(frame)
                    s["ball"] = (b[0], b[1]) if b else None
                    next_b = t + BALL_STEP
                samples.append(s)
                next_s = t + SAMPLE_STEP
    finally:
        cap.release()
        close()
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


def build_track(an, a, b):
    """Crop-centre x (source px) for every output frame in [a, b), smoothed shot by shot."""
    W, H, fps = an["W"], an["H"], an["fps"]
    half = (OUT_W * H / OUT_H) / 2.0
    n = max(1, int(round((b - a) * fps)))
    by_shot = {}
    for s in an["samples"]:
        by_shot.setdefault(s["shot"], []).append(s)
    series = {}
    for sh, ss in by_shot.items():
        ts = np.array([s["t"] for s in ss])
        cl = np.array([np.nan if s["cx"] is None else s["cx"] for s in ss], dtype=float)
        ball = np.array([np.nan if s["ball"] is None else s["ball"][0] for s in ss], dtype=float)
        ok = ~np.isnan(cl)
        cl = np.interp(ts, ts[ok], cl[ok]) if ok.any() else np.full(len(ts), W / 2.0)
        bok = ~np.isnan(ball)
        if bok.any():                       # gate stray detections, then blend with the players
            bok &= np.abs(ball - cl) < 0.45 * W
        target = cl.copy()
        if bok.any():
            target = np.where(bok, 0.7 * np.where(bok, ball, 0.0) + 0.3 * cl, cl)
        series[sh] = (ts, _gauss(_medfilt(target, 5), 0.55 / SAMPLE_STEP))
    out = np.empty(n)
    shots = np.empty(n, dtype=int)
    for i in range(n):
        t = a + i / fps
        k = int(min(max(round((t - an["t0"]) * fps), 0), len(an["frame_shot"]) - 1))
        sh = an["frame_shot"][k]
        shots[i] = sh
        ts, xs = series.get(sh) or next(iter(series.values()))
        out[i] = np.interp(t, ts, xs)
    step = (OUT_W * H / OUT_H) / fps        # at most one crop-width per second
    for i in range(1, n):
        if shots[i] == shots[i - 1]:
            out[i] = out[i - 1] + max(-step, min(step, out[i] - out[i - 1]))
    return np.clip(out, half, W - half)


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
    open(path, "w", encoding="utf-8").write(
        head + f"Dialogue: 1,{_ass_time(start)},{_ass_time(start + 3.2)},Goal,,0,0,0,,"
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
        roars = find_roars(video, ctx)
        goals, debug = find_goals(segs, roars, heat, o)
        ctx.update_job(jid, events=debug[:80])
        if not goals:
            if o["delete_source"]:
                ctx.remove_sources(jid)
            ctx.update_job(jid, status="done", pct=100,
                           step="No goals found. Try Sensitivity: loose, or Detect from: crowd only "
                                "(see the list of everything it detected).")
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
            if o["framing"] == "follow" and not portrait:
                cx = build_track(an, a, b)
                render_follow(video, a, b, out_path, ass, an, cx, o, ctx)
            else:
                ro = dict(o, frame="bars" if o["framing"] == "bars" else "blur", crop_x=50.0)
                ctx.render_clip(video, a, b, out_path, ass, ro, track_expr=None)
            if ass:
                try:
                    os.remove(ass)
                except OSError:
                    pass
            why = (f"Commentary: {g['kw']}" if g["kw"] else "Crowd roar only") + \
                  f" | crowd +{g['roar']:.1f} dB | score {g['score']:.1f}" + \
                  (f" | {g['replays']} replay(s) skipped" if g["replays"] else "")
            near = " ".join(s["text"] for s in segs if g["t"] - 8 <= s.get("start", -99) <= g["t"] + 8)
            clips.append({"file": filename, "url": f"/files/{jid}/{filename}", "start": round(a, 2),
                          "end": round(b, 2), "score": f"{g['score']:.1f}", "title": label,
                          "reason": why, "text": near[:400]})
            ctx.update_job(jid, clips=list(clips))
        if o["delete_source"]:
            ctx.remove_sources(jid)
        ctx.update_job(jid, status="done", pct=100, step=f"Done: {len(clips)} goal clip(s)", clips=clips)
    except ctx.JobCancelled:
        if o["delete_source"]:
            ctx.remove_sources(jid)
        kept = (ctx.get_job(jid) or {}).get("clips") or []
        keep = {c.get("file") for c in kept}
        for name in os.listdir(job_dir):
            if name.endswith((".mp4", ".ass")) and name not in keep:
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
        "sensitivity": _choice(p.get("sensitivity"), ("strict", "normal", "loose"), "normal"),
        "whisper": _choice(p.get("whisper"), ("tiny", "base", "small"), "base"),
        "lead": _num(p.get("lead"), 4, 40, 14.0),
        "tail": _num(p.get("tail"), 3, 30, 9.0),
        "order": _choice(p.get("order"), ("time", "best"), "time"),
        "framing": _choice(p.get("framing"), ("follow", "blur", "bars"), "follow"),
        "ball": bool(p.get("ball", False)),
        "goal_text": bool(p.get("goal_text", True)),
        "overlay": str(p.get("overlay") or "").strip()[:60],
        "normalize": bool(p.get("normalize", True)),
        "fade": bool(p.get("fade", True)),
        "delete_source": bool(p.get("delete_source", True)),
    }


def register(app, ctx):
    from flask import Response, jsonify, request

    @app.route("/football")
    def football_page():
        return Response(PAGE, mimetype="text/html; charset=utf-8")

    @app.route("/api/football/jobs", methods=["POST"])
    def football_create():
        o = parse_opts(request.get_json(silent=True) or {})
        if not re.match(r"^https?://", o["url"], re.I):
            return jsonify({"error": "A valid http(s) video URL is required"}), 400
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
      <select id="detect"><option value="both">Commentary + crowd</option><option value="crowd">Crowd only (any language)</option></select></label>
    <label>Sensitivity
      <select id="sens"><option value="strict">Strict</option><option value="normal" selected>Normal</option><option value="loose">Loose</option></select></label>
    <label>Whisper
      <select id="whisper"><option value="tiny">tiny (fastest)</option><option value="base" selected>base</option><option value="small">small</option></select></label>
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
    <div class="row"><label><input type="checkbox" id="ball"> Also detect the ball (slow; needs ultralytics and models/yolov8s.pt)</label></div>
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
      <label><input type="checkbox" id="delsrc" checked> Delete the downloaded match when done (saves disk)</label>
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
