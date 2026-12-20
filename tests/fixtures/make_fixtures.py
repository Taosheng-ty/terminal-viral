"""Generate the tiny synthetic harness fixtures. These are TEST ASSETS for the offline test-suite only;
they are not benchmark data and not evidence for any source-derived instance.

    python tests/fixtures/make_fixtures.py
"""
from pathlib import Path
import subprocess

import cv2
import imageio_ffmpeg
import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve().parent / "media"


def main() -> None:
    HERE.mkdir(parents=True, exist_ok=True)
    img = np.full((160, 320, 3), 255, np.uint8)
    cv2.putText(img, "TEST ASSET", (20, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (120, 120, 120), 2)
    cv2.putText(img, "K7", (110, 130), cv2.FONT_HERSHEY_SIMPLEX, 2.2, (0, 0, 0), 5)
    cv2.imwrite(str(HERE / "fixture_text.png"), img)
    sr = 16000
    y = np.zeros(sr * 3, np.float32)
    for k in range(3):                                   # three beeps at 0.5 s, 1.5 s, 2.5 s
        t = np.arange(int(0.2 * sr)) / sr
        y[int((0.5 + k) * sr):][:len(t)] = 0.4 * np.sin(2 * np.pi * 880 * t)
    sf.write(str(HERE / "fixture_beeps.wav"), y, sr)
    tmp = HERE / "_tmp.mp4"
    vw = cv2.VideoWriter(str(tmp), cv2.VideoWriter_fourcc(*"mp4v"), 10, (160, 120))
    for i in range(30):                                  # 3 s, a square moving left to right
        f = np.zeros((120, 160, 3), np.uint8)
        cv2.putText(f, "TEST ASSET", (5, 15), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1)
        cv2.rectangle(f, (i * 4, 50), (i * 4 + 30, 80), (0, 0, 255), -1)
        vw.write(f)
    vw.release()
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    subprocess.run([ff, "-y", "-i", str(tmp), "-i", str(HERE / "fixture_beeps.wav"), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(HERE / "fixture_square_audio.mp4")], capture_output=True, check=True)
    subprocess.run([ff, "-y", "-i", str(tmp), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
                    str(HERE / "fixture_square_silent.mp4")], capture_output=True, check=True)
    tmp.unlink()


if __name__ == "__main__":
    main()
