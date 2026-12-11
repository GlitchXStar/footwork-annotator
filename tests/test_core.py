"""Unit tests for the non-GUI parts of annotate.py.
Run: python -m pytest tests -q      or      python tests/test_core.py
"""
import csv
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import annotate as A  # noqa: E402


def _read(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.reader(f))


# ------------------------------------------------------------ Segments
def test_add_and_overlap_rejection():
    s = A.Segments(n_frames=300)
    ok, msg, i = s.add(10, 40, "forward_lunge")
    assert ok and i == 0, msg
    for a, b in [(30, 50), (0, 10), (40, 60), (5, 100), (20, 25)]:
        ok, msg, _ = s.add(a, b, "split_step")
        assert not ok, (a, b)
        assert "#1 forward_lunge [10-40]" in msg, msg
    assert s.add(41, 60, "split_step")[0]           # touching but not overlapping is fine
    assert s.add(0, 9, "other")[0]
    assert [(x.start, x.end) for x in s] == [(0, 9), (10, 40), (41, 60)]


def test_reversed_start_end_swapped():
    s = A.Segments(n_frames=100)
    ok, msg, _ = s.add(50, 20, "side_lateral")
    assert ok, msg
    assert (s[0].start, s[0].end, s[0].n_frames) == (20, 50, 31)


def test_range_validation():
    s = A.Segments(n_frames=100)
    assert not s.add(-1, 5, "x")[0]
    assert not s.add(90, 100, "x")[0]               # 100 is past the last frame (99)
    assert s.add(99, 99, "x")[0]                    # last frame, single-frame segment
    assert s.add(0, 0, "x")[0]                      # frame 0
    assert not s.add(1, 2, "")[0]                   # empty label
    assert not s.add("a", 2, "x")[0]


def test_update_with_overlap():
    s = A.Segments(n_frames=300)
    s.add(10, 20, "a")
    s.add(30, 40, "b")
    ok, msg = s.update(1, 15, 45, "b")             # would cover #1
    assert not ok and "#1 a [10-20]" in msg, msg
    assert (s[1].start, s[1].end) == (30, 40)       # unchanged
    ok, msg = s.update(1, 21, 45, "c", "moved")
    assert ok, msg
    assert (s[1].start, s[1].end, s[1].label, s[1].note) == (21, 45, "c", "moved")
    ok, msg = s.update(0, 25, 22, "a")              # reversed + its own old range ignored
    assert not ok                                    # 22-25 overlaps 21-45
    ok, msg = s.update(0, 5, 0, "a")
    assert ok and (s[0].start, s[0].end) == (0, 5)
    ok, _ = s.update(0, 250, 299, "a")               # update can reorder: now last
    assert ok and s[1].start == 250
    assert not s.update(0, 0, 300, "a")[0]           # past the end
    assert not s.update(7, 0, 1, "a")[0]             # bad index


def test_delete_and_undo():
    s = A.Segments(n_frames=300)
    s.add(10, 20, "a")
    s.add(30, 40, "b")
    s.add(50, 60, "c")
    ok, msg = s.delete(1)
    assert ok and "#2 b [30-40]" in msg
    assert [x.label for x in s] == ["a", "c"]
    assert s.undo()
    assert [x.label for x in s] == ["a", "b", "c"]
    s.update(0, 0, 5, "z")
    assert s.undo() and (s[0].start, s[0].label) == (10, "a")
    assert s.undo() and s.undo() and s.undo()        # back through the three adds
    assert len(s) == 0 and not s.undo()
    assert not s.delete(0)[0]


def test_undo_depth_200_and_rejections_not_recorded():
    s = A.Segments(n_frames=10000)
    for k in range(250):
        s.add(k * 10, k * 10 + 5, "a")
    assert not s.add(0, 3, "a")[0]                   # rejected: no undo entry
    n = 0
    while s.undo():
        n += 1
    assert n == 200 and len(s) == 50


def test_label_at_and_counts():
    s = A.Segments(n_frames=300)
    s.add(10, 20, "a")
    s.add(21, 21, "b")
    s.add(100, 149, "a")
    assert s.label_at(9) is None and s.label_at(10) == "a" and s.label_at(20) == "a"
    assert s.label_at(21) == "b" and s.label_at(22) is None and s.label_at(149) == "a"
    assert s.index_at(100) == 2
    assert s.counts() == {"a": (2, 61), "b": (1, 1)}


def test_snapshot_restore_is_a_copy():
    s = A.Segments()
    s.add(1, 2, "a")
    snap = s.snapshot()
    s.update(0, 5, 6, "b")
    assert snap[0].start == 1
    s.restore(snap)
    assert (s[0].start, s[0].label) == (1, "a")


