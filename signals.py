"""Audio signals for clip scoring: reactions (loud, no words) and energy."""
import subprocess
import numpy as np

SR, STEP = 16000, 0.25


def add_audio_signals(video, segs, pool):
    """Adjust and re-sort candidate scores in place. On any error, leave them unchanged."""
    try:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", video, "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
            stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=300).stdout
        x = np.frombuffer(raw, dtype=np.float32)
        hop = int(SR * STEP)
        n = len(x) // hop
        if n < 4 or len(pool) < 2:
            return
        db = 20 * np.log10(np.sqrt(np.mean(x[:n * hop].reshape(n, hop) ** 2, axis=1)) + 1e-6)

        spoken = np.zeros(n, dtype=bool)
        for s in segs:
            for w in s.get("words") or [s]:
                a, b = w.get("s", w.get("start")), w.get("e", w.get("end"))
                if a is not None and b is not None:
                    spoken[int(float(a) / STEP):int(float(b) / STEP) + 1] = True
        level = np.median(db[spoken]) if spoken.any() else np.median(db)
        reaction = ~spoken & (db > level - 6)

        react, energy = [], []
        for c in pool:
            i, j = int(c["start"] / STEP), min(n, int(c["end"] / STEP) + 1)
            react.append(float(reaction[i:j].mean()) if j > i else 0.0)
            energy.append(float(db[i:j].mean() - level) if j > i else 0.0)

        def z(v):
            v = np.array(v)
            return np.clip((v - v.mean()) / (v.std() + 1e-6), -2, 2)

        spread = float(np.std([c["score"] for c in pool])) or 1.0
        for c, r, e, zr, ze in zip(pool, react, energy, z(react), z(energy)):
            c["score"] = round(c["score"] + spread * float(0.5 * zr + 0.25 * ze), 2)
            c["audio_note"] = f" [AUDIO: reactions {r:.0%}, energy {e:+.1f} dB]"
        pool.sort(key=lambda c: c["score"], reverse=True)
        print(f"[signals] audio scored {len(pool)} candidates; top:{pool[0]['audio_note']}", flush=True)
    except Exception as ex:  # noqa: BLE001
        print(f"[signals] skipped ({ex})", flush=True)
