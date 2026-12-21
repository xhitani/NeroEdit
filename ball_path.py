import numpy as np


def best_path(dets, shots, W, fps):
    """dets[i] = [(x, y, conf)]. Return {i: (x, y, seen)} along believable ball paths."""
    left, out, gap = [list(d) for d in dets], {}, max(3, int(2 * fps))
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
                        if d > 20 + 2.5 * W * (i - j) / fps:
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
        if len(path) < 3 or top < 1.2:
            return out
        path.reverse()
        idx = [i for i, _ in path]
        span = np.arange(idx[0], idx[-1] + 1)
        xs = np.interp(span, idx, [left[i][k][0] for i, k in path])
        ys = np.interp(span, idx, [left[i][k][1] for i, k in path])
        for i, x, y in zip(span, xs, ys):
            out[int(i)] = (float(x), float(y), int(i) in idx)
            left[i] = []
