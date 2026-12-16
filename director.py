"""Camera director for talk and interview footage.

Works like a live-cut operator:
  * a shot with one person      -> 9:16 crop on that person
  * a two-person shot, one talks -> hard cut to the talker, timed to the first word
  * both talk, or the exchange is too fast to follow with cuts
                                 -> both people stacked top and bottom, the empty
                                    space between them removed
  * a shot with no face (a tweet, a graphic) -> whole picture, blurred 9:16 fit

Who talks WHEN comes from the word timestamps (so the cut lands on the first word).
Who talks (which face) comes from mouth motion integrated over the whole stretch of
speech, which is far steadier than judging frame by frame.
"""
import os
import subprocess

import numpy as np

OUT_W, OUT_H = 1080, 1920
SAMPLE_STEP = 0.12      # seconds between analysed frames
CUT_DIFF = 18.0         # mean gray-level change between frames that marks a shot change
SMALL_W = 640           # width faces are detected at
PRE_ROLL = 0.15         # cut to the speaker this long before the first word
MIN_HOLD = 1.2          # never keep a layout shorter than this
FAST_SHORT = 2.5        # intervals shorter than this count as "fast back and forth"
FAST_TURNS = 3          # this many in a row -> show both people instead of cutting
SLOT_GAP = 0.10         # faces closer than this fraction of the width are one person
MOUTH_MIN = 0.8         # below this lip movement is not treated as talking
MOUTH_RATIO = 1.4       # the talker must out-move the other person by this factor
MAX_SEGMENTS = 40


def should_stop():
    """The app replaces this so a Stop press interrupts the analysis and the render."""
    return False


def _even(v):
    return int(v) // 2 * 2


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ---------------------------------------------------------------- face detection
def _make_detector(base):
    """Return (detect(small_bgr, t_ms) -> [(x, y, w, h)], close, backend_name)."""
    import cv2
    model = os.path.join(base, "models", "face_detector.tflite")
    if os.path.isfile(model):
        try:
            import mediapipe as mp
            options = mp.tasks.vision.FaceDetectorOptions(
                base_options=mp.tasks.BaseOptions(model_asset_path=model),
                running_mode=mp.tasks.vision.RunningMode.VIDEO,
                min_detection_confidence=0.5,
                min_suppression_threshold=0.35)
            det = mp.tasks.vision.FaceDetector.create_from_options(options)

            def detect(small, t_ms):
                rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
                res = det.detect_for_video(
                    mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), int(t_ms))
                out = []
                for d in res.detections or []:
                    bb = d.bounding_box
                    if bb is None or bb.width < 20 or bb.height < 20:
                        continue
                    out.append((float(bb.origin_x), float(bb.origin_y),
                                float(bb.width), float(bb.height)))
                return out
            return detect, det.close, "mediapipe"
        except Exception as e:  # noqa: BLE001
            print(f"[director] mediapipe unavailable ({e}); using OpenCV Haar", flush=True)

    candidates = [os.path.join(base, "models", "haarcascade_frontalface_default.xml")]
    if hasattr(cv2, "data"):
        candidates.append(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    cascade = None
    for path in candidates:
        if os.path.isfile(path):
            cascade = cv2.CascadeClassifier(path)
            if not cascade.empty():
                break
            cascade = None
    if cascade is None:
        raise RuntimeError("no face detector available: put face_detector.tflite "
                           "(MediaPipe) in the models folder")

    def detect(small, t_ms):
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5,
                                         minSize=(28, 28))
        return [(float(x), float(y), float(w), float(h)) for x, y, w, h in faces]
    return detect, (lambda: None), "haar"


def _mouth(gray, prev, face):
    """Lip/jaw movement between two frames; head motion (seen in the forehead) is subtracted."""
    if prev is None or prev.shape != gray.shape:
        return 0.0
    x, y, w, h = face
    gh, gw = gray.shape

    def region_change(y0, y1):
        xa, xb = max(0, int(x + w * 0.18)), min(gw, int(x + w * 0.82))
        ya, yb = max(0, int(y + h * y0)), min(gh, int(y + h * y1))
        if xb - xa < 2 or yb - ya < 2:
            return 0.0
        d = gray[ya:yb, xa:xb].astype(np.float32) - prev[ya:yb, xa:xb].astype(np.float32)
        return float(np.mean(np.abs(d)))

    return max(0.0, region_change(0.55, 1.0) - 0.6 * region_change(0.10, 0.45))


