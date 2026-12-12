import json, re, sys

MIN_LEN, MAX_LEN, TOP = 20, 45, 5
HOOK = {"never", "secret", "truth", "biggest", "worst", "best", "crazy",
        "actually", "honestly", "wait", "really", "amazing"}
BAD_START = {"and", "but", "so", "because", "then", "which", "that", "or"}


def candidates(segs):
    out = []
    for i in range(len(segs)):
        for j in range(i, len(segs)):
            dur = segs[j]["end"] - segs[i]["start"]
            if dur > MAX_LEN:
                break
            if dur >= MIN_LEN and segs[j]["text"].rstrip()[-1:] in ".?!":
                out.append((i, j))
    return out


def score(segs, i, j):
    text = " ".join(s["text"] for s in segs[i:j + 1])
    first = segs[i]["text"].split()
    dur = segs[j]["end"] - segs[i]["start"]
    words = re.findall(r"[a-z']+", text.lower())
    s = 0.0
    if "?" in segs[i]["text"]:
        s += 2
    if first and first[0].lower().strip(",.") in BAD_START:
        s -= 3
    s += min(3, sum(w in HOOK for w in words))
    s += min(2, text.count("!") * 0.5) + min(2, text.count("?") * 0.5)
    s += 1 if re.search(r"\d", text) else 0
    s += min(1.5, (len(words) / dur) / 3)
    s -= abs(dur - 30) / 15
    return s, text


def main(path):
    segs = json.load(open(path))
    ranked = sorted(((score(segs, i, j), i, j) for i, j in candidates(segs)),
                    key=lambda x: -x[0][0])
    picked = []
    for (sc, text), i, j in ranked:
        a, b = segs[i]["start"], segs[j]["end"]
        if all(b <= p[0] or a >= p[1] for p in picked):
            picked.append((a, b))
            print(f"{a:6.1f}-{b:6.1f}s  score {sc:5.2f}  {text[:110]}")
        if len(picked) == TOP:
            break
    print("candidates:", len(ranked))


main(sys.argv[1])
