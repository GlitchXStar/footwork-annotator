"""Drive the REAL annotate.py GUI on this machine and check what it does.

    python tests/gui_drive.py main        # full labelling session (Tk events + real OS keyboard/mouse input)
    python tests/gui_drive.py resume      # reopen the same video/annotator after 'main' and check the labels
    python tests/gui_drive.py portrait | 4k | short | oneframe | emptyclasses

Screenshots go to tests/gui_shots/, outputs to tests/gui_run_data/, a result list to tests/gui_shots/<mode>.json.
OS-level input (SendInput) is only sent while the annotator window is the foreground window.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import shutil
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import annotate as A  # noqa: E402
from make_test_videos import decode_index  # noqa: E402

SHOTS = HERE / "gui_shots"
DATA = HERE / "gui_run_data"
VIDEOS = HERE / "videos"
user32 = ctypes.windll.user32 if sys.platform.startswith("win") else None
if user32:
    user32.WindowFromPoint.argtypes = [ctypes.wintypes.POINT]
    user32.WindowFromPoint.restype = ctypes.wintypes.HWND
    user32.GetAncestor.argtypes = [ctypes.wintypes.HWND, ctypes.c_uint]
    user32.GetAncestor.restype = ctypes.wintypes.HWND
    user32.GetForegroundWindow.restype = ctypes.wintypes.HWND


class Driver:
    def __init__(self, mode):
        self.mode = mode
        self.results: list[dict] = []
        self.app: A.App | None = None
        SHOTS.mkdir(exist_ok=True)

    # ---------------------------------------------------- helpers
    def check(self, name, cond, detail=""):
        self.results.append({"test": name, "pass": bool(cond), "detail": str(detail)})
        print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)

    def shot(self, name):
        from PIL import ImageGrab
        r = self.app.root
        r.update()
        x, y = r.winfo_rootx(), r.winfo_rooty()
        w, h = r.winfo_width(), r.winfo_height()
        img = ImageGrab.grab(bbox=(x - 8, y - 32, x + w + 8, y + h + 8), all_screens=True)
        img.save(SHOTS / f"{self.mode}_{name}.png")

    def focus_widget(self):
        a = self.app
        return a.root.focus_get() or a.root.focus_lastfor() or a.root

    def key(self, seq):
        """Generate a key press on the widget that has keyboard focus (what a real key press would hit)."""
        w = self.focus_widget()
        w.event_generate(seq, when="now")
        self.app.root.update()

    def click(self, widget, x=None, y=None):
        widget.update_idletasks()
        x = widget.winfo_width() // 2 if x is None else x
        y = widget.winfo_height() // 2 if y is None else y
        for ev in ("<Enter>", "<Motion>", "<ButtonPress-1>", "<ButtonRelease-1>"):
            widget.event_generate(ev, x=x, y=y, when="now")
        self.app.root.update()

    def button(self, text):
        def walk(w):
            for c in w.winfo_children():
                try:
                    if c.winfo_class() in ("TButton", "Button") and c.cget("text").strip().startswith(text):
                        return c
                except Exception:  # noqa: BLE001
                    pass
                r = walk(c)
                if r is not None:
                    return r
            return None
        b = walk(self.app.root)
        assert b is not None, f"button {text!r} not found"
        return b

    def answer_dialog(self, text, delay=400, use_ok=True):
        """Answer the next modal ask_text dialog by typing into its entry (run before the blocking call)."""
        def go():
            d = self.app.dialog
            if d is None or not hasattr(d, "entry"):
                self.app.root.after(100, go)
                return
            self.shot(f"dialog_{d.title().replace(' ', '_')}")
            d.var.set(text)
            if use_ok:
                d.entry.event_generate("<Return>", when="now")
            else:
                d.cancel()
        self.app.root.after(delay, go)

    def shown_index(self):
        a = self.app
        img = a.src.cache.get(a.cur)
        return None if img is None else decode_index(img)

    def frame_ok(self, name, expect):
        got = self.shown_index()
        self.check(name, self.app.cur == expect and got == expect, f"cur={self.app.cur} shown={got} expect={expect}")

    # ---------------------------------------------------- OS-level input (Windows)
    def hwnd(self):
        return int(self.app.root.wm_frame(), 16)

    def foreground_ok(self):
        return user32 is not None and (user32.GetAncestor(user32.GetForegroundWindow(), 2) or 0) == self.hwnd()

    def bring_front(self):
        r = self.app.root
        r.deiconify()
        r.lift()
        r.attributes("-topmost", True)
        r.focus_force()
        r.update()
        if not self.foreground_ok() and user32:
            user32.keybd_event(0x12, 0, 0, 0)        # Alt tap: lets a background process take the foreground
            user32.keybd_event(0x12, 0, 2, 0)
            user32.SetForegroundWindow(self.hwnd())
            r.update()
        time.sleep(0.2)
        r.update()
        return self.foreground_ok()

    def os_keys(self, *vks):
        """Press keys together (e.g. SHIFT, RIGHT) with SendInput-style keybd_event; only if we are in front."""
        if not self.foreground_ok():
            raise RuntimeError("annotator is not the foreground window: refusing to send keys")
        ext = {0x25, 0x26, 0x27, 0x28, 0x24, 0x23, 0x2E}
        for vk in vks:
            user32.keybd_event(vk, 0, 1 if vk in ext else 0, 0)
        for vk in reversed(vks):
            user32.keybd_event(vk, 0, (1 if vk in ext else 0) | 2, 0)
        self.settle(0.12)

    def os_click(self, widget, dx=None, dy=None):
        widget.update_idletasks()
        x = widget.winfo_rootx() + (widget.winfo_width() // 2 if dx is None else dx)
        y = widget.winfo_rooty() + (widget.winfo_height() // 2 if dy is None else dy)
        user32.SetCursorPos(x, y)
        pt = ctypes.wintypes.POINT(x, y)
        if (user32.GetAncestor(user32.WindowFromPoint(pt), 2) or 0) != self.hwnd():
            raise RuntimeError("something else is on top of the annotator: refusing to click")
        user32.mouse_event(2, 0, 0, 0, 0)
        user32.mouse_event(4, 0, 0, 0, 0)
        self.settle(0.15)

    def settle(self, sec):
        end = time.perf_counter() + sec
        while time.perf_counter() < end:
            self.app.root.update()
            time.sleep(0.01)

    # ---------------------------------------------------- run
    def start(self, argv, script):
        self.script = script

        def on_start(app):
            self.app = app
            app.root.geometry("+0+0")
            app.root.attributes("-topmost", True)
            pre = getattr(self, "pre_ready", None)
            if pre:
                pre()

        def on_ready(app):
            self.gen = self.script()
            app.root.after(300, self.step)

        A.run_gui(argv, on_ready=on_ready, on_start=on_start)
        out = SHOTS / f"{self.mode}.json"
        out.write_text(json.dumps(self.results, indent=1), encoding="utf-8")
        n_fail = sum(not r["pass"] for r in self.results)
        print(f"== {self.mode}: {len(self.results) - n_fail} passed, {n_fail} failed")
        return n_fail

    def step(self):
        try:
            delay = next(self.gen)
            self.app.root.after(delay or 1, self.step)
        except StopIteration:
            self.app.on_close()
        except Exception as e:  # noqa: BLE001
            self.check("driver exception", False, f"{e!r}\n{traceback.format_exc()}")
            try:
                self.shot("exception")
            finally:
                self.app.on_close()


# ======================================================================== scenarios
def main_session(d: Driver):
    if DATA.exists():
        shutil.rmtree(DATA)
    video = VIDEOS / "test_h264.mp4"

    def pre():   # the first-launch annotator question, answered with a name that needs sanitising
        d.answer_dialog("Test User!", delay=600)
    d.pre_ready = pre

    def script():
        a = d.app
        d.check("annotator asked on first launch and sanitised", a.annotator == "Test_User", a.annotator)
        d.check("annotator remembered in json", A.load_config(DATA / "annotator_config.json").get("annotator")
                == "Test_User")
        d.check(f"window fits the screen ({a.root.winfo_width()}x{a.root.winfo_height()} on "
                f"{a.root.winfo_screenwidth()}x{a.root.winfo_screenheight()}, video area {a.disp_w}x{a.disp_h})",
                a.root.winfo_height() + 40 <= a.root.winfo_screenheight() and a.root.winfo_width()
                <= a.root.winfo_screenwidth())
        d.shot("01_empty")
        d.answer_dialog("rally 1 (test)")
        a.open_video(video)                                   # blocks until the video_id dialog is answered
        yield 200
        d.check("video_id with spaces sanitised", a.video_id == "rally_1_test", a.video_id)
        d.check("video opened 300 frames", a.src and a.src.n == 300, a.src and a.src.n)
        d.frame_ok("opens at frame 0", 0)
        man = (DATA / "videos_manifest.csv").read_text(encoding="utf-8")
        d.check("manifest row written on open", "rally_1_test,test_h264.mp4,,,,30.0,640,360,300" in man, man)
        d.shot("02_opened")

        # ---- keyboard navigation (Tk key events on the focused widget)
        for _ in range(5):
            d.key("<Right>")
        d.frame_ok("Right x5", 5)
        d.key("<Shift-Right>")
        d.frame_ok("Shift+Right = +10", 15)
        d.key("<Control-Right>")
        d.frame_ok("Ctrl+Right = +100", 115)
        d.key("<Down>")
        d.frame_ok("Down = -30", 85)
        d.key("<Up>")
        d.frame_ok("Up = +30", 115)
        d.key("<Control-Left>")
        d.frame_ok("Ctrl+Left = -100", 15)
        d.key("<Shift-Left>")
        d.frame_ok("Shift+Left = -10", 5)
        d.key("<Left>")
        d.frame_ok("Left = -1", 4)
        d.key("<End>")
        d.frame_ok("End", 299)
        d.key("<Right>")
        d.frame_ok("Right at last frame stays", 299)
        for k in range(298, 280, -1):                         # step backwards
            d.key("<Left>")
        d.frame_ok("18 steps back from the end", 281)
        d.key("<Home>")
        d.frame_ok("Home", 0)
        d.key("<Left>")
        d.frame_ok("Left at frame 0 stays", 0)

        # ---- labelling with keys
        a.goto(10)
        d.key("<Key-s>")
        d.check("S marks pending start", a.pending == 10, a.pending)
        a.goto(40)
        a.note_var.set('fast, "deep" lunge')
        d.shot("03_pending")
        d.key("<Key-1>")
        d.check("key 1 commits [10,40] forward_lunge with note",
                [(s.start, s.end, s.label, s.note) for s in a.segs] == [(10, 40, "forward_lunge", 'fast, "deep" lunge')],
                [(s.start, s.end, s.label) for s in a.segs])
        d.check("note box cleared after commit", a.note_var.get() == "")
        d.check("pending cleared after commit", a.pending is None)
        a.goto(60)
        d.key("<Key-S>")                                     # capital S (Caps Lock) also works
        a.goto(50)
        d.key("<Key-2>")
        d.check("reversed range stored as [50,60]", (a.segs[1].start, a.segs[1].end, a.segs[1].label)
                == (50, 60, "backward_chasse"))
        a.goto(35)
        d.key("<Key-s>")
        a.goto(55)
        d.key("<Key-3>")
        d.check("overlap rejected, names the clashing segment", len(a.segs) == 2 and "#1 forward_lunge [10-40]"
                in a.last_status, a.last_status)
        d.check("pending start kept after rejection", a.pending == 35, a.pending)
        d.shot("04_overlap_rejected")
        d.key("<Escape>")
        d.check("Esc cancels pending start", a.pending is None)
        d.key("<Key-4>")
        d.check("class key without start does nothing", len(a.segs) == 2 and "Press S" in a.last_status,
                a.last_status)
        # frame 0 and last frame, one-frame segments
        a.goto(0)
        d.key("<Key-s>")
        a.goto(5)
        d.key("<Key-6>")
        a.goto(299)
        d.key("<Key-s>")
        d.key("<Key-5>")
        d.check("segments at frame 0 and at the last frame", [(s.start, s.end) for s in a.segs][0] == (0, 5)
                and (a.segs[-1].start, a.segs[-1].end) == (299, 299), [(s.start, s.end) for s in a.segs])
        d.key("<Key-7>")
        d.check("key with no class (7 of 6) gives a message", "No class on key 7" in a.last_status, a.last_status)
        # class button click
        a.goto(100)
        d.key("<Key-s>")
        a.goto(130)
        d.click(a.cls_buttons[3])
        d.check("class button click commits split_step [100,130]",
                any((s.start, s.end, s.label) == (100, 130, "split_step") for s in a.segs))
        d.check("focus not left on class button", d.focus_widget() is a.canvas, d.focus_widget())
        n = len(a.segs)
        d.key("<Control-z>")
        d.check("Ctrl+Z undoes the last add", len(a.segs) == n - 1)
        a.goto(100)
        d.key("<Key-s>")
        a.goto(130)
        d.key("<Key-4>")
        d.check("label_at / cover text", "segment #" in a.lbl_cover.cget("text") and "split_step"
                in a.lbl_cover.cget("text"), a.lbl_cover.cget("text"))
        csvp = A.annotations_path(DATA, "rally_1_test", "Test_User")
        d.check("autosaved after every change", len(A.read_segments_csv(csvp)[0]) == len(a.segs))
        d.shot("05_labelled")

        # ---- list: click a row -> jump to its start; edit; delete
        tr = a.tree
        tr.update_idletasks()
        target = next(i for i, s in enumerate(a.segs) if s.label == "split_step")
        bx = tr.bbox(str(target))
        a.goto(200)
        d.click(tr, bx[0] + 20, bx[1] + bx[3] // 2)
        d.check("clicking a row selects it and jumps to its start", a.selected == target and a.cur == 100,
                f"selected={a.selected} cur={a.cur}")
        d.check("focus back on video after list click", d.focus_widget() is a.canvas, d.focus_widget())
        d.key("<Right>")
        d.check("Right after list click moves the video (not the list)", a.cur == 101, a.cur)
        a.edit_selected()
        yield 300
        dlg = a.dialog
        d.check("edit dialog opens", isinstance(dlg, A.EditDialog))
        dlg.start.set("35")
        dlg.end.set("130")
        res = dlg.ok()
        d.shot("06_edit_overlap")
        d.check("edit with overlap rejected inside the dialog", res is False and "overlaps" in dlg.err.cget("text"),
                dlg.err.cget("text"))
        dlg.end.set("400")
        dlg.start.set("100")
        d.check("edit past the end rejected", dlg.ok() is False and "past the last frame" in dlg.err.cget("text"))
        dlg.start.set("x")
        d.check("edit with non-number rejected", dlg.ok() is False)
        dlg.start.set("140")
        dlg.end.set("100")
        dlg.label.set("side_lateral")
        dlg.note.set("edited")
        d.check("valid edit applied (reversed ends swapped)", dlg.ok() is True and any(
            (s.start, s.end, s.label, s.note) == (100, 140, "side_lateral", "edited") for s in a.segs))
        yield 100
        n = len(a.segs)
        a.select_segment(0)
        d.key("<Delete>")
        d.check("Delete key removes the selected segment", len(a.segs) == n - 1 and all(s.start != 0 for s in a.segs))
        d.key("<Control-z>")
        d.check("undo restores the deleted segment", len(a.segs) == n and a.segs[0].start == 0)

        # ---- typing in text boxes must not trigger shortcuts
        a.note_entry.focus_set()
        a.root.update()
        cur, nseg = a.cur, len(a.segs)
        for ks in ("<Key-1>", "<space>", "<Key-s>", "<Right>", "<Key-2>"):
            d.key(ks)
        d.check("keys typed into the note box are text, not shortcuts",
                a.cur == cur and len(a.segs) == nseg and a.pending is None and not a.playing,
                f"cur={a.cur} note={a.note_var.get()!r}")
        d.check("note box received the text", a.note_var.get().replace(" ", "") in ("1s2", "1 s2".replace(" ", "")),
                repr(a.note_var.get()))
        a.note_var.set("")
        d.key("<Escape>")
        d.check("Esc in the note box gives the keys back to the video", d.focus_widget() is a.canvas)
        a.goto_entry.focus_set()
        a.goto_var.set("77")
        d.key("<Return>")
        d.frame_ok("Go to box + Enter", 77)

        # ---- timeline click and drag
        tl = a.timeline
        d.click(tl, a.TL_W // 2, 15)
        yield 80
        d.check("timeline click seeks to ~middle", abs(a.cur - 150) <= 1, a.cur)
        for x in (100, 200, 300, int(a.TL_W * 0.73)):
            tl.event_generate("<B1-Motion>", x=x, y=15, when="now")
        yield 120
        d.check("timeline drag seeks", abs(a.cur - int(int(a.TL_W * 0.73) / a.TL_W * 300)) <= 1, a.cur)
        d.frame_ok("frame after timeline drag is exact", a.cur)

        # ---- focus: a clicked button must not take Space
        a.goto(20)
        d.click(d.button("+1"))
        d.check("+1 button works", a.cur == 21, a.cur)
        d.key("<space>")
        d.check("Space after clicking a button = play (not the button again)", a.playing and a.cur <= 23,
                f"playing={a.playing} cur={a.cur}")
        t0, f0 = time.perf_counter(), a.cur
        d.settle(2.0)
        rate = (a.cur - f0) / (time.perf_counter() - t0)
        d.check("1x playback runs at ~30 fps", 26 <= rate <= 32, f"{rate:.1f} frames/s")
        d.shot("07_playing")
        d.click(a.root.nametowidget(str(a.btn_play.master)).winfo_children()[0]) if False else None
        # speed 4x via the radio button
        radios = [w for w in a.btn_play.master.winfo_children() if w.winfo_class() == "TRadiobutton"]
        d.click(radios[-1])
        d.check("speed radio sets 4x", a.speed == 4.0, a.speed)
        a.goto(0)
        r0 = a.render_count
        t0, f0 = time.perf_counter(), a.cur
        d.settle(1.5)
        adv, rendered = a.cur - f0, a.render_count - r0
        rate = adv / (time.perf_counter() - t0)
        d.check("4x playback keeps real time (~120 frames/s of video)", 105 <= rate <= 125, f"{rate:.1f} video frames/s")
        d.check("4x playback skips frames (renders fewer than it advances)", rendered < adv,
                f"rendered {rendered} for {adv} frames")
        d.key("<space>")
        d.check("Space pauses", not a.playing)
        frozen = a.cur
        d.settle(0.3)
        d.check("paused video does not move", a.cur == frozen)
        d.click(radios[2])
        d.check("speed back to 1x", a.speed == 1.0)
        a.goto(298)
        d.key("<space>")
        d.settle(0.4)
        d.check("playback stops at the last frame", not a.playing and a.cur == 299, f"{a.playing} {a.cur}")
        d.key("<space>")
        d.check("Play at the end restarts from 0", a.playing and a.cur < 10, a.cur)
        d.key("<space>")
        d.settle(0.1)

        # ---- real OS keyboard + mouse (SendInput)
        if d.bring_front():
            a.goto(30)
            d.settle(0.2)
            VK_RIGHT, VK_LEFT, VK_SHIFT, VK_CTRL, VK_SPACE = 0x27, 0x25, 0x10, 0x11, 0x20
            d.os_keys(VK_RIGHT)
            d.check("[OS] Right arrow", a.cur == 31, a.cur)
            d.os_keys(VK_SHIFT, VK_RIGHT)
            d.check("[OS] Shift+Right", a.cur == 41, a.cur)
            d.os_keys(VK_CTRL, VK_RIGHT)
            d.check("[OS] Ctrl+Right", a.cur == 141, a.cur)
            a.goto(200)
            d.os_keys(0x53)                                 # S
            a.goto(220)
            d.os_keys(0x36)                                 # 6 = other
            d.check("[OS] S then 6 commits [200,220] other",
                    any((s.start, s.end, s.label) == (200, 220, "other") for s in a.segs))
            d.os_keys(VK_CTRL, 0x5A)                        # Ctrl+Z
            d.check("[OS] Ctrl+Z undoes it", not any(s.start == 200 for s in a.segs))
            a.goto(50)
            d.os_click(d.button("+10"))
            d.check("[OS] mouse click on +10", a.cur == 60, a.cur)
            d.os_keys(VK_SPACE)
            d.check("[OS] Space after clicking a button plays (button did not keep focus)", a.playing and a.cur < 70,
                    f"playing={a.playing} cur={a.cur}")
            d.os_keys(VK_SPACE)
            d.check("[OS] Space pauses", not a.playing)
            d.os_click(a.timeline, a.TL_W // 4, 15)
            d.settle(0.1)
            want = int((a.TL_W // 4) / a.TL_W * 300)
            d.check("[OS] timeline click", abs(a.cur - want) <= 1, f"{a.cur} vs {want}")
            want_left = a.cur - 1
            d.os_click(a.note_entry, 30)
            d.os_keys(0x31)
            d.os_keys(VK_SPACE)
            d.os_keys(0x53)
            d.check("[OS] typing '1 s' in the note box types text, no shortcut",
                    a.note_var.get().lower() == "1 s" and a.pending is None and not a.playing, repr(a.note_var.get()))
            d.os_keys(0x1B)                                  # Esc -> back to video
            a.note_var.set("")
            d.os_keys(VK_LEFT)
            d.check("[OS] after Esc, Left moves the video again", a.cur == want_left, a.cur)
            tr.update_idletasks()
            bx = tr.bbox("1")
            d.os_click(tr, bx[0] + 30, bx[1] + bx[3] // 2)
            d.check("[OS] clicking list row 2 jumps to its start", a.cur == a.segs[1].start, a.cur)
            d.os_keys(0x28)                                  # Down arrow
            d.check("[OS] Down after list click = video -30 (list does not steal it)",
                    a.cur == max(0, a.segs[1].start - 30) and a.selected == 1, f"cur={a.cur} sel={a.selected}")
        else:
            d.check("[OS] could bring the window to the foreground for real input", False,
                    "skipped real keyboard/mouse tests")
        a.root.attributes("-topmost", True)

        # ---- switching annotator
        before = [(s.start, s.end, s.label) for s in a.segs]
        d.answer_dialog("second annotator")
        a.change_annotator()
        yield 200
        d.check("switch annotator: new name sanitised", a.annotator == "second_annotator", a.annotator)
        d.check("switch annotator: old file saved", [(s.start, s.end, s.label) for s in A.read_segments_csv(csvp)[0]]
                == before)
        d.check("switch annotator: starts empty for the new person", len(a.segs) == 0)
        a.goto(150)
        d.key("<Key-s>")
        a.goto(170)
        d.key("<Key-3>")
        d.shot("08_second_annotator")
        d.answer_dialog("Test_User")
        a.change_annotator()
        yield 200
        d.check("switch back: first annotator's labels reloaded", [(s.start, s.end, s.label) for s in a.segs]
                == before)
        p2 = A.annotations_path(DATA, "rally_1_test", "second_annotator")
        d.check("second annotator has their own file", p2.exists() and len(A.read_segments_csv(p2)[0]) == 1)

        # ---- labels no longer in classes.txt are shown grey
        a.classes = [c for c in a.classes if c != "side_lateral"]
        a._build_class_buttons()
        a._refresh_all()
        a.select_segment(next(i for i, s in enumerate(a.segs) if s.label == "side_lateral"))
        d.check("removed class still listed (grey)", a.lbl_cover.cget("fg") == A.GREY and a.class_colour("side_lateral")
                == A.GREY)
        d.shot("09_removed_class_grey")
        a.reload_classes()
        d.check("Reload classes restores it", "side_lateral" in a.classes)

        d.key("<Control-s>")
        d.check("Ctrl+S saves and exports", (DATA / "export_pipeline" / "rally_1_test.csv").exists()
                and "exported" in a.last_status, a.last_status)
        a.goto(120)
        d.shot("10_final")
        d.final_segments = [(s.start, s.end, s.label, s.note) for s in a.segs]
        (SHOTS / "main_segments.json").write_text(json.dumps(d.final_segments))
        yield 100
    return script


def resume_session(d: Driver):
    video = VIDEOS / "test_h264.mp4"
    expected = [tuple(x) for x in json.loads((SHOTS / "main_segments.json").read_text())]

    def script():
        a = d.app
        d.check("annotator remembered across launches (no question)", a.annotator == "Test_User", a.annotator)
        d.answer_dialog("rally 1 (test)")                    # same id typed again -> resume
        a.open_video(video)
        yield 200
        got = [(s.start, s.end, s.label, s.note) for s in a.segs]
        d.check("resume: same segments after close + reopen", got == expected, f"{got} vs {expected}")
        d.check("resume message shown", "Resumed" in a.last_status, a.last_status)
        d.check("close wrote the export", (DATA / "export_pipeline" / "rally_1_test.csv").exists())
        a.goto(105)
        d.shot("01_resumed")
        yield 50
    return script


def scaling_session(d: Driver, video: Path, video_id: str, expect_portrait: bool):
    def script():
        a = d.app
        t = time.perf_counter()
        ok = a.open_video(video, video_id)
        t_open = time.perf_counter() - t
        yield 100
        d.check(f"opens ({a.src.width}x{a.src.height}) in {t_open:.2f} s", ok and t_open < 10)
        d.check("display fits 960x560 and keeps aspect", a.src.disp_w <= 960 and a.src.disp_h <= 560 and abs(
            a.src.disp_w / a.src.disp_h - a.src.width / a.src.height) < 0.01, f"{a.src.disp_w}x{a.src.disp_h}")
        d.check("portrait warning shown" if expect_portrait else "no portrait warning",
                bool(a.lbl_warn.winfo_ismapped()) == expect_portrait, a.lbl_warn.cget("text"))
        d.shot("01_opened")
        times = {}
        for name, seq in [("step +1", [1] * 20), ("step -1 (cached)", [-1] * 20), ("jump +60", [60]),
                          ("step -1 uncached", [-1] * 10), ("jump to end", ["end"]), ("jump to 0", ["home"])]:
            t = time.perf_counter()
            for s in seq:
                a.last() if s == "end" else a.first() if s == "home" else a.step(s)
                a.root.update()
            times[name] = (time.perf_counter() - t) / len(seq) * 1000
        d.check("stepping/seeking times (ms per action)", times["step -1 (cached)"] < 30,
                ", ".join(f"{k} {v:.0f}" for k, v in times.items()))
        bad = [k for k in [0, 5, 4, 3, a.src.n - 1, a.src.n // 2, a.src.n // 2 - 1, 17] if (a.goto(k) or True)
               and d.shown_index() != k]
        d.check("frames shown are the right frames", not bad, bad)
        a.goto(0)
        r0 = a.render_count
        a.play()
        d.settle(2.0)
        a.pause()
        adv = a.cur
        d.check(f"1x playback keeps real time ({adv / 2:.1f} video frames/s, {(a.render_count - r0) / 2:.1f} drawn/s)",
                24 <= adv / 2 <= 32)
        a.goto(min(40, a.src.n - 1))
        d.shot("02_frame40")
        yield 50
    return script


def tiny_session(d: Driver, video: Path, n_expected: int, vid: str):
    def script():
        a = d.app
        if n_expected == 1:      # stale labels that run past the end of this video: loaded, with a warning
            A.write_annotations(A.annotations_path(DATA, "stale", "edge"), "stale", "edge", [A.Segment(0, 2, "other")], 30)
            a.open_video(video, "stale")
            yield 100
            d.check("labels past the end of the video load with a warning", len(a.segs) == 1
                    and "past the last frame" in a.last_status, a.last_status)
            d.shot("00_stale_warning")
        a.open_video(video, vid)
        yield 100
        d.check(f"tiny video has {n_expected} frames", a.src.n == n_expected, a.src.n)
        last = n_expected - 1
        a.goto(0)
        d.key("<Key-s>")
        a.goto(last)
        d.key("<Key-1>")
        d.check("label whole tiny video [0,last]", [(s.start, s.end) for s in a.segs] == [(0, last)],
                [(s.start, s.end) for s in a.segs] + [a.last_status])
        d.key("<Right>")
        d.key("<Up>")
        d.frame_ok("cannot move past the end", last)
        d.key("<space>")
        d.settle(0.3)
        d.check("play on tiny video stops cleanly", not a.playing)
        d.click(a.timeline, a.TL_W - 1, 10)
        yield 50
        d.check("timeline click at right edge = last frame", a.cur == last, a.cur)
        d.key("<Control-s>")
        rows = (DATA / "export_pipeline" / f"{A.sanitize_name(vid)}.csv").read_text(encoding="utf-8").splitlines()
        d.check("tiny export", rows[1].startswith(f"0,{last},forward_lunge"), rows)
        d.shot("01_tiny")
        yield 50
    return script


def emptyclasses_session(d: Driver, classes_file: Path):
    def script():
        a = d.app
        d.check("empty classes.txt -> message, no class buttons", a.classes == [] and "no classes" in a.last_status,
                a.last_status)
        a.open_video(VIDEOS / "test_mjpg.avi", "empty_classes_test")
        yield 100
        a.goto(5)
        d.key("<Key-s>")
        a.goto(9)
        d.key("<Key-1>")
        d.check("class key with no classes: message, nothing saved", len(a.segs) == 0
                and "No class on key 1" in a.last_status, a.last_status)
        d.shot("01_empty_classes")
        classes_file.write_text("# test\nlunge left\nlunge-right\n", encoding="utf-8")
        a.reload_classes()
        d.key("<Key-2>")
        d.check("after editing + Reload, key 2 = lunge-right works", [(s.start, s.end, s.label) for s in a.segs]
                == [(5, 9, "lunge-right")], a.last_status)
        d.shot("02_reloaded")
        yield 50
    return script


def main(mode):
    d = Driver(mode)
    argv = ["--data-dir", str(DATA)]
    if mode == "main":
        return d.start(argv, main_session(d))
    if mode == "resume":
        return d.start(argv, resume_session(d))
    if mode == "portrait":
        return d.start(argv + ["--annotator", "scaletest"], scaling_session(d, VIDEOS / "test_portrait.mp4",
                                                                          "portrait_test", True))
    if mode == "4k":
        return d.start(argv + ["--annotator", "scaletest"], scaling_session(d, VIDEOS / "test_4k.mp4", "uhd_test",
                                                                          False))
    if mode == "short":
        return d.start(argv + ["--annotator", "edge"], tiny_session(d, VIDEOS / "test_short3.avi", 3, "tiny clip"))
    if mode == "oneframe":
        return d.start(argv + ["--annotator", "edge"], tiny_session(d, VIDEOS / "test_one_frame.avi", 1, "one frame"))
    if mode == "emptyclasses":
        cf = HERE / "gui_run_data" / "empty_classes.txt"
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text("# nothing here\n\n", encoding="utf-8")
        return d.start(argv + ["--annotator", "edge", "--classes", str(cf)], emptyclasses_session(d, cf))
    raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "main"))
