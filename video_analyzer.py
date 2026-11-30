"""Video Analyzer for Ember Studio WebUI V2.

Analyzes any reference or story video (.mp4/.mkv/.mov):
  1. Probes video metadata (resolution, fps, duration, audio presence).
  2. Detects all scene cuts via FFmpeg scene-change filter.
  3. Computes pacing metrics (avg/median/min/max shot duration, cuts/min,
     auto-detected FIGHT / ACTION vs NORMAL vs CALM scenes & windows).
  4. Extracts a thumbnail for EVERY detected scene and builds a labeled
     contact-sheet grid image (`scene_grid_all.jpg`) of all scenes.
  5. Optionally transcribes the video's audio with faster-whisper (6GB VRAM
     safe) and syncs the spoken story text to every scene cut.
  6. Writes `video_analysis.json` and `VIDEO_ANALYSIS.md`.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from whisper_matcher import _transcribe_with_faster_whisper


def fmt_ts(sec: float) -> str:
    s = max(0.0, float(sec))
    h, rem = divmod(int(s), 3600)
    m, sec2 = divmod(rem, 60)
    frac = s - int(s)
    if h > 0:
        return f"{h}:{m:02d}:{sec2:02d}"
    return f"{m:02d}:{sec2:02d}.{int(frac * 10)}"


def probe_video(video_p: Path) -> dict[str, Any]:
    """Return width, height, fps, duration, and has_audio via ffprobe."""
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height,r_frame_rate:format=duration",
            "-of", "json",
            str(video_p),
        ],
        text=True,
    )
    info = json.loads(out)
    streams = info.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    dur = float(info.get("format", {}).get("duration", 0.0) or 0.0)
    fps_raw = v_stream.get("r_frame_rate", "24/1")
    try:
        num, den = fps_raw.split("/")
        fps = round(float(num) / max(1.0, float(den)), 2)
    except Exception:
        fps = 24.0
    return {
        "width": int(v_stream.get("width", 1920) or 1920),
        "height": int(v_stream.get("height", 1080) or 1080),
        "fps": fps,
        "duration": round(dur, 3),
        "has_audio": has_audio,
    }


def detect_scene_cuts(
    video_p: Path,
    duration: float,
    threshold: float = 0.28,
    start_sec: float = 0.0,
    end_sec: float | None = None,
) -> list[float]:
    """Detect scene cuts using adaptive multi-frame histogram + block-layout delta.

    Combines 4 fps 160x90 grayscale block-mean L1 diff and 16-bin histogram diff
    across 0.25s and 0.50s steps, so Ken Burns pan/zoom is ignored while both
    hard cuts and 0.30s smoothright/dissolve transitions are reliably caught.
    """
    win_start = max(0.0, float(start_sec or 0.0))
    win_end = duration if (end_sec is None or end_sec <= 0 or end_sec > duration) else float(end_sec)
    if win_end <= win_start:
        win_end = duration

    fps = 4.0
    w, h = 160, 90
    cmd = ["ffmpeg", "-v", "error"]
    if win_start > 0.01:
        cmd += ["-ss", f"{win_start:.3f}"]
    if win_end < duration - 0.01:
        cmd += ["-to", f"{win_end:.3f}"]
    cmd += [
        "-i", str(video_p),
        "-vf", f"fps={fps},scale={w}:{h},format=gray",
        "-f", "rawvideo", "-",
    ]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    frame_bytes = w * h
    nf = len(raw) // frame_bytes
    if nf < 4:
        return [round(win_start, 3), round(win_end, 3)]

    frames = np.frombuffer(raw[: nf * frame_bytes], dtype=np.uint8).reshape((nf, h, w)).astype(np.float32)

    # 1. Downsample to 16x9 blocks (10x10 px each) to ignore tiny pixel jitter / Ken Burns subpixel shift
    blocks = frames.reshape((nf, 9, 10, 16, 10)).mean(axis=(2, 4))  # (nf, 9, 16)

    # 2. 16-bin normalized luminance histogram per frame (immune to zoom/pan)
    hists = np.zeros((nf, 16), dtype=np.float32)
    bins = (frames / 16.0).astype(np.int32).clip(0, 15)
    for b in range(16):
        hists[:, b] = (bins == b).mean(axis=(1, 2))

    # Compare against 1-frame (0.25s) and 2-frame (0.50s) lag to catch 0.30s transitions
    block_d1 = np.zeros(nf, dtype=np.float32)
    block_d2 = np.zeros(nf, dtype=np.float32)
    hist_d1 = np.zeros(nf, dtype=np.float32)
    hist_d2 = np.zeros(nf, dtype=np.float32)

    block_d1[1:] = np.mean(np.abs(blocks[1:] - blocks[:-1]), axis=(1, 2)) / 255.0
    block_d2[2:] = np.mean(np.abs(blocks[2:] - blocks[:-2]), axis=(1, 2)) / 255.0
    hist_d1[1:] = 0.5 * np.sum(np.abs(hists[1:] - hists[:-1]), axis=1)
    hist_d2[2:] = 0.5 * np.sum(np.abs(hists[2:] - hists[:-2]), axis=1)

    # Combined cut score [0..1+]
    score = np.maximum(
        0.65 * block_d1 + 0.55 * hist_d1,
        0.55 * block_d2 + 0.45 * hist_d2,
    )

    # Adaptive baseline: scale user threshold (0.28 default -> ~0.135 score floor)
    # and require local prominence above rolling median so steady motion doesn't trigger
    base_floor = max(0.05, float(threshold) * 0.48)
    min_gap_frames = max(3, int(0.75 * fps))  # >= 0.75s between cuts
    cuts = [round(win_start, 3)]
    last_idx = 0

    for i in range(2, nf - 2):
        if i - last_idx < min_gap_frames:
            continue
        # Local peak in +-2 frame window
        local_win = score[max(0, i - 2) : min(nf, i + 3)]
        if score[i] < np.max(local_win):
            continue
        # Rolling median in +-12 frame (3s) neighborhood
        bg_win = score[max(0, i - 12) : min(nf, i + 13)]
        bg_med = float(np.median(bg_win))
        needed = max(base_floor, bg_med * 2.1 + 0.04)
        if score[i] >= needed:
            t = round(win_start + (i / fps), 3)
            if t < win_end - 0.45:
                cuts.append(t)
                last_idx = i

    if win_end - cuts[-1] > 0.35 or len(cuts) == 1:
        cuts.append(round(win_end, 3))
    return cuts


def _extract_audio_wav(video_p: Path, start_sec: float, end_sec: float) -> Path:
    fd, tmp_name = tempfile.mkstemp(suffix=".wav", prefix="ember_vid_aud_")
    os.close(fd)
    tmp_wav = Path(tmp_name)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start_sec > 0.01:
        cmd += ["-ss", f"{start_sec:.3f}"]
    if end_sec > 0:
        cmd += ["-to", f"{end_sec:.3f}"]
    cmd += ["-i", str(video_p), "-vn", "-ar", "16000", "-ac", "1", str(tmp_wav)]
    subprocess.run(cmd, check=True)
    return tmp_wav


def _classify_pacing(dur: float, avg_dur: float) -> str:
    if dur <= min(2.6, avg_dur * 0.65):
        return "FIGHT"
    if dur >= max(6.0, avg_dur * 1.45):
        return "CALM"
    return "NORMAL"


def _build_master_grid(
    scenes: list[dict[str, Any]],
    out_grid: Path,
    cols: int = 5,
    tw: int = 320,
    th: int = 180,
) -> Path | None:
    if not scenes:
        return None
    rows = (len(scenes) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tw, rows * th), (11, 14, 20))
    draw = ImageDraw.Draw(sheet)

    for idx, sc in enumerate(scenes):
        tp = Path(sc["thumb_path"])
        if not tp.exists():
            continue
        r, c = divmod(idx, cols)
        x0, y0 = c * tw, r * th
        with Image.open(tp) as im:
            sheet.paste(im.convert("RGB").resize((tw - 4, th - 4), Image.Resampling.BILINEAR), (x0 + 2, y0 + 2))

        pacing = sc["pacing"]
        badge_bg = (245, 158, 11) if pacing == "FIGHT" else ((16, 185, 129) if pacing == "CALM" else (30, 41, 59))
        badge_fg = (11, 14, 20) if pacing in ("FIGHT", "CALM") else (241, 245, 249)
        label = f"#{sc['index']:02d} {fmt_ts(sc['start'])} [{pacing}]"
        draw.rectangle([x0 + 6, y0 + 6, x0 + 6 + len(label) * 7 + 10, y0 + 26], fill=badge_bg)
        draw.text((x0 + 11, y0 + 10), label, fill=badge_fg)

    sheet.save(out_grid, "JPEG", quality=85)
    return out_grid


def run_video_analysis(
    video_path: str,
    output_dir: str | None = None,
    threshold: float = 0.28,
    sync_audio: bool = True,
    model_size: str = "small",
    start_sec: float = 0.0,
    end_sec: float | None = None,
) -> dict[str, Any]:
    """Analyze video cuts, pacing/fight windows, scene grid, and audio transcript."""
    video_p = Path(video_path.strip().strip('"')).resolve()
    if not video_p.exists() or not video_p.is_file():
        raise FileNotFoundError(f"Video file not found: {video_p}")

    out_p = (
        Path(output_dir.strip().strip('"')).resolve()
        if output_dir and output_dir.strip()
        else (video_p.parent / f"{video_p.stem}_analysis")
    )
    thumbs_dir = out_p / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    meta = probe_video(video_p)
    dur = meta["duration"]
    win_start = max(0.0, float(start_sec or 0.0))
    win_end = dur if (end_sec is None or float(end_sec) <= 0 or float(end_sec) > dur) else float(end_sec)

    cuts = detect_scene_cuts(
        video_p,
        duration=dur,
        threshold=float(threshold),
        start_sec=win_start,
        end_sec=win_end,
    )

    shot_durs = [max(0.1, cuts[i + 1] - cuts[i]) for i in range(len(cuts) - 1)]
    avg_dur = statistics.mean(shot_durs) if shot_durs else 0.0
    med_dur = statistics.median(shot_durs) if shot_durs else 0.0

    # Optional Whisper audio transcription synced to scene cuts
    whisper_segs: list[dict[str, Any]] = []
    vram_released = True
    if sync_audio and meta["has_audio"]:
        tmp_wav: Path | None = None
        try:
            tmp_wav = _extract_audio_wav(video_p, win_start, win_end)
            segs, _, vram_released = _transcribe_with_faster_whisper(tmp_wav, model_size=model_size)
            for s in segs:
                whisper_segs.append({
                    "start": round(float(s["start"]) + win_start, 3),
                    "end": round(float(s["end"]) + win_start, 3),
                    "text": s["text"],
                })
        finally:
            if tmp_wav and tmp_wav.exists():
                try:
                    tmp_wav.unlink()
                except Exception:
                    pass

    # Extract thumbnail for EVERY scene
    scenes: list[dict[str, Any]] = []
    fight_count = 0
    calm_count = 0
    for i in range(len(cuts) - 1):
        st = cuts[i]
        en = cuts[i + 1]
        sd = round(en - st, 3)
        mid_t = min(max(0.0, st + sd * 0.35), max(0.0, dur - 0.1))
        thumb_p = thumbs_dir / f"scene_{i + 1:04d}.jpg"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-ss", f"{mid_t:.3f}",
                "-i", str(video_p),
                "-frames:v", "1", "-vf", "scale=480:-1", "-q:v", "4",
                str(thumb_p),
            ],
            check=False,
        )

        pacing = _classify_pacing(sd, avg_dur)
        if pacing == "FIGHT":
            fight_count += 1
        elif pacing == "CALM":
            calm_count += 1

        spoken = " ".join(
            ws["text"] for ws in whisper_segs
            if ws["end"] >= st and ws["start"] <= en
        ).strip()

        scenes.append({
            "index": i + 1,
            "start": round(st, 3),
            "end": round(en, 3),
            "duration": sd,
            "pacing": pacing,
            "transcript": spoken,
            "thumb_path": str(thumb_p.resolve()),
        })

    # Cuts per minute timeline
    win_total = max(1.0, win_end - win_start)
    n_mins = max(1, int((win_total + 59.9) // 60))
    cuts_per_min = [0] * n_mins
    for c in cuts[:-1]:
        mi = min(n_mins - 1, max(0, int((c - win_start) // 60)))
        cuts_per_min[mi] += 1

    grid_path = _build_master_grid(scenes, out_p / "scene_grid_all.jpg", cols=5)

    # Write JSON & Markdown summary
    report = {
        "ok": True,
        "video_path": str(video_p),
        "video_name": video_p.name,
        "output_dir": str(out_p),
        "grid_path": str(grid_path.resolve()) if grid_path else "",
        "width": meta["width"],
        "height": meta["height"],
        "fps": meta["fps"],
        "duration": meta["duration"],
        "has_audio": meta["has_audio"],
        "vram_released": vram_released,
        "total_scenes": len(scenes),
        "fight_scenes": fight_count,
        "calm_scenes": calm_count,
        "normal_scenes": len(scenes) - fight_count - calm_count,
        "avg_shot_sec": round(avg_dur, 2),
        "median_shot_sec": round(med_dur, 2),
        "min_shot_sec": round(min(shot_durs), 2) if shot_durs else 0.0,
        "max_shot_sec": round(max(shot_durs), 2) if shot_durs else 0.0,
        "cuts_per_min": cuts_per_min,
        "scenes": scenes,
    }

    (out_p / "video_analysis.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    md_lines = [
        f"# Video Analysis: {video_p.name}",
        f"- **Resolution / FPS:** {meta['width']}x{meta['height']} @ {meta['fps']} fps",
        f"- **Total Scenes:** {len(scenes)} | **Avg Shot:** {report['avg_shot_sec']}s | **Median:** {report['median_shot_sec']}s",
        f"- **Pacing Breakdown:** {fight_count} FIGHT/ACTION | {report['normal_scenes']} NORMAL | {calm_count} CALM",
        "",
        "| # | Start | End | Dur | Pacing | Story Audio |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for sc in scenes:
        txt = (sc["transcript"] or "--").replace("|", "/")
        md_lines.append(f"| {sc['index']} | {fmt_ts(sc['start'])} | {fmt_ts(sc['end'])} | {sc['duration']}s | {sc['pacing']} | {txt} |")
    (out_p / "VIDEO_ANALYSIS.md").write_text("\n".join(md_lines), encoding="utf-8")

    return report