# ------------------------------------------------------------ names / classes
def test_sanitize():
    assert A.sanitize_name("my video (1).mp4") == "my_video_1_mp4"
    assert A.sanitize_name("  Rally 3 / near-side ") == "Rally_3_near-side"
    assert A.sanitize_name("Gaurav T.") == "Gaurav_T"
    assert A.sanitize_name("___") == "" and A.sanitize_name(None) == ""
    assert A.sanitize_name("forward_lunge") == "forward_lunge"


def test_classes_parsing_and_default_file():
    text = "# comment\n\nforward lunge\n  split_step  \n#other\nsplit_step\nbad!name\n   # indented comment\n"
    assert A.parse_classes(text) == ["forward_lunge", "split_step", "bad_name"]
    assert A.parse_classes("") == [] and A.parse_classes("# only\n\n") == []
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "classes.txt"
        assert A.load_classes(p) == A.DEFAULT_CLASSES          # created on first use
        assert p.exists()
        p.write_text("﻿a\nb\n", encoding="utf-8")         # BOM from Notepad
        assert A.load_classes(p) == ["a", "b"]
        p.write_text("", encoding="utf-8")
        assert A.load_classes(p) == []                         # empty file stays empty (not recreated)


# ------------------------------------------------------------ CSV files
def test_annotation_csv_headers_and_values():
    s = A.Segments(n_frames=300)
    s.add(0, 29, "forward_lunge", 'has, comma and "quotes"')
    s.add(299, 280, "split_step")
    with tempfile.TemporaryDirectory() as d:
        p = A.annotations_path(Path(d), "vid_1", "gaurav")
        A.write_annotations(p, "vid_1", "gaurav", s, 30.0)
        assert p.name == "vid_1__gaurav.csv" and p.parent.name == "annotations"
        rows = _read(p)
        assert rows[0] == ["video_id", "start_frame", "end_frame", "label", "annotator", "notes", "n_frames",
                           "start_sec", "end_sec"]
        assert rows[1] == ["vid_1", "0", "29", "forward_lunge", "gaurav", 'has, comma and "quotes"', "30",
                           "0.000", "0.967"]
        assert rows[2] == ["vid_1", "280", "299", "split_step", "gaurav", "", "20", "9.333", "9.967"]
        assert not list(Path(d, "annotations").glob("*.tmp"))  # temp file gone
        segs, skipped = A.read_segments_csv(p)                  # round trip
        assert skipped == 0 and [(x.start, x.end, x.label, x.note) for x in segs] == [
            (0, 29, "forward_lunge", 'has, comma and "quotes"'), (280, 299, "split_step", "")]
        e = A.export_path(Path(d), "vid_1")
        A.write_export(e, "gaurav", s)
        assert _read(e) == [["start_frame", "end_frame", "label", "annotator", "notes"],
                            ["0", "29", "forward_lunge", "gaurav", 'has, comma and "quotes"'],
                            ["280", "299", "split_step", "gaurav", ""]]


def test_seconds_rounding_other_fps():
    assert A.sec(1, 29.97) == "0.033" and A.sec(100, 59.94) == "1.668" and A.sec(0, 25) == "0.000"


def test_empty_segments_write_header_only():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "a" / "x.csv"
        A.write_annotations(p, "v", "a", A.Segments(), 30)
        assert _read(p) == [A.ANNOT_FIELDS]


def test_resume_from_existing_csv():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "v__a.csv"
        # written by hand / Excel: BOM, reversed row, a junk row, extra column, frame as "12.0"
        p.write_text("﻿video_id,start_frame,end_frame,label,annotator,notes,n_frames,start_sec,end_sec,extra\n"
                     "v,40,30,side lateral,a,\"x, y\",11,1,1,zz\n"
                     "v,12.0,20,forward_lunge,a,,9,,,\n"
                     "v,abc,20,forward_lunge,a,,,,,\n", encoding="utf-8")
        segs, skipped = A.read_segments_csv(p)
        assert skipped == 1
        assert [(x.start, x.end, x.label, x.note) for x in segs] == [(12, 20, "forward_lunge", ""),
                                                                     (30, 40, "side_lateral", "x, y")]
        s = A.Segments(segs, n_frames=300)
        assert not s.add(15, 35, "a")[0] and s.add(21, 29, "a")[0]


