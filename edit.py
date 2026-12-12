#!/usr/bin/env python3

import argparse
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

MUSIC_DIR = Path("/data/music")
MUSIC_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}

TRANSITION = 0.35


def run(cmd):
    subprocess.run(cmd, check=True)


def probe_duration(video):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video)
        ],
        check=True,
        capture_output=True,
        text=True
    )
    return float(result.stdout.strip())


def has_audio(video):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=index",
            "-of", "csv=p=0",
            str(video)
        ],
        capture_output=True,
        text=True
    )
    return bool(result.stdout.strip())


def parse_ts(s):
    secs = 0.0
    for part in s.split(":"):
        secs = secs * 60 + float(part)
    return secs


def find_peaks(video, n, min_gap):
    with tempfile.TemporaryDirectory() as d:
        wav = f"{d}/audio.wav"

        run([
            "ffmpeg", "-y", "-v", "error",
            "-i", str(video),
            "-vn", "-ac", "1", "-ar", "8000",
            wav
        ])

        with wave.open(wav) as w:
            sr = w.getframerate()
            data = np.frombuffer(
                w.readframes(w.getnframes()),
                dtype=np.int16
            ).astype(np.float32)

    win = sr // 2

    if len(data) < win:
        return [0.0]

    m = len(data) // win

    rms = np.sqrt(
        (data[:m * win].reshape(m, win) ** 2).mean(axis=1)
    )

    baseline = (
        np.convolve(rms, np.ones(60) / 60, mode="same") + 1.0
    )

    score = rms / baseline

    picks = []

    for i in np.argsort(score)[::-1]:
        t = float(i) * 0.5

        if all(abs(t - p) >= min_gap for p in picks):
            picks.append(t)

        if len(picks) >= n:
            break

    return picks


def vertical_filter(label_file=None):
    f = (
        "split[a][b];"
        "[a]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=30:5[bg];"
        "[b]scale=1080:-2[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,"
        "fps=30,setsar=1,format=yuv420p"
    )

    if label_file:
        f += (
            f",drawtext=fontfile={FONT}:textfile={label_file}:"
            "fontsize=64:fontcolor=white:borderw=4:bordercolor=black:"
            "x=(w-text_w)/2:y=h*0.08:enable='lt(t,3)'"
        )

    return f


def cut_clip(video, start, duration, out, label_file=None,
             source_has_audio=True):

    command = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{start:.3f}",
        "-t", f"{duration:.3f}",
        "-i", str(video)
    ]

    if not source_has_audio:
        command += [
            "-f", "lavfi",
            "-t", f"{duration:.3f}",
            "-i", "anullsrc=r=44100:cl=stereo"
        ]

    command += [
        "-filter_complex",
        f"[0:v]{vertical_filter(label_file)}[v]",
        "-map", "[v]"
    ]

    if source_has_audio:
        command += ["-map", "0:a:0"]
    else:
        command += ["-map", "1:a:0"]

    command += [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-r", "30",
        "-c:a", "aac",
        "-ar", "44100",
        "-ac", "2",
        "-af", "aresample=async=1:first_pts=0",
        "-movflags", "+faststart",
        str(out)
    ]

    run(command)


def find_music(explicit_music=None):
    if explicit_music:
        path = Path(explicit_music)

        if not path.is_file():
            raise RuntimeError(f"Music file not found: {path}")

        return path

    if MUSIC_DIR.is_dir():
        tracks = sorted(
            p for p in MUSIC_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS
        )

        if tracks:
            print("Using background music:", tracks[0])
            return tracks[0]

    print("No background music found. Using original audio.")
    return None


