"""Find goals by watching the score digits change (beIN Champions League layout)."""
import subprocess, sys
import numpy as np

BOX = (0.196, 0.048, 0.255, 0.087)  # x0, y0, x1, y1 as fractions of the frame
W, H, FPS = 80, 32, 2


def diff(a, b):
    """Largest change in either score digit."""
    return max(np.mean(a[:, 8:28] != b[:, 8:28]), np.mean(a[:, 47:67] != b[:, 47:67]))


def score_changes(video):
    x0, y0, x1, y1 = BOX
    vf = f"fps={FPS},crop=iw*{x1-x0:.3f}:ih*{y1-y0:.3f}:iw*{x0}:ih*{y0},scale={W}:{H}"
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", video, "-vf", vf,
                             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)
    state = cand = last = None
    count = since = i = 0
    out = []
    while True:
        raw = proc.stdout.read(W * H * 3)
        if len(raw) < W * H * 3:
            break
        t, i = i / FPS, i + 1
        r, g, b = np.frombuffer(raw, np.uint8).reshape(-1, 3).astype(int).T
        blue = np.mean((b > 80) & (b > r + 40) & (b > g + 30))
        digits = (r > 170) & (g > 170) & (b > 170)
        digits = digits.reshape(H, W)
        digits = digits.reshape(H, W)
        if blue < 0.5 or not 0.02 < digits.mean() < 0.35:   # scoreboard not on screen
            cand, count = None, 0
            continue
        if cand is not None and np.mean(digits != cand) < 0.025:
            count += 1
        else:
            cand, count, since = digits, 1, t
        if count == 6:                                      # stable for 3 seconds
            if state is None:
                print(f"scoreboard first seen at {int(since)//60}:{int(since)%60:02d}")
                state = cand
                if np.mean(cand[:, 8:28] != cand[:, 47:67]) > 0.05:  # digits differ: not 0-0
                    pass
            elif diff(cand, state) > 0.07:
                print(f"SCORE CHANGED at {int(since)//60}:{int(since)%60:02d}")
                out.append((max(0.0, last - 20, since - 90), since))
                state = cand
            if diff(cand, state) <= 0.07:
                last = t
    proc.wait()
    return out


def find(video, rms, win):
    """Goal times: the loudest 3 s before each score change."""
    loud = np.convolve(rms, np.ones(6) / 6, mode="same")
    goals = []
    for lo, hi in score_changes(video):
        i, j = int(lo / win), min(len(loud), int(hi / win) + 1)
        if j > i:
            goals.append({"t": (i + int(np.argmax(loud[i:j]))) * win, "kw": "scoreboard",
                          "roar": 0.0, "score": 10.0, "source": "scoreboard", "direct": True})
    return goals


if __name__ == "__main__":
    import football, types
    ctx = types.SimpleNamespace(cancelled=lambda: False)
    for g in find(sys.argv[1], football._window_rms(sys.argv[1], ctx), football.ROAR_WIN):
        print(f"GOAL at {int(g['t'])//60}:{int(g['t'])%60:02d}")
