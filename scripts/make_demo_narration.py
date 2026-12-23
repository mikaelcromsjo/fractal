#!/usr/bin/env python3
"""Makes the demo's opening narration ONCE (not at run time, not in the tests):

    app/static/demo/opening.mp3     one English voice, mono, about 40 s
    app/static/demo/opening.json    the timed captions and the puppet's moods that go with it

The voice is Piper (https://github.com/rhasspy/piper, free, runs on this machine, no account, no cost per use) with the
public English voice `en_US-ljspeech-high` (trained on the public-domain LJ Speech recordings). Voice model files are
NOT in the repo (63-114 MB); download once:

    mkdir -p /tmp/piper && cd /tmp/piper
    curl -LO https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ljspeech/high/en_US-ljspeech-high.onnx
    curl -LO https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ljspeech/high/en_US-ljspeech-high.onnx.json
    pip install piper-tts        # or any `piper` binary of version 1.x; needs ffmpeg too

Then, from the worktree root:

    python3 scripts/make_demo_narration.py --model /tmp/piper/en_US-ljspeech-high.onnx [--piper piper]

Edit LINES below to change the words, the captions or the puppet's gestures, then run it again. Each entry of LINES is
one sentence (spoken as one piece) cut into captions; every caption has the puppet mood shown while it is said
(smile, wave, point, open, feel, pray: all of them can run while he talks). Caption times inside a sentence are
shared out by the number of letters, which is close enough for reading along.
"""
import argparse
import json
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "app" / "static" / "demo"
LEAD = 0.5          # seconds of quiet before the first word (the puppet smiles)
GAP = 0.35          # seconds between sentences
TAIL = 1.2          # seconds of smile after the last word
LENGTH_SCALE = 1.08  # a little slower than the voice's own pace: clearer for people who are not native speakers

# (sentence, [(caption, puppet mood), ...]): the captions together are the sentence
LINES = [
    ("Hi, and welcome! I'm your guide.", [("Hi, and welcome! I'm your guide.", "wave")]),
    ("This is a Fractal Circle meeting.", [("This is a Fractal Circle meeting.", "open")]),
    ("Everyone in the meeting is split into small Circles of about five people.",
     [("Everyone in the meeting is split into small Circles of about five people.", "open")]),
    ("In your Circle, you write one idea. Then you read the other ideas, and you rate and comment on them.",
     [("In your Circle, you write one idea.", "point"),
      ("Then you read the other ideas, and you rate and comment on them.", "open")]),
    ("Halfway through, the ideas are locked, and you pick the three people you trust most to speak for you.",
     [("Halfway through, the ideas are locked,", "pray"),
      ("and you pick the three people you trust most to speak for you.", "feel")]),
    ("The most trusted people and the best ideas move on to the next Circle, and then the next, until the whole group "
     "has found its best ideas.",
     [("The most trusted people and the best ideas move on to the next Circle,", "point"),
      ("and then the next, until the whole group has found its best ideas.", "open")]),
    ("Nobody talks over anyone, and everybody is heard.", [("Nobody talks over anyone, and everybody is heard.", "pray")]),
    ("Ready? Let's meet your Circle!", [("Ready? Let's meet your Circle!", "wave")]),
]


def seconds_of(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True, help="the Piper voice, e.g. en_US-ljspeech-high.onnx (its .json beside it)")
    ap.add_argument("--piper", default="piper", help="the piper command (default: piper)")
    ap.add_argument("--out", type=Path, default=OUT, help="where opening.mp3 and opening.json go")
    args = ap.parse_args()
    for i, (sentence, parts) in enumerate(LINES):
        if " ".join(c for c, _ in parts) != sentence:
            sys.exit(f"LINES[{i}]: the captions do not add up to the sentence")

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "lines.txt").write_text("\n".join(s for s, _ in LINES) + "\n")
        subprocess.run([args.piper, "-m", args.model, "-i", str(tmp / "lines.txt"), "-d", str(tmp / "wav"),
                        "--length-scale", str(LENGTH_SCALE), "--sentence-silence", "0"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wavs = sorted((tmp / "wav").glob("*.wav"))      # named by time: the order of the lines
        if len(wavs) != len(LINES):
            sys.exit(f"piper wrote {len(wavs)} files for {len(LINES)} lines")

        # one wav: quiet, sentence, gap, sentence ... quiet; the times of the captions follow from the lengths
        rate = None
        frames = bytearray()
        t = 0.0
        captions, moods = [], [{"t": 0.0, "mood": "smile"}]
        for (sentence, parts), path in zip(LINES, wavs):
            with wave.open(str(path)) as w:
                rate = rate or w.getframerate()
                assert w.getframerate() == rate and w.getnchannels() == 1 and w.getsampwidth() == 2
                data = w.readframes(w.getnframes())
                length = w.getnframes() / rate
            pause = LEAD if not frames else GAP
            frames += b"\x00\x00" * int(rate * pause)
            t += pause
            letters = sum(len(c) for c, _ in parts)
            at = t
            for caption, mood in parts:
                span = length * len(caption) / letters
                captions.append({"t": round(at, 2), "end": round(at + span, 2), "text": caption})
                moods.append({"t": round(at, 2), "mood": mood})
                at += span
            frames += data
            t += length
        moods.append({"t": round(t + 0.15, 2), "mood": "smile"})      # the last word is out: smile
        frames += b"\x00\x00" * int(rate * TAIL)
        t += TAIL
        joined = tmp / "all.wav"
        with wave.open(str(joined), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
            w.writeframes(bytes(frames))

        args.out.mkdir(parents=True, exist_ok=True)
        mp3 = args.out / "opening.mp3"
        # even loudness, mono, 48 kbit/s: a voice needs no more, and it stays a small file
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(joined), "-af",
                        "loudnorm=I=-18:TP=-2:LRA=7", "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-b:a", "48k",
                        "-id3v2_version", "0", "-write_xing", "0", str(mp3)], check=True)
    seconds = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(mp3)],
                                   check=True, capture_output=True, text=True).stdout)
    cues = {"audio": "opening.mp3", "seconds": round(seconds, 2),
            "voice": "Piper en_US-ljspeech-high (LJ Speech, public domain)", "captions": captions, "moods": moods}
    (args.out / "opening.json").write_text(json.dumps(cues, indent=1) + "\n")
    print(f"{mp3} {mp3.stat().st_size} bytes, {seconds:.1f} s, {len(captions)} captions")


if __name__ == "__main__":
    main()
