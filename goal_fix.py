"""Off-pitch ball filter and VAR check.
Install:  python3 goal_fix.py
Picture:  <clips-buts python> goal_fix.py VIDEO SECONDS   (green = followed, red = ignored)"""
import os
import sys

SIZE = 1600   # larger detection size than 1280, to help with the small ball


def on_pitch(frame, balls, people):
    """Keep a ball only if it is on grass, near 2+ people, and not behind the far white line."""
    import cv2
    import numpy as np
    if not balls:
        return []
    h, w = frame.shape[:2]
    green = cv2.inRange(cv2.cvtColor(frame, cv2.COLOR_BGR2HSV), (30, 40, 40), (90, 255, 255))
    green = cv2.morphologyEx(green, cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))
    found, _ = cv2.findContours(green, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    mask = np.zeros_like(green)
    if found:
        cv2.drawContours(mask, [max(found, key=cv2.contourArea)], -1, 255, -1)
    if (mask > 0).mean() < 0.25:                      # close-up or crowd
        return []
    # painted lines: thin bright marks with grass above and below (boards do not have that)
    thin = cv2.morphologyEx(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.MORPH_TOPHAT, np.ones((9, 9), np.uint8))
    raw = cv2.inRange(cv2.cvtColor(frame, cv2.COLOR_BGR2HSV), (30, 40, 40), (90, 255, 255))
    paint = (thin > 25) & (np.roll(raw, 8, 0) > 0) & (np.roll(raw, -8, 0) > 0) & (mask > 0)
    lines = cv2.HoughLinesP(paint.astype(np.uint8) * 255, 1, np.pi / 360, 40,
                            minLineLength=h // 8, maxLineGap=15)
    lines = [] if lines is None else lines.reshape(-1, 4).tolist()
    r, gap, keep = max(8, h // 30), h // 60, []
    for b in balls:
        x, y = min(int(b[0] * w), w - 1), min(int(b[1] * h), h - 1)
        around = green[max(0, y - r):y + r, max(0, x - r):x + r]
        near = sum(abs(p[0] - b[0]) < 0.2 and abs(p[1] + p[3] / 2 - b[1]) < 0.3 for p in people)
        boards = green[:h // 20, x].mean() < 128        # boards or crowd visible above
        lined = any(x1 != x2 and min(x1, x2) - 30 <= x <= max(x1, x2) + 30
                    and y1 + (y2 - y1) * (x - x1) / (x2 - x1) < y - gap for x1, y1, x2, y2 in lines)
        if mask[y, x] and around.mean() > 100 and near >= 2 and (lined or not boards):
            keep.append(b)
    return keep


def picture(video, at):
    import cv2
    import numpy as np
    video = os.path.abspath(video)
    sys.path.insert(0, "/opt/clips-buts")
    os.chdir("/opt/clips-buts")
    from clips_buts.cadrage import Detecteur
    detector, cap, tiles = Detecteur("yolo11s.pt", SIZE), cv2.VideoCapture(video), []
    for i in range(9):
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0, at - 4 + i) * 1000)
        ok, frame = cap.read()
        if not ok:
            continue
        balls, people = detector(frame)
        keep = on_pitch(frame, balls, people)
        for b in balls:
            centre = (int(b[0] * frame.shape[1]), int(b[1] * frame.shape[0]))
            cv2.circle(frame, centre, 16, (0, 255, 0) if b in keep else (0, 0, 255), 3)
        tiles.append(cv2.resize(frame, (640, 360)))
    tiles += [np.zeros((360, 640, 3), np.uint8)] * (9 - len(tiles))
    cv2.imwrite("/tmp/ball.jpg", np.vstack([np.hstack(tiles[i:i + 3]) for i in (0, 3, 6)]))
    print("saved /tmp/ball.jpg")


VAR = '''def _score_step(hist, state, cand, out, change, diff):
    """New score on the board. If it is an earlier score again, VAR cancelled the goal."""
    if not hist:
        hist.append(state)
    for k in range(len(hist) - 2, -1, -1):
        if diff(cand, hist[k]) <= 0.07:
            print("VAR: score went back, goal removed")
            del hist[k + 1:], out[k:]
            return cand
    hist.append(cand)
    out.append(change)
    return cand


def score_changes('''

CAMERA = '''from goal_fix import SIZE, on_pitch


class OnPitch(Detecteur):
    def __call__(self, frame):
        balls, people = super().__call__(frame)
        return on_pitch(frame, balls, people), people


detector = OnPitch("yolo11s.pt", SIZE)'''


def install():
    here = os.path.dirname(os.path.abspath(__file__))
    paths = [os.path.join(here, n) for n in ("scoreboard.py", "camera_runner.py")]
    board, camera = (open(p, encoding="utf-8").read() for p in paths)
    if "goal_fix" in camera:
        print("GOAL FIX already installed")
        return
    start = "    state = cand = last = None\n"
    change = ("                out.append((max(0.0, last - 20, since - 90), since))\n"
              "                state = cand\n")
    old_det = 'detector = Detecteur("yolo11s.pt")'
    assert (board.count(start), board.count(change), camera.count(old_det)) == (2, 2, 1), \
        "Files are different from the zip, nothing changed"
    new = board.replace(start, start + "    hist = []\n").replace("def score_changes(", VAR, 1)
    for name in ("diff", "_pl_diff"):        # first reader, then the Premier League one
        new = new.replace(change, "                state = _score_step(hist, state, cand, out,\n"
                          "                    (max(0.0, last - 20, since - 90), since), %s)\n" % name, 1)
    for path, before, after in zip(paths, (board, camera), (new, camera.replace(old_det, CAMERA))):
        compile(after, path, "exec")
        with open(path + ".bak-goalfix", "w", encoding="utf-8") as f:
            f.write(before)
        with open(path, "w", encoding="utf-8") as f:
            f.write(after)
    print("GOAL FIX installed")


if __name__ == "__main__":
    if len(sys.argv) == 3:
        picture(sys.argv[1], float(sys.argv[2]))
    else:
        install()
