# Ember Studio — Dark Studio WebUI (V2)

**Ember Studio** is a local, GPU-accelerated video rendering & audio-to-scene alignment studio built for Windows + NVIDIA NVENC GPUs (tuned for 6 GB VRAM laptops such as GTX 1660 Ti Max-Q / Ryzen 7 4800H). It upgrades single-script rendering into a clean, multi-page dark studio web application powered by **FastAPI**, **WebSockets**, **faster-whisper**, and **FFmpeg**.

---

## How It Works

Ember Studio splits long-form narrated panel/scene video production into dedicated views:

### Production Overview (`/overview`)

- Start here for a guided source-to-screen workflow, quick links to each production tool, and a live snapshot of the render engine, queued projects, and saved analyses.
- Recent queue activity refreshes automatically so failed, waiting, and active projects are easy to spot.

### 1. Whisper Audio-to-Scene Matcher (`/whisper`)
![Whisper Audio-to-Scene Matcher](docs/images/page1_whisper.png)

- **Inputs**: Load a voiceover audio file (`.mp3` / `.wav`), **one or multiple** Scene Images folders, and **one or multiple** optional script/prompts `.txt` files (via multi-file upload, drag-and-drop, or `+ Add` path chips).
- **Audio Sync Range**: Choose a custom `Start` → `End` time window (e.g., `02:00` → `08:30` or `Full Audio`) to slice and sync only the exact audio segment you need.
- **Word-Level Alignment (`whisper_matcher.py`)**: Runs `faster-whisper` (`small` default, `medium` optional) with `word_timestamps=True` and `vad_filter=True` in an isolated child subprocess, then performs monotonic sequence alignment (`>= 2.0s` minimum scene duration, gap-free coverage from `0.00s` to exact audio end).
- **Interactive Timeline**: Displays an amber-to-cyan audio waveform above scrollable scene thumbnails with click-to-adjust start timestamps and confidence badges (green `>= 75%`, amber `< 75%`).
- **6 GB VRAM Safety**: Immediately unloads Whisper and clears CUDA cache (`del model; gc.collect(); torch.cuda.empty_cache()`) before any NVENC rendering begins. Automatically falls back to CPU (`int8`) if CUDA libraries (e.g., `cublas64_12.dll`) are unavailable.

---

### 2. NVENC Multi-Core Render Monitor (`/render`)
![NVENC Multi-Core Render Monitor](docs/images/page2_render.png)

- **Multi-Worker NVENC (`render_engine.py`)**: Defaults to **`max_workers = 5`** (adjustable `1–6`) to render 16:9 1080p (`1920x1080`) Ken Burns motion segments via `h264_nvenc`, stitches them into 25-scene batches with `0.30s` `smoothright` transitions, and muxes the final AAC audio track.
- **Live Telemetry (`/ws/telemetry`)**: Pushes 1-second updates over WebSocket to drive the 4 KPI cards (**Speed `seg/min`**, **Active Workers**, **ETA**, **GPU NVENC % & RAM GB**), glowing Chart.js speed-over-time graph, and per-worker progress rows (`Worker 01`–`Worker 05`).
- **Auto-Heal & Session-Limit Fallback**: Detects FFmpeg NVENC concurrent session or VRAM errors (`OpenEncodeSessionEx failed`, `incompatible client key`, `out of memory`), automatically reduces concurrency by 1 (`5 -> 4`), and retries failed segments seamlessly.

---

### 3. Auto-Render Batch Queue (`/queue`)
![Auto-Render Batch Queue](docs/images/page3_queue.png)

- **Hands-Free Overnight Chaining (`queue_manager.py`)**: Persists jobs to `render_queue.json` and runs a background queue worker thread.
- **Automatic 2-Stage Execution**: When **Auto-Start Next Job When Done** is `ON`, completing a job automatically picks the next `QUEUED` project, runs **Stage 1 (Whisper Sync)** if `matched_timeline.json` does not exist yet, frees VRAM, and launches **Stage 2 (NVENC Render)**.
- **Drag-and-Drop Reordering**: Reorder queued projects directly in the UI, monitor live `RENDERING NOW` speed pills, and click **Open Folder** on `COMPLETED` jobs to open the output directory in Windows Explorer.
- Expand **Task details & source files** to review each job's inputs and settings; retry failed jobs without re-entering their project paths.

---

### 4. Scene Batch Checker (`/checker`)
![Scene Batch Checker](docs/images/page4_checker.png)

- **Automated Panel Audit (`scene_checker.py`)**: Scans **one or multiple `.txt` prompt files** (via multi-file upload, drag-and-drop, or path list) against **one or multiple Scene Images folders** using strict token-boundary `#Tag` matching.
- **Integrity, Aspect Ratio & Duplicate Detection**: Flags missing files, undersized/corrupt images, wrong aspect ratios (`9:16` vs `16:9` auto-detected or manual), and consecutive perceptual duplicates (`dhash`).
- **One-Click Retry Export**: Automatically writes `RETRY_scenes.txt` containing only the missing/flagged prompt blocks, with **Copy Retry Prompts** and **Open Folder** buttons in the UI.

---

### 5. Video Analyzer & Scene Grid (`/analyze`)
![Video Analyzer & Scene Grid](docs/images/page5_analyze.png)

