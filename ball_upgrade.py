"""Upgrade the ball tracking in football.py. Run once in /opt/NeroEdit (needs models/football-ball.pt)."""
import re

BALL_PATH = r'''import numpy as np


def best_path(dets, shots, W, fps):
    """dets[i] = [(x, y, conf)]. Return {i: (x, y, seen)} along believable ball paths."""
    left, out, gap = [list(d) for d in dets], {}, max(2, int(fps))
    while True:
        score, back, end, top = [], [], None, 0.0
        for i, cands in enumerate(left):
            score.append([])
            back.append([])
            for k, (x, y, c) in enumerate(cands):
                gain, prev = 0.0, None
                for j in range(max(0, i - gap), i):
                    if shots[j] != shots[i]:
                        continue
                    for m, (px, py, _) in enumerate(left[j]):
                        d = np.hypot(x - px, y - py)
                        if d > 20 + 1.2 * W * (i - j) / fps:
                            continue
                        g = score[j][m] - 5 * d / W - 0.03 * (i - j - 1)
                        if g > gain:
                            gain, prev = g, (j, m)
                score[i].append(c + gain)
                back[i].append(prev)
                if c + gain > top:
                    top, end = c + gain, (i, k)
        path = []
        while end:
            path.append(end)
            end = back[end[0]][end[1]]
        if len(path) < 6 or top < 1.8:
            return out
        path.reverse()
        idx = [i for i, _ in path]
        span = np.arange(idx[0], idx[-1] + 1)
        xs = np.interp(span, idx, [left[i][k][0] for i, k in path])
        ys = np.interp(span, idx, [left[i][k][1] for i, k in path])
        for i, x, y in zip(span, xs, ys):
            out[int(i)] = (float(x), float(y), int(i) in idx)
            left[i] = []
'''

NEW_BALL_FN = r'''def _ball_fn(base):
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
'''

NEW_TRACK = r'''        from ball_path import best_path
        dets = [[(float(b[0]), float(b[1]), float(b[2])) for b in (s.get("balls") or [])] for s in ss]
        path = best_path(dets, [0] * len(ss), W, 1.0 / BALL_STEP)
        used = [i for i in path if not is_player[i]]
        if used:
            target = np.array(target, dtype=float)
            for i in used:
                target[i] = path[i][0]
        print(f"[football] ball path covers {len(used)} of {len(ss)} samples", flush=True)
'''

code = open("football.py", encoding="utf-8").read()
assert "ball_path" not in code, "already upgraded"


def swap(old, new):
    global code
    assert code.count(old) == 1, "not found, nothing changed: " + old
    code = code.replace(old, new)


m = re.search(r"def _ball_fn\(base\):.*?(?=\n\n\ndef )", code, re.S)
assert m, "ball function not found, nothing changed"
code = code[:m.start()] + NEW_BALL_FN.rstrip("\n") + code[m.end():]
swap('''                    b = ball_fn(frame)
                    s["ball"] = (b[0], b[1]) if b else None
''', '''                    bs = ball_fn(frame) or []
                    s["balls"] = bs
                    s["ball"] = max(bs, key=lambda q: q[2])[:2] if bs else None
''')
a = code.index("        idx = np.where(~np.isnan(ball) & ~is_player)[0]\n")
end_mark = 'print(f"[football] ball used in {len(good)} of {len(ss)} samples", flush=True)\n'
b = code.index(end_mark, a) + len(end_mark)
code = code[:a] + NEW_TRACK + code[b:]
open("ball_path.py", "w", encoding="utf-8").write(BALL_PATH)
open("football.py.bak_ball", "w", encoding="utf-8").write(open("football.py", encoding="utf-8").read())
open("football.py", "w", encoding="utf-8").write(code)
print("upgraded")