def join_clips(parts, output, clip_duration, transition,
               music=None, original_volume=0.80,
               music_volume=0.15):

    count = len(parts)

    if count == 1:
        total_duration = clip_duration
    else:
        total_duration = (
            count * clip_duration
            - (count - 1) * transition
        )

    command = ["ffmpeg", "-y", "-v", "error"]

    for part in parts:
        command += ["-i", str(part)]

    if music:
        command += ["-stream_loop", "-1", "-i", str(music)]

    filters = []

    for i in range(count):
        filters.append(
            f"[{i}:v]"
            "settb=AVTB,"
            "setpts=PTS-STARTPTS,"
            "fps=30,"
            "setsar=1,"
            "format=yuv420p"
            f"[v{i}]"
        )

        filters.append(
            f"[{i}:a]"
            "aresample=44100,"
            "aformat=sample_fmts=fltp:channel_layouts=stereo,"
            "asetpts=PTS-STARTPTS"
            f"[a{i}]"
        )

    current_v = "v0"
    current_a = "a0"

    for i in range(1, count):
        next_v = f"vx{i}"
        next_a = f"ax{i}"

        offset = i * (clip_duration - transition)

        filters.append(
            f"[{current_v}][v{i}]"
            f"xfade=transition=fade:"
            f"duration={transition}:"
            f"offset={offset:.3f}"
            f"[{next_v}]"
        )

        filters.append(
            f"[{current_a}][a{i}]"
            f"acrossfade=d={transition}:c1=tri:c2=tri"
            f"[{next_a}]"
        )

        current_v = next_v
        current_a = next_a

    if music:
        music_index = count

        fade_start = max(0, total_duration - 2)

        filters.append(
            f"[{current_a}]"
            f"volume={original_volume}"
            "[original]"
        )

        filters.append(
            f"[{music_index}:a]"
            f"volume={music_volume},"
            f"atrim=duration={total_duration:.3f},"
            "asetpts=PTS-STARTPTS,"
            f"afade=t=out:st={fade_start:.3f}:d=2"
            "[music]"
        )

        filters.append(
            "[original][music]"
            "amix=inputs=2:duration=first:normalize=0,"
            "alimiter=limit=0.95"
            "[finalaudio]"
        )

        audio_output = "[finalaudio]"

    else:
        audio_output = f"[{current_a}]"

    filters.append(
        f"[{current_v}]"
        f"trim=duration={total_duration:.3f},"
        "setpts=PTS-STARTPTS"
        "[finalvideo]"
    )

    command += [
        "-filter_complex", ";".join(filters),
        "-map", "[finalvideo]",
        "-map", audio_output,
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "19",
        "-pix_fmt", "yuv420p",
        "-r", "30",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "44100",
        "-ac", "2",
        "-movflags", "+faststart",
        "-t", f"{total_duration:.3f}",
        str(output)
    ]

    run(command)


def main():

    ap = argparse.ArgumentParser()

    ap.add_argument("input")
    ap.add_argument("output")

    ap.add_argument(
        "--moments",
        nargs="*",
        help="Timestamps of key moments"
    )

    ap.add_argument("--clips", type=int, default=8)
    ap.add_argument("--clip-len", type=float, default=4.0)

    ap.add_argument("--lead", type=float, default=0.7)

    ap.add_argument("--name", default="")
    ap.add_argument("--music")
    ap.add_argument("--no-music", action="store_true")

    ap.add_argument("--chrono", action="store_true")

    ap.add_argument("--transition", type=float, default=TRANSITION)
    ap.add_argument("--music-volume", type=float, default=0.15)
    ap.add_argument("--original-volume", type=float, default=0.80)

    args = ap.parse_args()

    duration = probe_duration(args.input)

    if duration <= 0:
        raise RuntimeError("Invalid input video duration.")

    clip_duration = min(args.clip_len, duration)

    if clip_duration <= 0:
        raise RuntimeError("Invalid clip duration.")

    transition = max(
        0.05,
        min(args.transition, clip_duration * 0.4)
    )

    if args.moments:
        moments = [parse_ts(m) for m in args.moments]
    else:
        moments = find_peaks(
            args.input,
            args.clips,
            min_gap=clip_duration * 2
        )

        print(
            "Detected moments:",
            [round(m, 2) for m in moments]
        )

    if args.chrono:
        moments.sort()

    if not moments:
        raise RuntimeError("No usable moments were detected.")

    # Keep every cut inside the source video.
    max_start = max(0.0, duration - clip_duration)

    moments = [
        min(max(0.0, t - clip_duration * args.lead), max_start)
        for t in moments
    ]

    # Remove duplicate cuts.
    unique_moments = []

    for t in moments:
        if all(abs(t - previous) >= 0.5 for previous in unique_moments):
            unique_moments.append(t)

    moments = unique_moments

    music = None if args.no_music else find_music(args.music)

    source_has_audio = has_audio(args.input)

    with tempfile.TemporaryDirectory() as d:

        label = None

        if args.name:
            label = f"{d}/label.txt"
            Path(label).write_text(args.name, encoding="utf-8")

        parts = []

        for i, t in enumerate(moments):

            out = Path(d) / f"clip_{i:02d}.mp4"

            print(
                f"Creating clip {i + 1}/{len(moments)} "
                f"from {t:.2f}s"
            )

            cut_clip(
                args.input,
                t,
                clip_duration,
                out,
                label if i == 0 else None,
                source_has_audio
            )

            parts.append(out)

        print("Joining clips with smooth transitions...")

        join_clips(
            parts,
            args.output,
            clip_duration,
            transition,
            music,
            args.original_volume,
            args.music_volume
        )

    print("Done:", args.output)


if __name__ == "__main__":
    main()