# ---------------------------------------------------------------- video analysis
def _analyze(video, a, b, base):
    """Walk the clip once: shot changes (every frame) + faces and lip motion (every 0.12 s)."""
    import cv2
    cap = cv2.VideoCapture(video)
    if not cap.isOpened():
        return None
    W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    if W <= 0 or H <= 0 or W / H < 1.2:
        cap.release()
        return None                      # already portrait: nothing to reframe
    dur = b - a
    cap.set(cv2.CAP_PROP_POS_MSEC, a * 1000.0)
    start_frame = cap.get(cv2.CAP_PROP_POS_FRAMES) or 0.0
    small_h = max(2, int(H * SMALL_W / W))
    back = W / SMALL_W
    detect, close, backend = _make_detector(base)

    samples, cuts = [], []
    prev_tiny = prev_gray = None
    next_sample, shot, last_ms, n = 0.0, 0, -1, 0
    force = True
    try:
        while True:
            if should_stop():
                raise RuntimeError("cancelled")
            ok, frame = cap.read()
            if not ok:
                break
            t = (start_frame + n) / fps - a
            n += 1
            if t > dur + 1e-6:
                break
            if t < -1e-6:
                continue
            tiny = cv2.cvtColor(cv2.resize(frame, (96, 54), interpolation=cv2.INTER_AREA),
                                cv2.COLOR_BGR2GRAY).astype(np.float32)
            if prev_tiny is not None and float(np.mean(np.abs(tiny - prev_tiny))) > CUT_DIFF:
                shot += 1
                cuts.append(max(0.0, t))
                prev_gray = None
                force = True
            prev_tiny = tiny
            if t + 1e-6 >= next_sample or force:
                small = cv2.resize(frame, (SMALL_W, small_h), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                last_ms = max(last_ms + 1, int(round(max(0.0, t) * 1000)))
                faces = []
                for (x, y, w, h) in detect(small, last_ms):
                    faces.append((x * back, y * back, w * back, h * back,
                                  _mouth(gray, prev_gray, (x, y, w, h))))
                samples.append({"t": max(0.0, t), "shot": shot, "faces": faces})
                prev_gray = gray
                next_sample = t + SAMPLE_STEP
                force = False
    finally:
        cap.release()
        close()
    return {"W": W, "H": H, "dur": dur, "samples": samples, "cuts": cuts, "backend": backend}


# ---------------------------------------------------------------- who is where
def _slots(samples, W, cw):
    """Cluster the faces seen in one shot into at most two people, left to right."""
    pts = sorted(((f[0] + f[2] / 2, f) for s in samples for f in s["faces"]),
                 key=lambda p: p[0])
    if not pts:
        return []
    clusters, cur = [], [pts[0]]
    for p in pts[1:]:
        if p[0] - cur[-1][0] > SLOT_GAP * W:
            clusters.append(cur)
            cur = []
        cur.append(p)
    clusters.append(cur)
    slots = []
    for c in clusters:
        faces = [p[1] for p in c]
        presence = len(faces) / max(1, len(samples))
        if presence < 0.25 and len(faces) < 3:
            continue
        slots.append({"cx": float(np.median([p[0] for p in c])),
                      "cy": float(np.median([f[1] + f[3] / 2 for f in faces])),
                      "area": float(np.mean([f[2] * f[3] for f in faces])),
                      "presence": presence})
    slots.sort(key=lambda s: -(s["presence"] * s["area"]))
    slots = sorted(slots[:2], key=lambda s: s["cx"])
    if len(slots) == 2 and abs(slots[0]["cx"] - slots[1]["cx"]) < 0.6 * cw:
        mid = (slots[0]["cx"] + slots[1]["cx"]) / 2     # both fit one 9:16 crop
        return [{"cx": mid, "cy": (slots[0]["cy"] + slots[1]["cy"]) / 2,
                 "area": slots[0]["area"], "presence": 1.0}]
    return slots


def _speech_runs(words, a, dur):
    """Stretches of speech (clip time): split at sentence ends and at pauses."""
    runs, cur = [], None
    for w in sorted(words, key=lambda w: w["s"]):
        s, e = max(0.0, w["s"] - a), min(dur, w["e"] - a)
        if e <= 0 or s >= dur or e <= s:
            continue
        if cur and s - cur[1] < 0.45:
            cur[1] = max(cur[1], e)
        else:
            if cur:
                runs.append(tuple(cur))
            cur = [s, e]
        if str(w["w"]).strip()[-1:] in ".?!":
            runs.append(tuple(cur))
            cur = None
    if cur:
        runs.append(tuple(cur))
    return [(s, e) for s, e in runs if e - s >= 0.25]


def _who(slots, samples, t0, t1, W):
    """Slot index of whoever talks in [t0, t1], or "both"."""
    if len(slots) == 1:
        return 0
    if any("asd" in s for s in samples):
        talk, seen = [0] * len(slots), [0] * len(slots)
        for s in samples:
            if t0 - 0.1 <= s["t"] <= t1:
                for f in s.get("asd", []):
                    k = min(range(len(slots)), key=lambda i: abs(slots[i]["cx"] - f["cx"]))
                    if abs(slots[k]["cx"] - f["cx"]) <= SLOT_GAP * W:
                        seen[k] += 1
                        talk[k] += f["score"] > 0
        frac = [talk[k] / seen[k] if seen[k] else 0.0 for k in range(len(slots))]
        hi, lo = max(frac), min(frac)
        return frac.index(hi) if hi >= 0.3 and hi >= 2 * lo else "both"
    acc, cnt = [0.0] * len(slots), [0] * len(slots)
    for s in samples:
        if t0 - 0.1 <= s["t"] <= t1:
            for f in s["faces"]:
                c = f[0] + f[2] / 2
                k = min(range(len(slots)), key=lambda i: abs(slots[i]["cx"] - c))
                if abs(slots[k]["cx"] - c) <= SLOT_GAP * W:
                    acc[k] += f[4]
                    cnt[k] += 1
    m = [acc[k] / cnt[k] if cnt[k] else 0.0 for k in range(len(slots))]
    hi, lo = max(m), min(m)
    if hi >= MOUTH_MIN and hi >= MOUTH_RATIO * lo:
        return m.index(hi)
    return "both"


def _smooth(ivs):
    """No flicker: fast back-and-forth becomes one 'both' interval; tiny holds are absorbed."""
    out, i = [], 0
    while i < len(ivs):
        j = i
        while j < len(ivs) and ivs[j]["t1"] - ivs[j]["t0"] < FAST_SHORT:
            j += 1
        if j - i >= FAST_TURNS:
            out.append(dict(ivs[i], t1=ivs[j - 1]["t1"], lay=("both",)))
            i = j
        else:
            out.append(ivs[i])
            i += 1
    changed = True
    while changed and len(out) > 1:
        changed = False
        for k, iv in enumerate(out):
            if iv["t1"] - iv["t0"] < MIN_HOLD:
                if k > 0:
                    out[k - 1] = dict(out[k - 1], t1=iv["t1"])
                else:
                    out[1] = dict(out[1], t0=iv["t0"])
                del out[k]
                changed = True
                break
    merged = []
    for iv in out:
        if merged and merged[-1]["lay"] == iv["lay"]:
            merged[-1] = dict(merged[-1], t1=iv["t1"])
        else:
            merged.append(iv)
    return merged


def _plan_shot(ts, te, slots, samples, runs, W):
    if not slots:
        return [{"t0": ts, "t1": te, "lay": ("fit",), "slots": slots}]
    if len(slots) == 1:
        return [{"t0": ts, "t1": te, "lay": ("single", 0), "slots": slots}]
    if any(s.get("asd") for s in samples):
        starts, cand, since, n = [], None, ts, 0
        for s in samples:
            on = set()
            for f in s.get("asd", []):
                k = min(range(len(slots)), key=lambda i: abs(slots[i]["cx"] - f["cx"]))
                if f["score"] > 0 and abs(slots[k]["cx"] - f["cx"]) <= SLOT_GAP * W:
                    on.add(k)
            if not on:              # silence: stay on the current layout
                cand, n = None, 0
                continue
            lay = ("both",) if len(on) > 1 else ("single", on.pop())
            if lay != cand:
                cand, since, n = lay, s["t"], 0
            n += 1
            if n >= 3 and (not starts or starts[-1][1] != lay):   # about 0.36 s
                t0 = max(starts[-1][0] + 0.05, since - PRE_ROLL) if starts else ts
                starts.append((min(te - 0.02, t0), lay))
        starts = starts or [(ts, ("both",))]
        ends = [t for t, _ in starts[1:]] + [te]
        return _smooth([{"t0": t0, "t1": t1, "lay": l, "slots": slots}
                        for (t0, l), t1 in zip(starts, ends)])
    picks = []
    for r0, r1 in runs:
        if r1 <= ts or r0 >= te:
            continue
        r0, r1 = max(r0, ts), min(r1, te)
        picks.append((r0, r1, _who(slots, samples, r0, r1, W)))
    if not picks:
        return [{"t0": ts, "t1": te, "lay": ("both",), "slots": slots}]

    def lay(w):
        return ("both",) if w == "both" else ("single", w)

    cur = lay(picks[0][2])
    starts = [(ts, cur)]
    for r0, _r1, w in picks[1:]:
        nxt = lay(w)
        if nxt != cur:
            starts.append((min(te - 0.02, max(starts[-1][0] + 0.05, r0 - PRE_ROLL)), nxt))
            cur = nxt
    ivs = []
    for i, (t0, l) in enumerate(starts):
        t1 = starts[i + 1][0] if i + 1 < len(starts) else te
        ivs.append({"t0": t0, "t1": t1, "lay": l, "slots": slots})
    return _smooth(ivs)


# ---------------------------------------------------------------- the plan
def plan(video, a, b, words, base):
    """Camera plan for clip [a, b] (seconds in the source), or None to use the old tracker.

    `words` is a list of {"w", "s", "e"} (absolute times) for the words spoken in the clip.
    """
    data = _analyze(video, a, b, base)
    if data is None:
        return None
    W, H, dur = data["W"], data["H"], data["dur"]
    samples, cuts = data["samples"], data["cuts"]
    if not any(s["faces"] for s in samples):
        print("[director] no faces found; using the old tracker", flush=True)
        return None
    try:
        import talknet_asd
        asd = talknet_asd.analyze(video, a, b, should_stop)
        for s in samples:
            s["asd"] = [f for f in asd if abs(f["t"] - s["t"]) <= 0.06]
        print(f"[director] TalkNet scored {len(asd)} face frames", flush=True)
    except Exception as e:  # noqa: BLE001
        if should_stop():
            raise
        print(f"[director] TalkNet unavailable ({e}); using mouth motion", flush=True)
    cw = _even(H * 9 / 16)
    bw = _even(min(W, H * 9 / 8))
    bounds = [0.0] + [c for c in cuts if 0.0 < c < dur] + [dur]
    runs = _speech_runs(words, a, dur)
    ivs = []
    for k in range(len(bounds) - 1):
        shot_samples = [s for s in samples if s["shot"] == k]
        slots = _slots(shot_samples, W, cw)
        ivs += _plan_shot(bounds[k], bounds[k + 1], slots, shot_samples, runs, W)
    # drop slivers by letting the previous interval run over them
    segs = []
    for iv in ivs:
        if segs and iv["t1"] - iv["t0"] < 0.08:
            segs[-1]["t1"] = iv["t1"]
        else:
            segs.append(dict(iv))
    if len(segs) > MAX_SEGMENTS:
        print("[director] too many cuts; using the old tracker", flush=True)
        return None
    ch = min(H, _even(cw * 16 / 9))
    bh = min(H, _even(bw * 8 / 9))
    out = []
    for s in segs:
        lay, sl = s["lay"], s["slots"]
        seg = {"t0": round(s["t0"], 3), "t1": round(s["t1"], 3), "mode": lay[0]}
        if lay[0] == "single":
            seg["x"] = int(_clamp(sl[lay[1]]["cx"] - cw / 2, 0, W - cw))
        elif lay[0] == "both":
            seg["xa"] = int(_clamp(sl[0]["cx"] - bw / 2, 0, W - bw))
            seg["xb"] = int(_clamp(sl[1]["cx"] - bw / 2, 0, W - bw))
        out.append(seg)
    result = {"W": W, "H": H, "cw": cw, "ch": ch, "bw": bw, "bh": bh,
              "segments": out, "backend": data["backend"]}
    print("[director] " + describe(result), flush=True)
    return result


def describe(p):
    """One-line summary, e.g. 'mediapipe | 0.0-2.4 single@412 | 2.4-5.0 both | ...'."""
    bits = []
    for s in p["segments"]:
        label = s["mode"] + (f"@{s['x']}" if s["mode"] == "single" else "")
        bits.append(f"{s['t0']:.1f}-{s['t1']:.1f} {label}")
    return p["backend"] + " | " + " | ".join(bits)


# ---------------------------------------------------------------- rendering
def _segment_chain(i, s, p):
    head = f"[v{i}]trim=start={max(0.0, s['t0'] - 0.017):.3f}:end={s['t1'] - 0.017:.3f},setpts=PTS-STARTPTS,"
    tail = f"setsar=1,format=yuv420p[s{i}]"
    if s["mode"] == "single":
        y = (p["H"] - p["ch"]) // 2
        return (head + f"crop={p['cw']}:{p['ch']}:{s['x']}:{y},"
                f"scale={OUT_W}:{OUT_H}:flags=lanczos," + tail)
    if s["mode"] == "both":
        y = (p["H"] - p["bh"]) // 2
        half = OUT_H // 2
        return (head + f"split=2[a{i}][b{i}];"
                f"[a{i}]crop={p['bw']}:{p['bh']}:{s['xa']}:{y},"
                f"scale={OUT_W}:{half}:flags=lanczos[ta{i}];"
                f"[b{i}]crop={p['bw']}:{p['bh']}:{s['xb']}:{y},"
                f"scale={OUT_W}:{half}:flags=lanczos[tb{i}];"
                f"[ta{i}][tb{i}]vstack=inputs=2," + tail)
    return (head + f"split=2[a{i}][b{i}];"
            f"[a{i}]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,"
            f"crop={OUT_W}:{OUT_H},boxblur=30:5[bg{i}];"
            f"[b{i}]scale={OUT_W}:-2[fg{i}];"
            f"[bg{i}][fg{i}]overlay=(W-w)/2:(H-h)/2," + tail)


def build_filter(p, ass=None):
    segs = p["segments"]
    n = len(segs)
    parts = ["[0:v]null[v0]" if n == 1 else
             "[0:v]split=%d%s" % (n, "".join(f"[v{i}]" for i in range(n)))]
    parts += [_segment_chain(i, s, p) for i, s in enumerate(segs)]
    parts.append("".join(f"[s{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0,fps=30[cv]")
    if ass:
        esc = ass.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
        parts.append(f"[cv]subtitles='{esc}'[v]")
    else:
        parts.append("[cv]null[v]")
    return ";".join(parts)


def render(video, a, b, out, ass, o, p):
    """Render clip [a, b] with the camera plan. Audio handling matches the normal renderer."""
    dur = max(0.1, b - a)
    af = []
    if o.get("normalize"):
        af.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    if o.get("fade"):
        af.append("afade=t=in:st=0:d=0.15")
        af.append(f"afade=t=out:st={max(0.0, dur - 0.25):.2f}:d=0.25")
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{dur:.3f}",
           "-i", video, "-filter_complex", build_filter(p, ass), "-map", "[v]"]
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=index", "-of", "csv=p=0", video],
        capture_output=True, text=True)
    if probe.stdout.strip():
        cmd += ["-map", "0:a:0"]
        if af:
            cmd += ["-af", ",".join(af)]
    else:
        cmd += ["-an"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    while True:
        try:
            out_s, err_s = proc.communicate(timeout=0.4)
            break
        except subprocess.TimeoutExpired:
            if should_stop():
                proc.kill()
                proc.communicate()
                raise RuntimeError("cancelled")
    if proc.returncode != 0:
        tail = (err_s or out_s or "").strip().splitlines()[-4:]
        raise RuntimeError("director render failed: " + " | ".join(tail))
