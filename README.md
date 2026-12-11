# Footwork annotator (`annotate.py`)

A local desktop tool for labelling badminton footwork as frame ranges. Everything stays on this machine.

Needs Python 3.9 or newer with tkinter (included in the python.org installers for Windows and macOS; on Debian/Ubuntu run `sudo apt install python3-tk`).

## Quick start (Windows, PowerShell)
```powershell
git clone https://github.com/GlitchXStar/footwork-annotator.git
cd footwork-annotator
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python annotate.py
```
If PowerShell refuses to run `Activate.ps1`, run this once and try again:
```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

## Quick start (macOS / Linux)
```bash
git clone https://github.com/GlitchXStar/footwork-annotator.git
cd footwork-annotator
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python annotate.py
```

## Start commands
Activate the venv first (`.\.venv\Scripts\Activate.ps1` on Windows, `source .venv/bin/activate` elsewhere), then from the repo folder:
```powershell
python annotate.py                                  # empty window, then click "Open video"
python annotate.py D:\videos\rally1.mp4             # open a video straight away
python annotate.py rally1.mp4 --video-id rally1 --annotator Priya   # skip the prompts
python annotate.py --data-dir D:\labels             # keep labels somewhere other than annotation_data/
python annotate.py --classes my_classes.txt         # use a different class list
```
The first launch asks for your name and remembers it. When you open a video it asks for a `video_id`; the default is the file name, cleaned up. Use the same id again to resume your labels.

## Labelling
1. Step to the movement's **first** frame and press **S**. A dashed green line marks the start.
2. Step to its **last** frame and press the class key (**1-9**, **0** = 10th class) or click the class button.

The segment `[start, current]` is saved straight away. Both ends are inclusive, and frames are 0-based OpenCV indices. Leave gaps unlabelled: the pipeline counts them as "other". Overlapping segments are rejected, and the message names the segment they clash with. Type a note in "Note for next label" before committing if you need one.

## Keys
| Key | Action |
|---|---|
| Space | play / pause |
| Left / Right | 1 frame (Shift: 10, Ctrl: 100) |
| Up / Down | +30 / -30 frames |
| Home / End | first / last frame |
| S | mark start |
| Esc | cancel the pending start (in a text box: give the keys back to the video) |
| 1-9, 0 | commit with that class |
| Delete | delete the selected segment (or the one under the playhead) |
| Ctrl+Z | undo (200 levels) |
| Ctrl+S | save + export |

Keys do nothing while you type in a text box. Click the video, or press Esc, to get them back. You can click or drag on the timeline to seek. Clicking a row in the segment list jumps to its start.

## Classes
These come from `classes.txt` next to the script: one per line, and `#` starts a comment. Use "Edit classes.txt", save the file, then "Reload classes". Labels already in your data that are no longer in the file stay visible in grey.

## Files (`annotation_data/` next to the script)
| File | When | Columns |
|---|---|---|
| `annotations/<video_id>__<annotator>.csv` | after every change | video_id,start_frame,end_frame,label,annotator,notes,n_frames,start_sec,end_sec |
| `export_pipeline/<video_id>.csv` | Save + export, closing the window, switching video/annotator | start_frame,end_frame,label,annotator,notes |
| `videos_manifest.csv` | opening a video | video_id,filename,session,player,type,fps,width,height,n_frames,camera_height_m,split,notes |

- `start_sec` and `end_sec` are `frame / fps`, rounded to 3 decimals. `end_sec` is the time of the last labelled frame.
- In the manifest the tool fills only filename, fps, width, height and n_frames. Your own columns, including extra ones you add, are kept.
- The export is one file per video. The last annotator to save it wins, so keep one person per `video_id` or merge first.
- To feed the pipeline, copy `export_pipeline/<video_id>.csv` to `footwork_pipeline/data/annotations/<video_id>.csv`. It is the same format.
- Files are written atomically (temp file, then rename). If a CSV is open in Excel, Windows locks it and the status line shows "AUTOSAVE FAILED". Close Excel and make any change to save again.

## Tests
```powershell
python tests\make_test_videos.py   # synthetic videos with the frame index burnt in
python tests\test_core.py          # unit tests + frame accuracy (or: python -m pytest tests)
python tests\gui_drive.py main     # drives the real GUI; then: resume, portrait, 4k, short, oneframe, emptyclasses
```
`gui_drive.py` briefly takes over the keyboard and mouse. It only sends input while its own window is in front. Screenshots go to `tests/gui_shots/`.
