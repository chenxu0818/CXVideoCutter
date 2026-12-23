# CXVideoCutter

[简体中文](README.zh-CN.md) | English

![Build Status](https://github.com/chenxu0818/CXVideoCutter/actions/workflows/build-macos.yml/badge.svg)

![Release](https://img.shields.io/github/v/release/chenxu0818/CXVideoCutter)

A cross-platform video editing tool built on FFmpeg and PySide6. It focuses on lossless multi-segment cutting and merging, with video / audio / subtitle / chapter track management, multiple languages and themes. Released builds bundle a streamlined FFmpeg / FFprobe, so no separate installation is needed.

> Original-resolution mode uses `-c:v copy` to copy the video stream directly: fast and lossless, but cut boundaries are limited by the source keyframes. For frame-accurate cuts, use the 720p / 1080p / 4K re-encode modes (H.264, CRF 18).

## Features

- Recording health check and repair: opening a video uses the cached health-check result to prompt for repair directly without asking again; files without a cached result are asked whether to run a check. Checking detects common IPTV/DVB recording issues (timestamp gaps, non-zero start time, non-monotonic DTS, incomplete audio tracks, transport errors, duration mismatch). When losslessly repairable issues are found, a dialog explains them and asks whether to repair. Repair only rewrites timestamps — picture and sound are never re-encoded — and the repaired file is opened automatically. Choosing "No" opens the original file directly. The File menu also offers a manual repair entry for any video.
- Online update: the Help menu "Update" checks GitHub for the latest release, downloads the matching build for Windows x64, Windows ARM64 or macOS Apple Silicon, verifies its official SHA256 and offers to open the new version; "Skip this version" is also supported.
- Multi-segment selection: add segments with the In / Out buttons or by dragging on the timeline. Supports frame-step, 1-second and 30-second seeking. Timeline dragging creates segments of at least 60 seconds (other selection methods are not restricted) to avoid accidental picks.
- Frame strip: the number of preview frames adapts to the window size. Once keyframe scanning finishes, each thumbnail shows a real keyframe with its timestamp down to milliseconds; clicking a frame seeks to it.
- Volume control: preview playback supports volume adjustment and mute.
- Fixed layout: the video preview fills the available height, the frame strip can be collapsed to enlarge the video area, the right panel is fixed at 280px, and there is no horizontal drag handle between the panels.
- Playback controls: play / pause, stop and mute are icon-only buttons (no text), following the CXPurePlayer design.
- Lossless export: at original resolution the video, audio and subtitle streams are copied without re-encoding — the fastest option. In merge mode, cut boundaries snap to keyframes and the trailing B-frame is trimmed so joined segments play without a hitch.
- Output file: specify the full output path (with a default filename) in the export settings and rename it before exporting; existing target files are listed for overwrite confirmation; separate exports append a localized segment suffix (`_part01` in English, `_片段01` in Chinese).
- Re-encode export: 720p / 1080p / 4K use libx264 for video while audio stays copied.
- Export modes: export segments as separate files, or process them and merge into one file; segment processing uses bounded concurrency (default 2, configurable via `CXVC_EXPORT_WORKERS`).
- Container format: keep the source format or choose MKV / MP4.
- Track management: shows video, audio, subtitle and attachment tracks from the main video with export checkboxes; supports adding external audio / subtitle tracks.
- Chapter management: add chapters at time points and export them as FFmetadata; chapter times are remapped when merging.
- Drag and drop: drop a video onto the window to open it; audio / subtitle files dropped at the same time are added as external tracks.
- Trackpad gestures: on macOS, pinch to zoom the timeline and two-finger swipe to scrub / seek; the progress and volume sliders also support two-finger swipes.
- Adaptive UI scaling: explicit DPI awareness and a unified Metrics size source. Auto mode picks a tier from the screen's shorter logical side, manual mode allows 80%–200% fine tuning, changes apply immediately and the window resizes proportionally. The volume slider keeps its fixed size.
- Collapsible panels: the timeline can be collapsed from the icon button next to Zoom In, and the frame strip folds from its own top-right corner; the video preview fills the freed space. The zoom and collapse controls are icon-only with language-aware tooltips, and menu labels have no trailing ellipsis.
- Cross-platform paths: Windows-style paths (drive letters and backslashes) are normalized to native form on macOS / Linux, including settings, dragged files and output paths.
- Languages: Simplified Chinese, Traditional Chinese and English, applied instantly.
- Themes: 7 color schemes, including "Tech Blue" based on the Element Plus palette.
- Persistent settings: output directory, language, theme and the segment-overlap setting are stored locally in `settings.ini`.
- Logging: daily logs under `log/YYYY-MM-DD.log` record export commands, FFmpeg output and errors.
- Safe cancellation: export can be cancelled; the FFmpeg process tree is terminated and temporary files are cleaned up.
- Log retention: Settings has a numeric log-retention field (1–365 days, default 30); expired logs are removed on startup and whenever settings are saved. Viewing and cleaning logs are both available under Settings > Log Cleanup.
- Cache & log cleanup: the Settings menu has "Cache cleanup" and "Log cleanup" entries that list leftover cache (keyframes, health-check results, filmstrips, thumbnails, etc.) and log files in a table with size and date. Plain-text files can be opened directly; every entry can be opened in its folder or removed individually. The dialogs have a fixed size.
- Taskbar progress: on Windows, export progress is shown on the taskbar icon and reset automatically on failure / cancellation.

## Download and install

Current version: **v1.2.1**. Download the build for your platform from [Releases](https://github.com/chenxu0818/CXVideoCutter/releases) (all filenames include the version number):

| Platform              | File                                     | Notes                          |
| ------------------- | -------------------------------------- | ---------------------------- |
| Windows x64         | `CXVideoCutter-v1.2.1-win-x64.exe`     | For 64-bit Windows             |
| Windows ARM64       | `CXVideoCutter-v1.2.1-win-arm64.exe`   | For ARM64 Windows devices      |
| macOS Apple Silicon | `CXVideoCutter-v1.2.1-macos-arm64.zip` | Unzip to get `CXVideoCutter.app` |

On macOS, if Gatekeeper blocks the first launch, right-click the `.app` and choose Open, or allow it in System Settings → Privacy & Security. The release bundle is ad-hoc signed; notarization is still required for distribution to others.

## Quick start

1. Launch CXVideoCutter and open a video from the File menu or the "Open Video" button in the toolbar.
2. Use the Frame / 1 s / 30 s step controls below the preview, or click on the timeline to position the playhead.
3. Click "Set In (I)" and "Set Out (O)", then "Add Segment"; you can also drag directly on the timeline.
4. Check the segment list on the right, select the tracks to export, and add chapters or external audio / subtitles if needed.
5. Open Export Settings, choose export mode, resolution and format, confirm or change the output filename, then click "Start Export".

## Details

### Segments and timeline

- The timeline supports single-click seeking, drag-to-select (at least 60 seconds) and `Ctrl + scroll` to zoom; trackpad pinch also zooms, and two-finger swipe scrubs / seeks.
- Videos can be dropped onto the window; the progress and volume sliders support trackpad two-finger swipes.
- The "Selected Segments" panel on the right shows the first-frame thumbnail, in / out times and duration; double-click the start or end time to seek there, or click the red trash button to delete a segment.
- Disable "Allow Segment Overlap" in Settings to prevent adding overlapping time ranges.

### Tracks and chapters

- Tracks from the main video cannot be physically removed — only unchecked; unchecked tracks are excluded from export.
- External audio / subtitle tracks are exported together with the main video as additional inputs.
- Chapters are managed by time point and automatically renumbered as "Chapter 1 / Chapter 2 …" after edits; only one chapter is allowed per time point.

### Export

- Original resolution: the video stream is copied with no quality loss; subtitles are converted to `mov_text` in MP4 and kept as-is in other containers.
- Re-encode resolution: video uses `libx264 -preset medium -crf 18 -pix_fmt yuv420p`, audio stays copied.
- Merge export first writes temporary files for each segment, then combines them with a concat list and writes remapped chapters.
- Export settings are locked during export so parameters cannot be changed mid-task.

### Settings

- Video output directory: defaults to the program's `output` folder on Windows and `~/Movies/CXVideoCutter` on macOS.
- UI language: Simplified Chinese / Traditional Chinese / English.
- Themes: 7 color schemes; "Tech Blue" is based on the Element Plus palette.
- Allow segment overlap: enabled by default; when disabled, new segments cannot overlap existing ones.

## Screenshots

Main window (English): after opening a video, the menu bar and the "Open Video / Export" buttons are at the top; the left side contains the video preview, frame strip, playback controls (play / stop, progress, precise seeking), in / out point setup and the multi-segment timeline; the right side contains selected segments, track management and chapters.

![Main window](docs/images/01-main-window-en.png)

## Run from source

Requires Python 3.10 or later.

```bash
python -m pip install -r requirements.txt
```

Add `ffmpeg` / `ffprobe` to `PATH`, or place them in a recognized project directory (in packaged builds they can also sit next to the EXE), then run:

```bash
python main.py
```

In source mode, settings and logs are written to the project root: `settings.ini` and `log/`.

## Build

CI builds all three platforms on pushes to `main` and publishes a Release; see `.github/workflows/build-macos.yml`.

Local builds:

- Windows x64: follow the PyInstaller command in the workflow; requires FFmpeg under `build_tools/ffmpeg-install/bin/`.
- Windows ARM64: run `build_tools/arm64/prepare_assets.py` and `build_tools/arm64/build_arm64_exe.py`.
- macOS Apple Silicon: run `bash build_tools/macos/build_macos_app.sh`; the script prepares a Python 3.10+ virtual environment, downloads arm64 FFmpeg and produces the `.app` bundle.

## Project structure

```text
CXVideoCutter/
├── main.py                     # Program entry point
├── app/
│   ├── core/                   # Data models, FFmpeg wrapper, export, settings, i18n, themes, logging
│   ├── ui/                     # Main window, timeline, frame strip, tracks, export, settings UI
│   └── resources/              # App icon
├── build_tools/                # FFmpeg build scripts, Windows x64/ARM64 and macOS packaging
├── docs/images/                # README screenshots
├── .github/workflows/          # Three-platform build and Release workflow
├── LICENSE                     # GPL-3.0-or-later license text
├── THIRD_PARTY_NOTICES.md      # Third-party binary license notes
├── README.md                   # English README (default)
└── README.zh-CN.md             # Simplified Chinese README
```

## License and third-party components

This project is licensed under [GPL-3.0-or-later](LICENSE). The bundled FFmpeg / x264 binaries are built in a GPLv3-compatible way; when redistributing, follow [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Main third-party components:

- [FFmpeg](https://ffmpeg.org/) — audio / video processing core
- [PySide6 / Qt](https://doc.qt.io/qtforpython/) — graphical interface
- [PyInstaller](https://pyinstaller.org/) — single-file packaging

## Contributing

Issues and pull requests are welcome. Before submitting, make sure the code runs on the target platform, and include reproduction steps or logs where possible.
