import cv2
from ultralytics import YOLO

model = YOLO("models/football-ball.pt")
print("classes:", model.names)
ball_ids = [k for k, v in model.names.items() if "ball" in v.lower()]
cap = cv2.VideoCapture("/tmp/match.mp4")
fps = cap.get(cv2.CAP_PROP_FPS)
W, H = int(cap.get(3)), int(cap.get(4))
cap.set(cv2.CAP_PROP_POS_MSEC, 115000)
out = cv2.VideoWriter("ball_test.mp4", cv2.VideoWriter_fourcc(*"mp4v"), fps, (W, H))
xs, ys = sorted({0, (W - 640) // 2, W - 640}), sorted({0, H - 640})
import numpy as np
from ball_path import best_path
dets, shots, shot, prev = [], [], 0, None
for i in range(int(25 * fps)):
    ok, f = cap.read()
    if not ok:
        break
    tiles = [f[y:y + 640, x:x + 640] for y in ys for x in xs]
    res = model.predict(tiles, imgsz=640, conf=0.12, classes=ball_ids, verbose=False, device=0)
    hits = [(float(b.conf[0]), b.xyxy[0].tolist(), x, y)
            for r, (x, y) in zip(res, [(x, y) for y in ys for x in xs]) for b in r.boxes]
    tiny = cv2.cvtColor(cv2.resize(f, (96, 54)), cv2.COLOR_BGR2GRAY).astype(np.float32)
    if prev is not None and np.abs(tiny - prev).mean() > 18:
        shot += 1
    prev = tiny
    shots.append(shot)
    dets.append([(x + (b[0] + b[2]) / 2, y + (b[1] + b[3]) / 2, c) for c, b, x, y in hits])
path = best_path(dets, shots, W, fps)
cap.set(cv2.CAP_PROP_POS_MSEC, 115000)
for i in range(len(dets)):
    ok, f = cap.read()
    if not ok:
        break
    if i in path:
        x, y, seen = path[i]
        cv2.circle(f, (int(x), int(y)), 18, (0, 0, 255) if seen else (0, 255, 255), 3)
    out.write(f)
out.release()
print(f"ball path covers {len(path)} of {len(dets)} frames")
