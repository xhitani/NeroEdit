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
found = total = 0
for i in range(int(25 * fps)):
    ok, f = cap.read()
    if not ok:
        break
    tiles = [f[y:y + 640, x:x + 640] for y in ys for x in xs]
    res = model.predict(tiles, imgsz=640, conf=0.25, classes=ball_ids, verbose=False, device=0)
    hits = [(float(b.conf[0]), b.xyxy[0].tolist(), x, y)
            for r, (x, y) in zip(res, [(x, y) for y in ys for x in xs]) for b in r.boxes]
    total += 1
    if hits:
        found += 1
        conf, (x1, y1, x2, y2), x, y = max(hits)
        cv2.circle(f, (int(x + (x1 + x2) / 2), int(y + (y1 + y2) / 2)), 18, (0, 0, 255), 3)
    out.write(f)
out.release()
print(f"ball found in {found} of {total} frames")