def test_manifest_upsert_keeps_manual_columns():
    with tempfile.TemporaryDirectory() as d:
        p = A.manifest_path(Path(d))
        A.upsert_manifest(p, "v1", {"filename": "v1.mp4", "fps": 30.0, "width": 1920, "height": 1080,
                                    "n_frames": 300})
        rows = _read(p)
        assert rows[0] == A.MANIFEST_FIELDS
        assert rows[1] == ["v1", "v1.mp4", "", "", "", "30.0", "1920", "1080", "300", "", "", ""]
        # the user fills manual columns in Excel and adds a column of their own
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(A.MANIFEST_FIELDS + ["court"])
            w.writerow(["v1", "v1.mp4", "s1", "Lee", "drill", "30.0", "1920", "1080", "300", "2.5", "train",
                        "good light, \"pro\"", "court 3"])
        A.upsert_manifest(p, "v2", {"filename": "v2.mov", "fps": 59.94, "width": 1280, "height": 720,
                                    "n_frames": 50})
        A.upsert_manifest(p, "v1", {"filename": "v1_renamed.mp4", "fps": 29.97, "width": 1920, "height": 1080,
                                    "n_frames": 299})
        rows = _read(p)
        assert rows[0] == A.MANIFEST_FIELDS + ["court"]
        assert rows[1] == ["v1", "v1_renamed.mp4", "s1", "Lee", "drill", "29.97", "1920", "1080", "299", "2.5",
                           "train", "good light, \"pro\"", "court 3"]
        assert rows[2] == ["v2", "v2.mov", "", "", "", "59.94", "1280", "720", "50", "", "", "", ""]
        assert len(rows) == 3


def test_manifest_cp1252_from_excel():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "videos_manifest.csv"
        p.write_bytes(",".join(A.MANIFEST_FIELDS).encode() + b"\r\nv1,a.mp4,s,Jos\xe9,,,,,,,,\r\n")
        A.upsert_manifest(p, "v1", {"n_frames": 10})
        rows = _read(p)
        assert rows[1][3] == "José" and rows[1][8] == "10"


def test_config_roundtrip_and_bad_json():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "c.json"
        assert A.load_config(p) == {}
        A.save_config(p, {"annotator": "gaurav"})
        assert A.load_config(p) == {"annotator": "gaurav"}
        p.write_text("{not json", encoding="utf-8")
        assert A.load_config(p) == {}


def test_fit_size():
    assert A.fit_size(1920, 1080) == (960, 540)
    assert A.fit_size(3840, 2160) == (960, 540)
    assert A.fit_size(1080, 1920) == (315, 560)
    assert A.fit_size(640, 480) == (747, 560)


# ------------------------------------------------------------ frames (needs the synthetic videos)
def _videos():
    from make_test_videos import OUT, make_all
    if not (OUT / "test_h264.mp4").exists():
        make_all(OUT)
    return OUT


def _check_frames(path, order):
    from make_test_videos import decode_index
    src = A.FrameSource(path)
    bad = []
    for k in order:
        k = min(k, src.n - 1)
        img = src.get(k)
        if img is None or decode_index(img) != k:
            bad.append((k, None if img is None else decode_index(img)))
    full = src.read_full(min(137, src.n - 1))
    if decode_index(full) != min(137, src.n - 1):
        bad.append(("full", decode_index(full)))
    fallbacks = src.seek_fallbacks
    src.release()
    return src.n, bad, fallbacks


ORDER = ([0, 1, 2, 299, 298, 150, 149, 148, 147, 146, 145, 10, 11, 12, 13, 250, 60, 59, 58, 61, 62, 0, 299]
         + list(range(200, 170, -1)) + list(range(100, 130)) + [5, 295, 7, 290, 120, 119, 240, 241, 30, 29])


def test_frame_accuracy_all_codecs():
    out = _videos()
    names = ["test_mjpg.avi", "test_mp4v.mp4", "test_avc1_cv.mp4", "test_h264.mp4", "test_h264_longgop.mp4",
             "test_h264_offset_audio.mp4", "test_h264_vdelay.mp4", "test_h264_vfr.mp4", "test_hevc.mp4"]
    tested = 0
    for name in names:
        p = out / name
        if not p.exists():
            continue
        n, bad, _ = _check_frames(p, ORDER)
        assert n == 300, (name, n)
        assert not bad, (name, bad)
        tested += 1
    assert tested >= 4


def test_short_videos_and_cache():
    out = _videos()
    n, bad, _ = _check_frames(out / "test_short3.avi", [0, 1, 2, 2, 1, 0, 2])
    assert n == 3 and not bad
    src = A.FrameSource(out / "test_one_frame.avi")
    assert src.n == 1 and src.get(0) is not None and src.get(5) is not None   # clamps to 0
    src.release()
    src = A.FrameSource(out / "test_h264.mp4")
    for k in range(200):
        src.get(k)
    assert len(src.cache) == A.CACHE_FRAMES and min(src.cache) == 200 - A.CACHE_FRAMES
    src.release()


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:  # noqa: BLE001
                fails += 1
                print(f"FAIL {name}: {e!r}")
    sys.exit(1 if fails else 0)
