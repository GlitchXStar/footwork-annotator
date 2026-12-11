"""annotate.py - local badminton footwork annotation tool (frame ranges -> CSV). Nothing is uploaded.

Run (PowerShell, venv active):
    python annotate.py                                   # then click "Open video"
    python annotate.py D:\\videos\\rally1.mp4             # open a video straight away
    options: --video-id ID  --annotator NAME  --data-dir DIR  --classes FILE

Labelling: step to a movement's FIRST frame and press S; step to its LAST frame and press the class key
(1-9, 0 = tenth class) or click the class button. The segment [start, current] is saved; both ends are
inclusive, frames are 0-based OpenCV indices (cv2.CAP_PROP_POS_FRAMES). Gaps stay unlabelled ("other").
Segments may not overlap.

Keys: Space play/pause | Left/Right 1 frame, +Shift 10, +Ctrl 100 | Up/Down 30 | Home/End
      S mark start | Esc cancel start | 1-9, 0 commit | Delete remove selected segment
      Ctrl+Z undo (200 levels) | Ctrl+S save + export.  Keys are ignored while typing in a text box.

Files, in annotation_data/ next to this script:
    annotations/<video_id>__<annotator>.csv   autosaved after every change
    export_pipeline/<video_id>.csv            written on "Save + export" and when the window closes
    videos_manifest.csv                       one row per video, upserted when a video is opened
    annotator_config.json                     remembers the annotator name
Classes: classes.txt next to this script, one name per line, '#' starts a comment.
Dependencies: Python 3, tkinter, opencv-python, pillow.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path

import cv2

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = SCRIPT_DIR / "annotation_data"
DEFAULT_CLASSES_FILE = SCRIPT_DIR / "classes.txt"
DEFAULT_CLASSES = ["forward_lunge", "backward_chasse", "side_lateral", "split_step", "recovery_to_base", "other"]

ANNOT_FIELDS = ["video_id", "start_frame", "end_frame", "label", "annotator", "notes", "n_frames", "start_sec", "end_sec"]
EXPORT_FIELDS = ["start_frame", "end_frame", "label", "annotator", "notes"]
MANIFEST_FIELDS = ["video_id", "filename", "session", "player", "type", "fps", "width", "height", "n_frames",
                   "camera_height_m", "split", "notes"]
UNDO_LEVELS = 200
CACHE_FRAMES = 90
DISPLAY_W, DISPLAY_H = 960, 560


# ============================================================ names and classes
def sanitize_name(text) -> str:
    """Letters, digits, _ and - only; other runs become one '_' (trimmed at the ends)."""
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(text or "").strip()).strip("_")


def clean_note(text) -> str:
    return " ".join(str(text or "").split())          # one line, no tabs/newlines


def parse_classes(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name = sanitize_name(line)
        if name and name not in out:
            out.append(name)
    return out


def ensure_classes_file(path: Path) -> None:
    path = Path(path)
    if not path.exists():
        path.write_text("# Footwork classes, one per line (letters, digits, _ and - only). Lines starting with # are\n"
                        "# ignored. The order sets the keys: 1st class = key 1, ..., 9th = key 9, 10th = key 0.\n"
                        + "\n".join(DEFAULT_CLASSES) + "\n", encoding="utf-8")


def load_classes(path: Path) -> list[str]:
    ensure_classes_file(path)
    return parse_classes(Path(path).read_text(encoding="utf-8-sig", errors="replace"))


# ============================================================ segments (no GUI)
@dataclass
class Segment:
    start: int
    end: int          # inclusive
    label: str
    note: str = ""

    @property
    def n_frames(self) -> int:
        return self.end - self.start + 1

    def overlaps(self, a: int, b: int) -> bool:
        return a <= self.end and b >= self.start

    def copy(self) -> "Segment":
        return Segment(self.start, self.end, self.label, self.note)


class Segments:
    """Non-overlapping, inclusive frame ranges, kept sorted by start. Numbering (#) is 1-based in that order."""

    def __init__(self, items=None, n_frames: int | None = None, undo_levels: int = UNDO_LEVELS):
        self.items: list[Segment] = [s.copy() for s in (items or [])]
        self.n_frames = n_frames
        self._undo: deque[list[Segment]] = deque(maxlen=undo_levels)
        self._sort()

    # ---------------------------------------------------- basics
    def __len__(self):
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    def __getitem__(self, i) -> Segment:
        return self.items[i]

    def _sort(self):
        self.items.sort(key=lambda s: (s.start, s.end))

    def describe(self, i: int) -> str:
        s = self.items[i]
        return f"#{i + 1} {s.label} [{s.start}-{s.end}]"

    def find_overlap(self, start: int, end: int, ignore: int | None = None) -> int | None:
        for i, s in enumerate(self.items):
            if i != ignore and s.overlaps(start, end):
                return i
        return None

    def _validate(self, start, end, label, ignore=None):
        """-> (start, end, label, error or None); swaps reversed ends."""
        try:
            start, end = int(start), int(end)
        except (TypeError, ValueError):
            return start, end, label, "start and end must be whole frame numbers"
        if end < start:
            start, end = end, start
        label = sanitize_name(label)
        if not label:
            return start, end, label, "label is empty"
        if start < 0:
            return start, end, label, f"start {start} is before frame 0"
        if self.n_frames is not None and end > self.n_frames - 1:
            return start, end, label, f"end {end} is past the last frame ({self.n_frames - 1})"
        clash = self.find_overlap(start, end, ignore)
        if clash is not None:
            return start, end, label, f"[{start}-{end}] overlaps segment {self.describe(clash)}"
        return start, end, label, None

    # ---------------------------------------------------- edits (each one is undoable)
    def add(self, start, end, label, note="") -> tuple[bool, str, int | None]:
        start, end, label, err = self._validate(start, end, label)
        if err:
            return False, "Rejected: " + err, None
        self.push_undo()
        seg = Segment(start, end, label, clean_note(note))
        self.items.append(seg)
        self._sort()
        i = self.items.index(seg)
        return True, f"Added {self.describe(i)} ({seg.n_frames} frames)", i

    def update(self, index: int, start, end, label, note="") -> tuple[bool, str]:
        if not 0 <= index < len(self.items):
            return False, f"no segment #{index + 1}"
        start, end, label, err = self._validate(start, end, label, ignore=index)
        if err:
            return False, "Rejected: " + err
        self.push_undo()
        seg = self.items[index]
        seg.start, seg.end, seg.label, seg.note = start, end, label, clean_note(note)
        self._sort()
        return True, f"Updated {self.describe(self.items.index(seg))}"

    def delete(self, index: int) -> tuple[bool, str]:
        if not 0 <= index < len(self.items):
            return False, f"no segment #{index + 1}"
        desc = self.describe(index)
        self.push_undo()
        del self.items[index]
        return True, f"Deleted {desc}"

    # ---------------------------------------------------- queries
    def index_at(self, frame: int) -> int | None:
        for i, s in enumerate(self.items):
            if s.start <= frame <= s.end:
                return i
        return None

    def label_at(self, frame: int) -> str | None:
        i = self.index_at(frame)
        return None if i is None else self.items[i].label

    def counts(self) -> dict[str, tuple[int, int]]:
        """label -> (number of segments, number of frames)."""
        out: dict[str, list[int]] = {}
        for s in self.items:
            c = out.setdefault(s.label, [0, 0])
            c[0] += 1
            c[1] += s.n_frames
        return {k: (v[0], v[1]) for k, v in out.items()}

    def overlapping_pairs(self) -> list[tuple[int, int]]:
        return [(i, i + 1) for i in range(len(self.items) - 1) if self.items[i + 1].start <= self.items[i].end]

    # ---------------------------------------------------- undo
    def snapshot(self) -> list[Segment]:
        return [s.copy() for s in self.items]

    def restore(self, snap: list[Segment]) -> None:
        self.items = [s.copy() for s in snap]
        self._sort()

    def push_undo(self) -> None:
        self._undo.append(self.snapshot())

    def can_undo(self) -> bool:
        return bool(self._undo)

    def undo(self) -> bool:
        if not self._undo:
            return False
        self.restore(self._undo.pop())
        return True

    def clear_history(self) -> None:
        self._undo.clear()


# ============================================================ CSV / JSON files (no GUI)
def write_csv_atomic(path: Path, fieldnames: list[str], rows: list) -> None:
    """Write rows (lists or dicts) to a temp file in the same folder, then os.replace() it over `path`."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            if rows and isinstance(rows[0], dict):
                w = csv.DictWriter(f, fieldnames=fieldnames, restval="", extrasaction="ignore")
                w.writeheader()
                w.writerows(rows)
            else:
                w = csv.writer(f)
                w.writerow(fieldnames)
                w.writerows(rows)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(6):            # Windows: antivirus / indexer can hold the target for a moment
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _read_csv_dicts(path: Path) -> tuple[list[str], list[dict]]:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:          # saved by Excel in the Windows code page
        text = raw.decode("cp1252", errors="replace")
    r = csv.DictReader(text.splitlines())
    fields = [f for f in (r.fieldnames or []) if f]
    rows = [{k: (v if v is not None else "") for k, v in row.items() if k} for row in r]
    return fields, rows


def sec(frame: int, fps: float) -> str:
    return f"{round(frame / fps, 3):.3f}" if fps and fps > 0 else ""


def annotation_rows(video_id: str, annotator: str, segments, fps: float) -> list[list]:
    return [[video_id, s.start, s.end, s.label, annotator, s.note, s.n_frames, sec(s.start, fps), sec(s.end, fps)]
            for s in segments]


def write_annotations(path: Path, video_id: str, annotator: str, segments, fps: float) -> None:
    write_csv_atomic(path, ANNOT_FIELDS, annotation_rows(video_id, annotator, segments, fps))


def write_export(path: Path, annotator: str, segments) -> None:
    write_csv_atomic(path, EXPORT_FIELDS, [[s.start, s.end, s.label, annotator, s.note] for s in segments])


def read_segments_csv(path: Path) -> tuple[list[Segment], int]:
    """Read an annotations or export CSV -> (segments, number of unreadable rows skipped)."""
    _, rows = _read_csv_dicts(path)
    out, skipped = [], 0
    for row in rows:
        try:
            a, b = int(float(row["start_frame"])), int(float(row["end_frame"]))
        except (KeyError, ValueError, TypeError):
            skipped += 1
            continue
        label = sanitize_name(row.get("label", ""))
        if not label:
            skipped += 1
            continue
        a, b = min(a, b), max(a, b)
        out.append(Segment(a, b, label, clean_note(row.get("notes", ""))))
    out.sort(key=lambda s: (s.start, s.end))
    return out, skipped


def upsert_manifest(path: Path, video_id: str, info: dict) -> None:
    """Insert or update one video's row. Only keys in `info` are overwritten; every other column
    (including extra columns added by hand) is kept."""
    path = Path(path)
    fields, rows = list(MANIFEST_FIELDS), []
    if path.exists():
        old_fields, rows = _read_csv_dicts(path)
        fields += [f for f in old_fields if f not in fields]
    for row in rows:
        if row.get("video_id") == video_id:
            row.update({k: str(v) for k, v in info.items()})
            break
    else:
        rows.append({"video_id": video_id, **{k: str(v) for k, v in info.items()}})
    write_csv_atomic(path, fields, rows)


def load_config(path: Path) -> dict:
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(path: Path, cfg: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def annotations_path(data_dir: Path, video_id: str, annotator: str) -> Path:
    return Path(data_dir) / "annotations" / f"{video_id}__{annotator}.csv"


def export_path(data_dir: Path, video_id: str) -> Path:
    return Path(data_dir) / "export_pipeline" / f"{video_id}.csv"


def manifest_path(data_dir: Path) -> Path:
    return Path(data_dir) / "videos_manifest.csv"


def fit_size(w: int, h: int, max_w: int = DISPLAY_W, max_h: int = DISPLAY_H) -> tuple[int, int]:
    s = min(max_w / w, max_h / h)
    return max(1, int(round(w * s))), max(1, int(round(h * s)))


# ============================================================ video frames (no GUI)
class FrameSource:
    """Frame-accurate random access by 0-based index with an LRU cache of display-sized RGB frames."""

    BACK_CHUNK = 20        # stepping back onto an uncached frame decodes this many frames before it too
    GRAB_AHEAD = 12        # small forward jumps decode forward instead of seeking

    def __init__(self, path, display=(DISPLAY_W, DISPLAY_H), cache_size=CACHE_FRAMES):
        self.path = str(path)
        self.cap = cv2.VideoCapture(self.path)
        if not self.cap.isOpened():
            raise IOError(f"OpenCV cannot open {self.path}")
        self.width = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        self.height = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        fps = float(self.cap.get(cv2.CAP_PROP_FPS) or 0)
        self.fps_known = math.isfinite(fps) and 0 < fps < 1000
        self.fps = fps if self.fps_known else 30.0
        self.pos = 0                                   # index the next cap.read() returns
        self.cache: OrderedDict[int, object] = OrderedDict()
        self.cache_size = cache_size
        self.seek_fallbacks = 0
        self.n = self._true_count(int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0))
        self._reopen()
        if self.n <= 0 or self.width <= 0:
            raise IOError(f"no readable frames in {self.path}")
        self.disp_w, self.disp_h = fit_size(self.width, self.height, *display)

    def _true_count(self, n: int) -> int:
        """The container's frame count can be off by a few; make sure frame n-1 exists and n does not."""
        if n > 0:
            for k in range(n - 1, max(-1, n - 61), -1):          # walk back to the last decodable frame
                self._seek(k)
                if self.cap.grab():
                    self.pos = k + 1
                    c = k + 1
                    while self.cap.grab():                       # more frames than the header said?
                        c += 1
                    return c
        self._seek(0)                                            # unknown count: count by decoding
        c = 0
        while self.cap.grab():
            c += 1
        return c

    def _reopen(self) -> None:
        """Fresh capture at frame 0 (some backends cannot seek once they have hit the end of the file)."""
        self.cap.release()
        self.cap = cv2.VideoCapture(self.path)
        self.pos = 0

    def _seek(self, idx: int) -> None:
        self.cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        self.pos = idx
        got = self.cap.get(cv2.CAP_PROP_POS_FRAMES)
        if idx > 0 and abs(got - idx) >= 1:      # backend landed elsewhere: restart earlier and decode forward
            self.seek_fallbacks += 1
            start = max(0, idx - 60)
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, start)
            if start == 0:
                self._reopen()
            self.pos = idx
            for _ in range(idx - start):
                if not self.cap.grab():
                    break

    def _read(self, idx: int):
        if idx != self.pos:
            if self.pos < idx <= self.pos + self.GRAB_AHEAD:
                while self.pos < idx and self.cap.grab():
                    self.pos += 1
            else:
                self._seek(idx)
        ok, frame = self.cap.read()
        if not ok and 0 <= idx < self.n:                 # retry once from a fresh capture
            self._reopen()
            if idx:
                self._seek(idx)
            ok, frame = self.cap.read()
        self.pos = idx + 1 if ok else -1
        return frame if ok else None

    def _to_display(self, frame):
        interp = cv2.INTER_AREA if frame.shape[1] > self.disp_w else cv2.INTER_LINEAR
        small = cv2.resize(frame, (self.disp_w, self.disp_h), interpolation=interp)
        return cv2.cvtColor(small, cv2.COLOR_BGR2RGB)

    def _put(self, idx, img):
        self.cache[idx] = img
        self.cache.move_to_end(idx)
        while len(self.cache) > self.cache_size:
            self.cache.popitem(last=False)

    def get(self, idx: int):
        """Display-sized RGB frame `idx` (numpy array) or None if it cannot be decoded."""
        idx = max(0, min(int(idx), self.n - 1))
        if idx in self.cache:
            self.cache.move_to_end(idx)
            return self.cache[idx]
        # stepping backwards onto an uncached frame: decode a chunk before it so the next steps are instant
        if 0 < self.pos - 1 - idx <= self.BACK_CHUNK + 1 or (idx < self.pos and idx + 1 in self.cache):
            start = max(0, idx - self.BACK_CHUNK)
            while start in self.cache and start < idx:
                start += 1
            self._seek(start)
            img = None
            for k in range(start, idx + 1):
                ok, frame = self.cap.read()
                if not ok:
                    self.pos = -1
                    return None
                img = self._to_display(frame)
                self._put(k, img)
            self.pos = idx + 1
            self.cache.move_to_end(idx)
            return img
        frame = self._read(idx)
        if frame is None:
            return None
        img = self._to_display(frame)
        self._put(idx, img)
        return img

    def read_full(self, idx: int):
        """Full-resolution BGR frame (no cache), for tests and tools."""
        return self._read(idx)

    def release(self):
        self.cap.release()
        self.cache.clear()


