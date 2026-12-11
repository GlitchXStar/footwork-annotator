"""Make synthetic test videos whose frame index is burnt into the image.

Two grey blocks encode the index: left block brightness = 10 + 12 * (index // 20),
right block brightness = 10 + 12 * (index % 20). decode_index() reads it back.
The index is also printed as text so screenshots are readable.

Run: python tests/make_test_videos.py [out_dir]     (default: tests/videos)
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

OUT = Path(__file__).resolve().parent / "videos"


def draw_frame(idx: int, w: int, h: int) -> np.ndarray:
    img = np.full((h, w, 3), 128, np.uint8)
    s = min(w, h)
    bs = s // 3                                  # block size
    y0 = h // 2 - bs // 2
    xa, xb = w // 2 - bs - s // 20, w // 2 + s // 20
    img[y0:y0 + bs, xa:xa + bs] = 10 + 12 * (idx // 20)
    img[y0:y0 + bs, xb:xb + bs] = 10 + 12 * (idx % 20)
    fs = s / 360
    cv2.putText(img, f"frame {idx}", (int(10 * fs), int(40 * fs)), cv2.FONT_HERSHEY_SIMPLEX, 1.0 * fs,
                (255, 255, 255), max(1, int(2 * fs)), cv2.LINE_AA)
    # a moving bar so playback is visibly moving
    x = int((idx % 60) / 60 * (w - 20))
    img[h - int(20 * fs):h - int(8 * fs), x:x + 20] = (0, 200, 255)
    return img


def decode_index(img: np.ndarray) -> int:
    """Read the burnt-in index from a frame of any size (BGR or RGB, any scale)."""
    h, w = img.shape[:2]
    s = min(w, h)
    bs = s // 3
    y0 = h // 2 - bs // 2
    xa, xb = w // 2 - bs - s // 20, w // 2 + s // 20
    m = bs // 4                                   # sample the middle of each block
    gray = img if img.ndim == 2 else img.mean(axis=2)
    a = gray[y0 + m:y0 + bs - m, xa + m:xa + bs - m].mean()
    b = gray[y0 + m:y0 + bs - m, xb + m:xb + bs - m].mean()
    return int(round((a - 10) / 12)) * 20 + int(round((b - 10) / 12))


def write_cv(path: Path, fourcc: str, n: int, w: int, h: int, fps: float = 30.0) -> bool:
    vw = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*fourcc), fps, (w, h))
    if not vw.isOpened():
        return False
    for i in range(n):
        vw.write(draw_frame(i, w, h))
    vw.release()
    ok = path.exists() and path.stat().st_size > 0
    if ok:   # check it is readable
        cap = cv2.VideoCapture(str(path))
        ok = cap.isOpened() and cap.read()[0]
        cap.release()
    if not ok and path.exists():
        path.unlink()
    return ok


def ffmpeg_h264(src: Path, dst: Path, extra: list[str]) -> bool:
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    cmd = [exe, "-y", "-loglevel", "error", "-i", str(src), "-c:v", "libx264", "-pix_fmt", "yuv420p", *extra, str(dst)]
    return subprocess.run(cmd).returncode == 0 and dst.exists()


def make_all(out: Path = OUT) -> dict[str, Path]:
    out.mkdir(parents=True, exist_ok=True)
    made: dict[str, Path] = {}
    n, w, h = 300, 640, 360
    for name, fourcc, ext in [("mjpg", "MJPG", "avi"), ("mp4v", "mp4v", "mp4"), ("avc1_cv", "avc1", "mp4")]:
        p = out / f"test_{name}.{ext}"
        if write_cv(p, fourcc, n, w, h):
            made[name] = p
        else:
            print(f"  OpenCV could not write fourcc {fourcc} (skipped)")
    src = made.get("mjpg")
    if src:
        # typical H.264: B-frames, GOP 60
        if ffmpeg_h264(src, out / "test_h264.mp4", ["-g", "60", "-bf", "3", "-crf", "18"]):
            made["h264"] = out / "test_h264.mp4"
        # phone-like: long GOP (250), B-frames, no scene-cut keyframes
        if ffmpeg_h264(src, out / "test_h264_longgop.mp4", ["-g", "250", "-bf", "3", "-sc_threshold", "0", "-crf", "18"]):
            made["h264_longgop"] = out / "test_h264_longgop.mp4"
    # tiny video (3 frames), portrait and 4K
    if write_cv(out / "test_short3.avi", "MJPG", 3, w, h):
        made["short3"] = out / "test_short3.avi"
    if write_cv(out / "test_one_frame.avi", "MJPG", 1, w, h):
        made["one_frame"] = out / "test_one_frame.avi"
    if write_cv(out / "tmp_portrait.avi", "MJPG", 120, 360, 640):
        if ffmpeg_h264(out / "tmp_portrait.avi", out / "test_portrait.mp4", ["-g", "60", "-crf", "20"]):
            made["portrait"] = out / "test_portrait.mp4"
        (out / "tmp_portrait.avi").unlink()
    if write_cv(out / "tmp_4k.avi", "MJPG", 150, 3840, 2160):
        if ffmpeg_h264(out / "tmp_4k.avi", out / "test_4k.mp4", ["-g", "60", "-bf", "3", "-crf", "23", "-preset", "fast"]):
            made["4k"] = out / "test_4k.mp4"
        (out / "tmp_4k.avi").unlink()
    return made


if __name__ == "__main__":
    for k, p in make_all(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT).items():
        cap = cv2.VideoCapture(str(p))
        print(f"{k:14s} {p.name:24s} frames={int(cap.get(cv2.CAP_PROP_FRAME_COUNT))} fps={cap.get(cv2.CAP_PROP_FPS):.2f} "
              f"{int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))}x{int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))} "
              f"fourcc={int(cap.get(cv2.CAP_PROP_FOURCC)).to_bytes(4, 'little').decode(errors='replace')}")
        cap.release()