- **Scene Cut & Pacing Detection (`video_analyzer.py`)**: Scans any reference or story video (`.mp4`, `.mkv`, `.mov`, or custom `Start` → `End` window) via FFmpeg scene-change detection (`gt(scene, threshold)`), computing average/median shot duration, cuts-per-minute chart, and classifying cuts into **`FIGHT` / `NORMAL` / `CALM`**.
- **Master Scene Grid (`scene_grid_all.jpg`)**: Extracts a thumbnail for **every** detected scene and compiles a labeled contact-sheet grid (`#Index Timestamp [PACING]`) plus a browsable WebUI grid.
- **Synced Story Audio**: Optionally runs `faster-whisper` (6 GB VRAM safe) on the video's audio track and maps spoken narration directly beneath each scene card, exporting `video_analysis.json` and `VIDEO_ANALYSIS.md`.
- Review duration and pacing totals, filter and search scenes, page through large analyses (24/48/96 scenes per page), and export scene timing, pacing, and transcripts as CSV, JSON, or TXT.

---

### Instagram Video Parts (`/parts`)

- Choose a start and finish time (seconds, `MM:SS`, or `HH:MM:SS`) and split only that range into numbered MP4 clips; blank finish uses the video end. Part length defaults to 90 seconds.
- Re-encodes with FFmpeg H.264/AAC for accurate clip boundaries while preserving the original framing; source files are never modified.
- Shows job progress and generated clip details, can stop an active encode (keeping already completed clips), creates a fresh output folder to avoid overwriting existing files, and can open that folder in Windows Explorer.

---

### Audio Stitcher (`/audio`)

- Add or upload multiple audio files, reorder the tracks, and join them sequentially into one MP3.
- Supports MP3, WAV, M4A, AAC, OGG, FLAC, WMA, and AIFF inputs; FFmpeg converts the combined output to 44.1 kHz stereo MP3.
- Refuses to overwrite an existing output file and can open the output folder in Windows Explorer.

---

### Shared Browsing & Scene Preview

- The same in-app file browser is available for source files and folders throughout Whisper Sync, Render Monitor, Auto Queue, Scene Checker, Video Analyzer, Image Arranger, Instagram Parts, and Audio Stitcher. Filter the current folder by name and use **Up** to navigate to a parent directory.
- Click image previews in Whisper Sync, the Analyzer scene grid, Checker results, Saved Profiles, and arranged-image results to inspect them in a larger lightbox. Use the left/right arrow keys to move through multi-image grids and **Escape** to close the preview.
- The sidebar and page layouts adapt to smaller screens, with horizontally scrollable navigation and visible keyboard focus states.

---

## Project Structure

```text
ember_studio/
├── server.py                  # FastAPI + Uvicorn server, REST APIs, and /ws/telemetry
├── whisper_matcher.py         # faster-whisper word alignment + 6GB VRAM cleanup
├── render_engine.py           # 5-worker NVENC renderer, nvidia-smi/psutil telemetry, auto-fallback
├── queue_manager.py           # Persistent render_queue.json + background auto-chaining worker
├── instagram_parts.py         # Numbered H.264/AAC video clip splitting
├── audio_stitcher.py          # Ordered audio concatenation to MP3
├── launch_ember_studio.bat    # One-click Windows launcher
├── requirements.txt           # Python dependencies
├── docs/images/               # UI screenshots
└── static/
    ├── index.html             # Multi-page SPA shell (Tailwind CSS CDN + Chart.js CDN)
    ├── styles.css             # Obsidian (#0B0E14) & Ember Amber (#F59E0B) studio theme
    └── app.js                 # Client-side routing, waveform, WebSocket telemetry, drag-drop queue
```

---

## Quick Start (Windows)

### Prerequisites
- **Python 3.11+**
- **FFmpeg & FFprobe** in `PATH` (with `h264_nvenc` support for GPU rendering)
- **NVIDIA GPU** (6 GB+ VRAM recommended)

### Install & Run
```powershell
pip install -r requirements.txt
python server.py
```
Or double-click `launch_ember_studio.bat` and open **http://127.0.0.1:8000** in your browser.

---

## API Overview

| Endpoint | Method | Purpose |
| :--- | :--- | :--- |
| `/api/whisper/run` | `POST` | Run Whisper alignment and generate `matched_timeline.json` |
| `/api/whisper/timeline` | `GET` / `POST` | Load or save manual timestamp adjustments |
| `/api/render/start` | `POST` | Start multi-worker NVENC render from a timeline |
| `/api/render/stop` | `POST` | Stop active render job |
| `/api/render/config` | `POST` | Update `max_workers` (1–6), `auto_heal`, `auto_fallback` |
| `/api/render/status` | `GET` | Current render state, worker rows, GPU/RAM metrics |
| `/ws/telemetry` | `WS` | 1-second live telemetry stream |
| `/api/queue/list` | `GET` | List queued, active, and completed jobs |
| `/api/queue/add` | `POST` | Add a new project to `render_queue.json` |
| `/api/queue/reorder` | `POST` | Persist drag-and-drop queue order |
| `/api/queue/toggle-auto` | `POST` | Toggle `auto_start_next` |
| `/api/instagram-parts/run` | `POST` | Start splitting a video into numbered MP4 parts |
| `/api/instagram-parts/status` | `GET` | Read current split progress and generated clip paths |
| `/api/audio-stitch/upload` | `POST` | Upload one or more local audio files for stitching |
| `/api/audio-stitch/run` | `POST` | Join audio files sequentially into one MP3 |
| `/api/open-folder` | `POST` | Open output directory in Windows Explorer |