# ============================================================ GUI
PALETTE = ["#4e9af1", "#f28e2b", "#59c25a", "#e15759", "#b07aa1", "#2bc4c4", "#edc948", "#ff9da7",
           "#9c755f", "#8cd17d"]
GREY = "#9e9e9e"
SPEEDS = ["0.25", "0.5", "1", "2", "4"]


def _open_path(path: Path) -> None:
    """Open a file or folder with the system's default program."""
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # noqa: S606 (local file only)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Badminton footwork frame-range annotator")
    p.add_argument("video", nargs="?", help="video to open at start")
    p.add_argument("--video-id", help="video_id for that video (skips the question)")
    p.add_argument("--annotator", help="annotator name (saved as the default)")
    p.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="output folder (default: annotation_data/)")
    p.add_argument("--classes", default=str(DEFAULT_CLASSES_FILE), help="classes file (default: classes.txt)")
    return p.parse_args(argv)


class App:
    def __init__(self, root, args, on_ready=None):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.root, self.args, self._on_ready = root, args, on_ready
        self.data_dir = Path(args.data_dir)
        self.classes_file = Path(args.classes)
        self.config_file = self.data_dir / "annotator_config.json"
        self.config = load_config(self.config_file)
        self.annotator = ""
        self.classes = load_classes(self.classes_file)
        self.src: FrameSource | None = None
        self.video_id = ""
        self.video_path = ""
        self.segs = Segments()
        self.cur = 0
        self.pending: int | None = None
        self.playing = False
        self.speed = 1.0
        self._play_job = None
        self._play_t0 = 0.0
        self._play_f0 = 0
        self._seek_target: int | None = None
        self._seek_job = None
        self.selected: int | None = None        # index into self.segs
        self.photo = None
        self.dialog = None                      # the open modal dialog (used by tests)
        self.last_status = ""
        self.render_count = 0
        self._build_ui()
        self._bind_keys()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(50, self._startup)

    # ---------------------------------------------------- layout
    def _build_ui(self):
        tk, ttk, root = self.tk, self.ttk, self.root
        root.title("Footwork annotator")
        from tkinter import font as tkfont
        self.ui_scale = max(1.0, float(root.tk.call("tk", "scaling")) / (96 / 72))   # 1.5 on a 150 % display
        line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        style = ttk.Style(root)
        style.configure("Treeview", rowheight=line + 6)
        self.disp_w, self.disp_h = DISPLAY_W, DISPLAY_H
        outer = ttk.Frame(root, padding=6)
        outer.pack(fill="both", expand=True)
        left = ttk.Frame(outer)
        left.pack(side="left", fill="y")
        right = ttk.Frame(outer, padding=(8, 0, 0, 0))
        right.pack(side="left", fill="both", expand=True)

        # info lines
        info = ttk.Frame(left)
        info.pack(fill="x")
        self.lbl_video = ttk.Label(info, text="No video - click 'Open video'", font=("Segoe UI", 10, "bold"))
        self.lbl_video.pack(side="left")
        self.lbl_warn = tk.Label(info, text="", fg="white", bg="#c0392b", font=("Segoe UI", 9, "bold"))
        info2 = ttk.Frame(left)
        info2.pack(fill="x")
        self.lbl_pos = ttk.Label(info2, text="", font=("Consolas", 10))
        self.lbl_pos.pack(side="left")
        info3 = ttk.Frame(left)
        info3.pack(fill="x")
        self.lbl_cover = tk.Label(info3, text="", font=("Segoe UI", 10), anchor="w")
        self.lbl_cover.pack(side="left")
        self.lbl_pending = tk.Label(info3, text="", font=("Segoe UI", 10), fg="#1e7b1e", anchor="e")
        self.lbl_pending.pack(side="right")

        self.canvas = tk.Canvas(left, width=DISPLAY_W, height=DISPLAY_H, bg="black", highlightthickness=0)
        self.canvas.pack(anchor="w")
        self.img_item = self.canvas.create_image(DISPLAY_W // 2, DISPLAY_H // 2, anchor="center")
        self.canvas_text = self.canvas.create_text(DISPLAY_W // 2, DISPLAY_H // 2, fill="#bbbbbb",
                                                   font=("Segoe UI", 14), text="Open a video to start (button below)")
        self.canvas.bind("<Button-1>", lambda e: self.canvas.focus_set())

        self.TL_W, self.TL_H = DISPLAY_W, 34
        self.timeline = tk.Canvas(left, width=self.TL_W, height=self.TL_H, bg="#2b2b2b", highlightthickness=0,
                                  cursor="hand2")
        self.timeline.pack(pady=(4, 0), anchor="w")
        self.timeline.bind("<Button-1>", self._timeline_click)
        self.timeline.bind("<B1-Motion>", self._timeline_click)

        # transport controls
        ctl = ttk.Frame(left)
        ctl.pack(fill="x", pady=(6, 0))
        self._btn(ctl, "Open video", self.open_video_dialog).pack(side="left", padx=(0, 10))
        for text, fn in [("|<", self.first), ("-10", lambda: self.step(-10)), ("-1", lambda: self.step(-1))]:
            self._btn(ctl, text, fn, width=4).pack(side="left", padx=1)
        self.btn_play = self._btn(ctl, "Play", self.toggle_play, width=7)
        self.btn_play.pack(side="left", padx=1)
        for text, fn in [("+1", lambda: self.step(1)), ("+10", lambda: self.step(10)), (">|", self.last)]:
            self._btn(ctl, text, fn, width=4).pack(side="left", padx=1)
        ttk.Label(ctl, text="  Speed").pack(side="left")
        self.speed_var = tk.StringVar(value="1")
        for s in SPEEDS:
            ttk.Radiobutton(ctl, text=f"{s}x", value=s, variable=self.speed_var, takefocus=0,
                            command=lambda: self.set_speed(float(self.speed_var.get()))).pack(side="left")
        ttk.Label(ctl, text="  Go to").pack(side="left")
        self.goto_var = tk.StringVar()
        self.goto_entry = ttk.Entry(ctl, textvariable=self.goto_var, width=8)
        self.goto_entry.pack(side="left")
        self.goto_entry.bind("<Return>", lambda e: self.goto_from_box())
        self._btn(ctl, "Go", self.goto_from_box, width=3).pack(side="left", padx=1)

        self.status_lbl = tk.Label(left, text="", anchor="w", justify="left", font=("Segoe UI", 10),
                                   wraplength=DISPLAY_W)
        self.status_lbl.pack(fill="x", pady=(6, 0))
        self.counts_frame = ttk.LabelFrame(left, text="Counts per class (segments / frames)", padding=4)
        self.counts_frame.pack(fill="x", pady=(6, 0))

        # right panel
        row = ttk.Frame(right)
        row.pack(fill="x")
        self.lbl_annot = ttk.Label(row, text="Annotator: -", font=("Segoe UI", 10, "bold"))
        self.lbl_annot.pack(side="left")
        self._btn(row, "Change...", self.change_annotator).pack(side="right")

        self.cls_frame = ttk.LabelFrame(right, text="Classes (key)", padding=4)
        self.cls_frame.pack(fill="x", pady=(6, 0))
        self.cls_buttons: list = []
        self.cls_box = ttk.Frame(self.cls_frame)
        self.cls_box.pack(fill="x")
        row = ttk.Frame(self.cls_frame)
        row.pack(fill="x", pady=(4, 0))
        self._btn(row, "Edit classes.txt", self.edit_classes).pack(side="left")
        self._btn(row, "Reload classes", self.reload_classes).pack(side="left", padx=4)

        row = ttk.Frame(right)
        row.pack(fill="x", pady=(6, 0))
        ttk.Label(row, text="Note for next label:").pack(side="left")
        self.note_var = tk.StringVar()
        self.note_entry = ttk.Entry(row, textvariable=self.note_var)
        self.note_entry.pack(side="left", fill="x", expand=True, padx=(4, 0))

        lf = ttk.LabelFrame(right, text="Segments (click a row to jump to its start)", padding=4)
        lf.pack(fill="both", expand=True, pady=(6, 0))
        cols = ("n", "start", "end", "len", "label", "note")
        self.tree = ttk.Treeview(lf, columns=cols, show="headings", height=9, selectmode="browse", takefocus=0)
        for c, text, w, anchor in [("n", "#", 28, "e"), ("start", "start", 44, "e"), ("end", "end", 44, "e"),
                                   ("len", "len", 36, "e"), ("label", "label", 130, "w"), ("note", "note", 100, "w")]:
            self.tree.heading(c, text=text)
            self.tree.column(c, width=int(w * self.ui_scale), minwidth=int(24 * self.ui_scale), anchor=anchor,
                             stretch=(c == "note"))
        sb = ttk.Scrollbar(lf, orient="vertical", command=self.tree.yview, takefocus=0)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.bind("<ButtonRelease-1>", self._tree_click)

        row = ttk.Frame(right)
        row.pack(fill="x", pady=(4, 0))
        self._btn(row, "Delete", self.delete_selected).pack(side="left")
        self._btn(row, "Edit...", self.edit_selected).pack(side="left", padx=4)
        self._btn(row, "Undo", self.undo).pack(side="left")
        row = ttk.Frame(right)
        row.pack(fill="x", pady=(4, 0))
        self._btn(row, "Save + export", self.save_export).pack(side="left")
        self._btn(row, "Open data folder", self.open_data_folder).pack(side="left", padx=4)


        self._build_class_buttons()
        self._refresh_counts()
        self._fit_to_screen()
        self._tag_widgets(root)
        self.canvas.focus_set()

    def _fit_to_screen(self):
        """Shrink the video area if the window would not fit on this screen (small laptops, high scaling)."""
        root = self.root
        root.update_idletasks()
        over_h = root.winfo_reqheight() - (root.winfo_screenheight() - int(90 * self.ui_scale))
        over_w = root.winfo_reqwidth() - (root.winfo_screenwidth() - 20)
        if over_h <= 0 and over_w <= 0:
            return
        h = min(self.disp_h - max(over_h, 0), int((self.disp_w - max(over_w, 0)) * DISPLAY_H / DISPLAY_W))
        h = max(240, h)
        self.disp_w, self.disp_h = int(h * DISPLAY_W / DISPLAY_H), h
        self.canvas.configure(width=self.disp_w, height=self.disp_h)
        self.canvas.coords(self.img_item, self.disp_w // 2, self.disp_h // 2)
        self.canvas.coords(self.canvas_text, self.disp_w // 2, self.disp_h // 2)
        self.TL_W = self.disp_w
        self.timeline.configure(width=self.TL_W)
        self.status_lbl.configure(wraplength=self.disp_w)

    def _btn(self, parent, text, fn, width=None):
        b = self.ttk.Button(parent, text=text, takefocus=0, command=lambda: self._run_cmd(fn))
        if width:
            b.configure(width=width)
        return b

    def _run_cmd(self, fn):
        fn()
        if self.dialog is None:
            self.canvas.focus_set()      # never leave keyboard focus on a button

    # ---------------------------------------------------- keys
    def _bind_keys(self):
        """Shortcut keys live on the 'AppKeys' bind tag, which every non-text widget gets first, and return
        'break' so a focused button or list can never act on Space/arrows itself. Entries don't get the tag,
        so typing in them is left alone."""
        root = self.root

        def bind(seq, fn):
            root.bind_class("AppKeys", seq, lambda e: (fn(), "break")[1])

        bind("<space>", self.toggle_play)
        for seq, d in [("<Left>", -1), ("<Right>", 1), ("<Shift-Left>", -10), ("<Shift-Right>", 10),
                       ("<Control-Left>", -100), ("<Control-Right>", 100), ("<Up>", 30), ("<Down>", -30),
                       ("<Control-Shift-Left>", -100), ("<Control-Shift-Right>", 100)]:
            bind(seq, lambda d=d: self.step(d))
        bind("<Home>", self.first)
        bind("<End>", self.last)
        for k in ("s", "S"):
            bind(f"<Key-{k}>", self.mark_start)
        bind("<Escape>", self.cancel_pending)
        for i in range(10):
            key = str((i + 1) % 10)
            bind(f"<Key-{key}>", lambda i=i: self.commit_index(i))
            bind(f"<KP_{key}>", lambda i=i: self.commit_index(i))
        bind("<Delete>", self.delete_selected)
        for k in ("z", "Z"):
            bind(f"<Control-{k}>", self.undo)
        for k in ("s", "S"):
            bind(f"<Control-{k}>", self.save_export)
            root.bind_class("TEntry", f"<Control-{k}>", lambda e: (self.save_export(), "break")[1])
        root.bind_class("TEntry", "<Escape>", self._entry_escape, add="+")

    def _entry_escape(self, e):
        """Esc in a main-window text box hands the keyboard back to the video; in a dialog it cancels."""
        if e.widget.winfo_toplevel() is self.root:
            self.canvas.focus_set()
            return "break"
        return None

    def _tag_widgets(self, w):
        if w.winfo_class() not in ("TEntry", "Entry", "Text", "TCombobox", "TSpinbox", "Spinbox"):
            tags = w.bindtags()
            if "AppKeys" not in tags:
                w.bindtags(("AppKeys",) + tuple(tags))
        for child in w.winfo_children():
            if not isinstance(child, self.tk.Toplevel):
                self._tag_widgets(child)

    # ---------------------------------------------------- startup / annotator
    def _startup(self):
        name = sanitize_name(self.args.annotator or "") or sanitize_name(self.config.get("annotator", ""))
        while not name:
            ans = self.ask_text("Annotator", "Your name (letters, digits, _ and - only).\n"
                                "It goes into the file names and the 'annotator' column.", "")
            if ans is None:
                name = "unnamed"
                self.set_status("No annotator name given: using 'unnamed'. Click 'Change...' to set it.", "err")
                break
            name = sanitize_name(ans)
        self._set_annotator(name)
        if not self.classes:
            self.set_status(f"{self.classes_file.name} has no classes: click 'Edit classes.txt', add some, "
                            "then 'Reload classes'.", "err")
        if self.args.video:
            self.open_video(self.args.video, self.args.video_id)
        if self._on_ready:
            self._on_ready(self)

    def _set_annotator(self, name):
        self.annotator = name
        self.config["annotator"] = name
        try:
            save_config(self.config_file, self.config)
        except OSError as e:
            self.set_status(f"Could not save {self.config_file}: {e}", "err")
        self.lbl_annot.configure(text=f"Annotator: {name}")

    def change_annotator(self, name=None):
        if name is None:
            ans = self.ask_text("Change annotator", "Annotator name (letters, digits, _ and - only):", self.annotator)
            if ans is None:
                return
            name = ans
        name = sanitize_name(name)
        if not name:
            self.set_status("Annotator name must contain letters or digits.", "err")
            return
        if name == self.annotator:
            return
        self.pause()
        if self.src:
            self.save_all(export=True)
        self._set_annotator(name)
        if self.src:
            self._load_segments()
            self._refresh_all()
        self.set_status(f"Annotator is now '{name}'" + (f": loaded {len(self.segs)} segments for {self.video_id}."
                                                         if self.src else "."), "ok")

    # ---------------------------------------------------- dialogs
    def ask_text(self, title, prompt, initial=""):
        """Small modal text dialog; returns the text or None if cancelled."""
        tk, ttk = self.tk, self.ttk
        d = tk.Toplevel(self.root)
        d.title(title)
        d.transient(self.root)
        d.resizable(False, False)
        ttk.Label(d, text=prompt, justify="left").pack(padx=12, pady=(12, 4), anchor="w")
        var = tk.StringVar(value=initial)
        e = ttk.Entry(d, textvariable=var, width=40)
        e.pack(padx=12, fill="x")
        e.select_range(0, "end")
        result = {"value": None}

        def ok(*_):
            result["value"] = var.get()
            d.destroy()

        def cancel(*_):
            d.destroy()

        row = ttk.Frame(d)
        row.pack(pady=10)
        ttk.Button(row, text="OK", command=ok).pack(side="left", padx=4)
        ttk.Button(row, text="Cancel", command=cancel).pack(side="left", padx=4)
        e.bind("<Return>", ok)
        d.bind("<Escape>", cancel)
        d.protocol("WM_DELETE_WINDOW", cancel)
        d.var, d.entry, d.ok, d.cancel = var, e, ok, cancel
        self._center(d)
        self.dialog = d
        d.wait_visibility()
        d.grab_set()
        e.focus_set()
        self.root.wait_window(d)
        self.dialog = None
        self.canvas.focus_set()
        return result["value"]

    def _center(self, d):
        self.root.update_idletasks()
        d.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - d.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - d.winfo_reqheight()) // 3
        d.geometry(f"+{max(0, x)}+{max(0, y)}")

    # ---------------------------------------------------- video
    def open_video_dialog(self):
        from tkinter import filedialog
        start = self.config.get("last_dir") or str(Path.home())
        path = filedialog.askopenfilename(
            parent=self.root, title="Open video", initialdir=start,
            filetypes=[("Videos", "*.mp4 *.mov *.avi *.mkv *.m4v *.mts *.webm *.MP4 *.MOV"), ("All files", "*.*")])
        if path:
            self.open_video(path)

    def open_video(self, path, video_id=None):
        self.pause()
        path = Path(path)
        try:
            src = FrameSource(path, display=(self.disp_w, self.disp_h))
        except Exception as e:          # noqa: BLE001 - any decode problem is shown, not raised
            self.set_status(f"Cannot open {path.name}: {e}", "err")
            return False
        default = sanitize_name(path.stem) or "video"
        if video_id is None:
            video_id = self.ask_text("Video ID", f"video_id for {path.name}\n(letters, digits, _ and - only; "
                                     "use the same id to resume earlier labels):", default)
            if video_id is None:
                src.release()
                self.set_status("Open cancelled.", "info")
                return False
        vid = sanitize_name(video_id) or default
        if self.src:
            self.save_all(export=True)
            self.src.release()
        self.src, self.video_id, self.video_path = src, vid, str(path)
        self.config["last_dir"] = str(path.parent)
        save_config(self.config_file, self.config)
        try:
            upsert_manifest(manifest_path(self.data_dir), vid, {
                "filename": path.name, "fps": round(src.fps, 3) if src.fps_known else "", "width": src.width,
                "height": src.height, "n_frames": src.n})
        except OSError as e:
            self.set_status(f"Could not update videos_manifest.csv (open in Excel?): {e}", "err")
        self.cur, self.pending, self.selected = 0, None, None
        self.canvas.itemconfigure(self.canvas_text, text="")
        loaded = self._load_segments()
        if src.height > src.width:
            self.lbl_warn.configure(text=f"  PORTRAIT video ({src.width}x{src.height}): please record in "
                                         f"LANDSCAPE  ")
            self.lbl_warn.pack(side="right")
        else:
            self.lbl_warn.pack_forget()
        name = path.name if len(path.name) < 60 else path.name[:57] + "..."
        self.lbl_video.configure(text=f"video_id: {vid}    ({name}, {src.width}x{src.height})")
        self.root.title(f"Footwork annotator - {vid}")
        self._refresh_all()
        msg = f"Opened {path.name}: {src.n} frames at {src.fps:.3f} fps."
        if loaded:
            msg += f" Resumed {loaded} segments from {annotations_path(self.data_dir, vid, self.annotator).name}."
        if not src.fps_known:
            msg += " WARNING: the file has no frame rate; assuming 30 fps for times."
        self.set_status(msg, "ok")
        return True

    def _load_segments(self) -> int:
        p = annotations_path(self.data_dir, self.video_id, self.annotator)
        items, skipped = (read_segments_csv(p) if p.exists() else ([], 0))
        self.segs = Segments(items, n_frames=self.src.n if self.src else None)
        self.selected = None
        problems = []
        if skipped:
            problems.append(f"{skipped} unreadable rows skipped")
        if self.segs.overlapping_pairs():
            problems.append("the file has overlapping segments: fix them with Edit/Delete")
        if self.src and any(s.end >= self.src.n for s in self.segs):
            problems.append("some segments end past the last frame")
        if problems:
            self.root.after(10, lambda: self.set_status(f"{p.name}: " + "; ".join(problems), "err"))
        return len(self.segs)

    # ---------------------------------------------------- navigation
    def goto(self, idx):
        if not self.src:
            return
        self.cur = max(0, min(int(idx), self.src.n - 1))
        if self.playing:
            self._play_f0, self._play_t0 = self.cur, time.perf_counter()
        self._render()

    def step(self, d):
        self.goto(self.cur + d)

    def first(self):
        self.goto(0)

    def last(self):
        if self.src:
            self.goto(self.src.n - 1)

    def goto_from_box(self):
        txt = self.goto_var.get().strip()
        try:
            self.goto(int(float(txt)))
        except ValueError:
            self.set_status(f"'Go to' needs a frame number, got '{txt}'.", "err")
        self.canvas.focus_set()

    def _timeline_click(self, e):
        self.canvas.focus_set()
        if not self.src:
            return
        frac = min(max(e.x / self.TL_W, 0.0), 0.999999)
        self._seek_target = int(frac * self.src.n)
        if self._seek_job is None:                 # coalesce drag events
            self._seek_job = self.root.after(15, self._do_seek)

    def _do_seek(self):
        self._seek_job = None
        if self._seek_target is not None:
            t, self._seek_target = self._seek_target, None
            self.goto(t)

    # ---------------------------------------------------- playback
    def toggle_play(self):
        if self.playing:
            self.pause()
        else:
            self.play()

    def play(self):
        if not self.src or self.playing:
            return
        if self.cur >= self.src.n - 1:
            self.cur = 0
        self.playing = True
        self.btn_play.configure(text="Pause")
        self._play_f0, self._play_t0 = self.cur, time.perf_counter()
        self._tick()

    def pause(self):
        if self._play_job is not None:
            self.root.after_cancel(self._play_job)
            self._play_job = None
        if self.playing:
            self.playing = False
            self.btn_play.configure(text="Play")
            self._update_info()

    def set_speed(self, s):
        self.speed = float(s)
        self.speed_var.set(f"{self.speed:g}")
        if self.playing:
            self._play_f0, self._play_t0 = self.cur, time.perf_counter()
        self.set_status(f"Speed {self.speed:g}x", "info")

    def _tick(self):
        self._play_job = None
        if not self.playing or not self.src:
            return
        rate = self.src.fps * self.speed
        target = self._play_f0 + int((time.perf_counter() - self._play_t0) * rate)
        if target >= self.src.n - 1:
            self.cur = self.src.n - 1
            self._render()
            self.pause()
            return
        if target != self.cur:            # frames in between are skipped when decoding can't keep up
            self.cur = target
            self._render()
        due = self._play_t0 + (target + 1 - self._play_f0) / rate
        self._play_job = self.root.after(max(1, int((due - time.perf_counter()) * 1000)), self._tick)

    # ---------------------------------------------------- labelling
    def mark_start(self):
        if not self.src:
            return
        self.pending = self.cur
        self.set_status(f"Start marked at frame {self.cur}. Go to the last frame and press a class key.", "info")
        self._draw_head()
        self._update_info()

    def cancel_pending(self):
        if self.pending is not None:
            self.pending = None
            self.set_status("Pending start cancelled.", "info")
            self._draw_head()
            self._update_info()

    def commit_index(self, i):
        if not self.src:
            return
        if i >= len(self.classes):
            self.set_status(f"No class on key {(i + 1) % 10} (classes.txt has {len(self.classes)}).", "err")
            return
        self.commit(self.classes[i])

    def commit(self, label):
        if not self.src:
            self.set_status("Open a video first.", "err")
            return
        if self.pending is None:
            self.set_status("Press S at the movement's first frame first (no start marked).", "err")
            return
        ok, msg, idx = self.segs.add(self.pending, self.cur, label, self.note_var.get())
        if ok:
            self.pending = None
            self.note_var.set("")
            self.selected = None
            self.autosave()
            self._refresh_all()
        self.set_status(msg, "ok" if ok else "err")

    def _selected_or_current(self):
        if self.selected is not None and self.selected < len(self.segs):
            return self.selected
        return self.segs.index_at(self.cur)

    def delete_selected(self):
        i = self._selected_or_current()
        if i is None:
            self.set_status("Select a segment in the list (or stand inside one) to delete it.", "err")
            return
        ok, msg = self.segs.delete(i)
        if ok:
            self.selected = None
            self.autosave()
            self._refresh_all()
        self.set_status(msg + ("  (Ctrl+Z to undo)" if ok else ""), "ok" if ok else "err")

    def undo(self):
        if self.segs.undo():
            self.selected = None
            self.autosave()
            self._refresh_all()
            self.set_status("Undone.", "ok")
        else:
            self.set_status("Nothing to undo.", "info")

    def edit_selected(self):
        i = self._selected_or_current()
        if i is None:
            self.set_status("Select a segment in the list (or stand inside one) to edit it.", "err")
            return
        self.pause()
        EditDialog(self, i)

    def apply_edit(self, i, start, end, label, note) -> tuple[bool, str]:
        ok, msg = self.segs.update(i, start, end, label, note)
        if ok:
            self.selected = None
            self.autosave()
            self._refresh_all()
            self.set_status(msg, "ok")
        return ok, msg

    # ---------------------------------------------------- classes
    def class_colour(self, label):
        if label in self.classes:
            return PALETTE[self.classes.index(label) % len(PALETTE)]
        return GREY

    def _build_class_buttons(self):
        tk = self.tk
        for b in self.cls_buttons:
            b.destroy()
        self.cls_buttons = []
        if not self.classes:
            lbl = tk.Label(self.cls_box, text="classes.txt is empty: edit it, then Reload.", fg="#c0392b")
            lbl.pack(anchor="w")
            self.cls_buttons.append(lbl)
        ncol = 1 if len(self.classes) <= 7 else 2
        for c in range(2):
            self.cls_box.columnconfigure(c, weight=1 if c < ncol else 0, uniform="cls" if ncol == 2 else "")
        for i, name in enumerate(self.classes):
            key = str((i + 1) % 10) if i < 10 else " "
            b = tk.Button(self.cls_box, text="", anchor="w", takefocus=0, relief="raised", bd=1,
                          bg=self.class_colour(name), activebackground=self.class_colour(name),
                          font=("Segoe UI", 10 if ncol == 1 else 9), padx=6, pady=0,
                          command=lambda n=name: self._run_cmd(lambda: self.commit(n)))
            b.key, b.name = key, name
            b.grid(row=i // ncol if ncol == 2 else i, column=i % ncol if ncol == 2 else 0, sticky="ew", padx=1, pady=1)
            self.cls_buttons.append(b)
        self._tag_widgets(self.cls_box)
        self._update_class_buttons()

    def _update_class_buttons(self):
        counts = self.segs.counts()
        for b in self.cls_buttons:
            if hasattr(b, "name"):
                n = counts.get(b.name, (0, 0))[0]
                b.configure(text=f" {b.key}   {b.name}   ({n})")

    def reload_classes(self):
        self.classes = load_classes(self.classes_file)
        self._build_class_buttons()
        self._refresh_all()
        if self.classes:
            self.set_status(f"Reloaded {len(self.classes)} classes from {self.classes_file.name}.", "ok")
        else:
            self.set_status(f"{self.classes_file.name} has no classes.", "err")

    def edit_classes(self):
        ensure_classes_file(self.classes_file)
        try:
            _open_path(self.classes_file)
            self.set_status(f"Opened {self.classes_file} - save it, then click 'Reload classes'.", "info")
        except OSError as e:
            self.set_status(f"Could not open {self.classes_file}: {e}", "err")

    # ---------------------------------------------------- saving
    def autosave(self) -> bool:
        if not self.src:
            return False
        p = annotations_path(self.data_dir, self.video_id, self.annotator)
        try:
            write_annotations(p, self.video_id, self.annotator, self.segs, self.src.fps)
            return True
        except OSError as e:
            self.set_status(f"AUTOSAVE FAILED for {p.name} (is it open in Excel?): {e}", "err")
            return False

    def save_all(self, export=True) -> bool:
        ok = self.autosave()
        if export and self.src:
            p = export_path(self.data_dir, self.video_id)
            try:
                write_export(p, self.annotator, self.segs)
            except OSError as e:
                self.set_status(f"EXPORT FAILED for {p.name}: {e}", "err")
                ok = False
        return ok

    def save_export(self):
        if not self.src:
            self.set_status("Open a video first.", "err")
            return
        if self.save_all(export=True):
            self.set_status(f"Saved {annotations_path(self.data_dir, self.video_id, self.annotator).name} and "
                            f"exported export_pipeline/{self.video_id}.csv ({len(self.segs)} segments).", "ok")

    def open_data_folder(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            _open_path(self.data_dir)
        except OSError as e:
            self.set_status(f"Could not open {self.data_dir}: {e}", "err")

    def on_close(self):
        self.pause()
        if self.src:
            self.save_all(export=True)
            self.src.release()
        self.root.destroy()

    # ---------------------------------------------------- drawing
    def set_status(self, msg, kind="info"):
        self.last_status = msg
        colour = {"ok": "#1e7b1e", "err": "#c0392b", "info": "#222222"}.get(kind, "#222222")
        self.status_lbl.configure(text=msg, fg=colour)
        if kind == "err":
            self.root.bell()

    def _render(self):
        if not self.src:
            return
        img = self.src.get(self.cur)
        if img is None:
            self.set_status(f"Could not decode frame {self.cur}.", "err")
        else:
            from PIL import Image, ImageTk
            self.photo = ImageTk.PhotoImage(Image.fromarray(img))
            self.canvas.itemconfigure(self.img_item, image=self.photo)
            self.render_count += 1
        self._draw_head()
        self._update_info()

    def _update_info(self):
        if not self.src:
            self.lbl_pos.configure(text="")
            return
        n, fps = self.src.n, self.src.fps
        self.lbl_pos.configure(text=f"frame {self.cur} / {n} total (0-{n - 1})    t = {self.cur / fps:8.3f} s    "
                                    f"fps {fps:.3f}    speed {self.speed:g}x{'    PLAYING' if self.playing else ''}")
        i = self.segs.index_at(self.cur)
        if i is None:
            self.lbl_cover.configure(text="Current frame: unlabelled (= other)", fg="#555555")
        else:
            s = self.segs[i]
            self.lbl_cover.configure(text=f"Current frame is in segment #{i + 1}: {s.label} [{s.start}-{s.end}]",
                                     fg="black" if s.label in self.classes else GREY)
        if self.pending is None:
            self.lbl_pending.configure(text="Press S at a movement's first frame", fg="#555555")
        else:
            a, b = sorted((self.pending, self.cur))
            self.lbl_pending.configure(text=f"START at {self.pending}: press 1-9/0 to label [{a}-{b}] "
                                            f"({b - a + 1} fr), Esc cancels", fg="#1e7b1e")

    def _x(self, frame):
        return frame / self.src.n * self.TL_W

    def _draw_timeline(self):
        c = self.timeline
        c.delete("all")
        c.create_rectangle(0, 0, self.TL_W, self.TL_H, fill="#2b2b2b", outline="")
        if not self.src:
            return
        for i, s in enumerate(self.segs):
            x0, x1 = self._x(s.start), self._x(s.end + 1)
            if x1 - x0 < 2:
                x1 = x0 + 2
            c.create_rectangle(x0, 4, x1, self.TL_H - 4, fill=self.class_colour(s.label),
                               outline="white" if i == self.selected else "", width=2)
        self._draw_head()

    def _draw_head(self):
        c = self.timeline
        c.delete("head")
        if not self.src:
            return
        if self.pending is not None:
            a, b = sorted((self.pending, self.cur))
            c.create_rectangle(self._x(a), 1, self._x(b + 1), self.TL_H - 1, outline="#00e000", width=1,
                               dash=(2, 2), tags="head")
            x = self._x(self.pending + 0.5)
            c.create_line(x, 0, x, self.TL_H, fill="#00e000", width=2, dash=(4, 3), tags="head")
        x = self._x(self.cur + 0.5)
        c.create_line(x, 0, x, self.TL_H, fill="#ff2020", width=2, tags="head")

    def _refresh_all(self):
        self._refresh_tree()
        self._refresh_counts()
        self._update_class_buttons()
        self._draw_timeline()
        self._render() if self.src else self._update_info()

    def _refresh_tree(self):
        t = self.tree
        t.delete(*t.get_children())
        for lab in set(s.label for s in self.segs) | set(self.classes):
            col = self.class_colour(lab)
            t.tag_configure("L_" + lab, foreground=GREY if col == GREY else "black",
                            background="#eeeeee" if col == GREY else _tint(col))
        for i, s in enumerate(self.segs):
            t.insert("", "end", iid=str(i), values=(i + 1, s.start, s.end, s.n_frames, s.label, s.note),
                     tags=("L_" + s.label,))
        if self.selected is not None and self.selected < len(self.segs):
            t.selection_set(str(self.selected))
            t.see(str(self.selected))

    def _refresh_counts(self):
        tk = self.tk
        for w in self.counts_frame.winfo_children():
            w.destroy()
        counts = self.segs.counts()
        labels = list(self.classes) + [lab for lab in counts if lab not in self.classes]
        rows = 4
        for k, lab in enumerate(labels):
            r, c = k % rows, (k // rows) * 4
            n, f = counts.get(lab, (0, 0))
            missing = lab not in self.classes
            fg = GREY if missing else "black"
            tk.Label(self.counts_frame, text=" ", bg=self.class_colour(lab), width=1).grid(
                row=r, column=c, padx=(12 if c else 0, 4), pady=0)
            tk.Label(self.counts_frame, text=lab + (" (not in classes.txt)" if missing else ""), fg=fg,
                     anchor="w").grid(row=r, column=c + 1, sticky="w")
            tk.Label(self.counts_frame, text=f"{n} seg", fg=fg, anchor="e").grid(row=r, column=c + 2, sticky="e",
                                                                                padx=(6, 4))
            tk.Label(self.counts_frame, text=f"{f} fr", fg=fg, anchor="e").grid(row=r, column=c + 3, sticky="e")
        total_f = sum(f for _, f in counts.values())
        tk.Label(self.counts_frame, text=f"Total: {len(self.segs)} segments, {total_f} labelled frames"
                 + (f" of {self.src.n} ({100 * total_f / self.src.n:.0f} %); the rest counts as 'other'"
                    if self.src else ""), fg="#555555").grid(row=rows, column=0, columnspan=12, sticky="w")
        self._tag_widgets(self.counts_frame)

    def _tree_click(self, e):
        row = self.tree.identify_row(e.y)
        self.canvas.focus_set()
        if not row:
            self.selected = None
            self.tree.selection_set(())
            self._draw_timeline()
            return
        self.select_segment(int(row))

    def select_segment(self, i):
        """Select segment i (0-based) in the list and jump to its start."""
        if not 0 <= i < len(self.segs):
            return
        self.selected = i
        self.tree.selection_set(str(i))
        self.tree.see(str(i))
        self._draw_timeline()
        self.goto(self.segs[i].start)


def _tint(hex_colour, amount=0.65):
    r, g, b = (int(hex_colour[k:k + 2], 16) for k in (1, 3, 5))
    r, g, b = (int(v + (255 - v) * amount) for v in (r, g, b))
    return f"#{r:02x}{g:02x}{b:02x}"


class EditDialog:
    """Edit start / end / label / note of one segment; validated (range + overlap) before it is applied."""

    def __init__(self, app: App, index: int):
        tk, ttk = app.tk, app.ttk
        self.app, self.index = app, index
        s = app.segs[index]
        d = self.win = tk.Toplevel(app.root)
        d.title(f"Edit segment #{index + 1}")
        d.transient(app.root)
        d.resizable(False, False)
        f = ttk.Frame(d, padding=12)
        f.pack()
        self.start = tk.StringVar(value=str(s.start))
        self.end = tk.StringVar(value=str(s.end))
        self.label = tk.StringVar(value=s.label)
        self.note = tk.StringVar(value=s.note)
        labels = list(app.classes) + ([s.label] if s.label not in app.classes else [])
        ttk.Label(f, text="Start frame").grid(row=0, column=0, sticky="w")
        ttk.Entry(f, textvariable=self.start, width=12).grid(row=0, column=1, sticky="w", pady=2)
        ttk.Label(f, text="End frame (inclusive)").grid(row=1, column=0, sticky="w")
        ttk.Entry(f, textvariable=self.end, width=12).grid(row=1, column=1, sticky="w", pady=2)
        ttk.Label(f, text="Label").grid(row=2, column=0, sticky="w")
        ttk.Combobox(f, textvariable=self.label, values=labels, state="readonly", width=22).grid(
            row=2, column=1, sticky="w", pady=2)
        ttk.Label(f, text="Note").grid(row=3, column=0, sticky="w")
        ttk.Entry(f, textvariable=self.note, width=34).grid(row=3, column=1, sticky="w", pady=2)
        last = app.src.n - 1 if app.src else "?"
        ttk.Label(f, text=f"Frames 0-{last}; segments may not overlap.", foreground="#555555").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.err = tk.Label(f, text="", fg="#c0392b", wraplength=int(330 * app.ui_scale), justify="left",
                            height=2, anchor="nw")
        self.err.grid(row=5, column=0, columnspan=2, sticky="w")
        row = ttk.Frame(f)
        row.grid(row=6, column=0, columnspan=2, pady=(8, 0))
        ttk.Button(row, text="OK", command=self.ok).pack(side="left", padx=4)
        ttk.Button(row, text="Cancel", command=self.cancel).pack(side="left", padx=4)
        d.bind("<Return>", lambda e: self.ok())
        d.bind("<Escape>", lambda e: self.cancel())
        d.protocol("WM_DELETE_WINDOW", self.cancel)
        app._center(d)
        app.dialog = self
        d.wait_visibility()
        d.grab_set()

    def ok(self):
        try:
            a, b = int(self.start.get().strip()), int(self.end.get().strip())
        except ValueError:
            self.err.configure(text="Start and end must be whole frame numbers.")
            return False
        ok, msg = self.app.apply_edit(self.index, a, b, self.label.get(), self.note.get())
        if not ok:
            self.err.configure(text=msg)
            return False
        self._close()
        return True

    def cancel(self):
        self._close()

    def _close(self):
        self.win.grab_release()
        self.win.destroy()
        self.app.dialog = None
        self.app.canvas.focus_set()


def run_gui(argv=None, on_ready=None, on_start=None):
    """Start the annotator window. Test hooks: on_start(app) runs before the main loop (before the startup
    dialogs), on_ready(app) once the annotator is set and the command-line video is open."""
    import tkinter as tk
    args = parse_args(argv)
    if sys.platform.startswith("win"):
        try:                                      # sharp text on scaled Windows displays
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:                         # noqa: BLE001
            pass
    root = tk.Tk()
    app = App(root, args, on_ready=on_ready)
    if on_start:
        on_start(app)
    root.mainloop()
    return app


if __name__ == "__main__":
    run_gui()
