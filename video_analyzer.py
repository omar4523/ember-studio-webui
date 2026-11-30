"""Video Analyzer for Ember Studio WebUI V2.

Analyzes any reference or story video (.mp4/.mkv/.mov), including 3-5 hour videos:
  1. Probes video metadata (resolution, fps, duration, audio presence).
  2. Detects all scene cuts via adaptive 4fps histogram + block-layout delta.
  3. Computes pacing metrics (avg/median/min/max shot duration, cuts/min,
     auto-detected FIGHT / ACTION vs NORMAL vs CALM scenes).
  4. Transcribes story audio in 10-minute chunks (6GB VRAM safe, never times out)
     and syncs spoken text to every scene cut.
  5. Extracts thumbnails in parallel (6 workers) and builds contact-sheet grids
     (`scene_grid_01.jpg`, ... up to 50 scenes per grid).
  6. Reports live stage & percentage progress for the WebUI.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import statistics
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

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
    progress_cb: Callable[[str, float], None] | None = None,
    stop_event: threading.Event | None = None,
) -> list[float]:
    """Detect scene cuts using adaptive 4fps histogram + block-layout delta."""
    win_start = max(0.0, float(start_sec or 0.0))
    win_end = duration if (end_sec is None or end_sec <= 0 or end_sec > duration) else float(end_sec)
    if win_end <= win_start:
        win_end = duration
    win_total = max(1.0, win_end - win_start)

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

    frame_bytes = w * h
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    chunks: list[bytes] = []
    total_read = 0
    read_batch = frame_bytes * 120  # 30s of video per progress update
    last_report_frames = 0

    try:
        assert proc.stdout is not None
        while True:
            if stop_event and stop_event.is_set():
                proc.kill()
                raise InterruptedError("Analysis stopped by user.")
            buf = proc.stdout.read(read_batch)
            if not buf:
                break
            chunks.append(buf)
            total_read += len(buf)
            nf_so_far = total_read // frame_bytes
            if progress_cb and nf_so_far - last_report_frames >= 120:
                last_report_frames = nf_so_far
                scanned_sec = min(win_total, nf_so_far / fps)
                pct = 2.0 + (scanned_sec / win_total) * 13.0
                progress_cb(
                    f"Stage 1/4: Scanning cuts ({fmt_ts(win_start + scanned_sec)} / {fmt_ts(win_end)})...",
                    pct,
                )
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()

    raw = b"".join(chunks)
    nf = len(raw) // frame_bytes
    if nf < 4:
        return [round(win_start, 3), round(win_end, 3)]

    frames = np.frombuffer(raw[: nf * frame_bytes], dtype=np.uint8).reshape((nf, h, w)).astype(np.float32)
    blocks = frames.reshape((nf, 9, 10, 16, 10)).mean(axis=(2, 4))

    hists = np.zeros((nf, 16), dtype=np.float32)
    bins = (frames / 16.0).astype(np.int32).clip(0, 15)
    for b in range(16):
        hists[:, b] = (bins == b).mean(axis=(1, 2))

    block_d1 = np.zeros(nf, dtype=np.float32)
    block_d2 = np.zeros(nf, dtype=np.float32)
    hist_d1 = np.zeros(nf, dtype=np.float32)
    hist_d2 = np.zeros(nf, dtype=np.float32)

    block_d1[1:] = np.mean(np.abs(blocks[1:] - blocks[:-1]), axis=(1, 2)) / 255.0
    block_d2[2:] = np.mean(np.abs(blocks[2:] - blocks[:-2]), axis=(1, 2)) / 255.0
    hist_d1[1:] = 0.5 * np.sum(np.abs(hists[1:] - hists[:-1]), axis=1)
    hist_d2[2:] = 0.5 * np.sum(np.abs(hists[2:] - hists[:-2]), axis=1)

    # Weight histogram higher than block-layout so vertical pan/slide within one page doesn't false-trigger
    score = np.maximum(
        0.45 * block_d1 + 0.70 * hist_d1,
        0.40 * block_d2 + 0.60 * hist_d2,
    )

    base_floor = max(0.05, float(threshold) * 0.48)
    min_gap_frames = max(3, int(0.75 * fps))
    cuts = [round(win_start, 3)]
    last_idx = 0

    for i in range(2, nf - 2):
        if i - last_idx < min_gap_frames:
            continue
        local_win = score[max(0, i - 2) : min(nf, i + 3)]
        if score[i] < np.max(local_win):
            continue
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
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{start_sec:.3f}",
        "-to", f"{end_sec:.3f}",
        "-i", str(video_p),
        "-vn", "-ar", "16000", "-ac", "1",
        str(tmp_wav),
    ]
    subprocess.run(cmd, check=True)
    return tmp_wav


ACTION_WORDS_RE = re.compile(
    r"\b(fight|strike|slash|punch|kick|slam|smash|crash|boom|crack|roar|attack|kill|sword|blade|blood|dodge|explode|shatter|charge|ambush|battle|run|stop|get out|hold him|scream)\b",
    re.IGNORECASE,
)


def _classify_pacing(
    dur: float,
    avg_dur: float,
    local_cpm: int = 0,
    transcript: str = "",
) -> str:
    """Classify a scene cut as FIGHT, CALM, or NORMAL using duration, local cut density, and audio cues."""
    has_action = bool(transcript and ACTION_WORDS_RE.search(transcript))
    fast_thresh = max(3.5, min(4.8, avg_dur * 0.58))
    burst_thresh = max(4.5, min(6.0, avg_dur * 0.72))
    calm_thresh = max(8.5, avg_dur * 1.15)

    if dur <= fast_thresh:
        return "FIGHT"
    if dur <= burst_thresh and (local_cpm >= 10 or has_action):
        return "FIGHT"
    if dur >= calm_thresh and local_cpm <= 9 and not has_action:
        return "CALM"
    return "NORMAL"


def _wrap_text(text: str, max_chars: int = 46, max_lines: int = 2) -> list[str]:
    words = text.split()
    lines: list[str] = []
    cur = ""
    for w in words:
        if len(cur) + len(w) + (1 if cur else 0) <= max_chars:
            cur = f"{cur} {w}".strip()
        else:
            if cur:
                lines.append(cur)
            cur = w
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if len(lines) == max_lines and len(" ".join(words)) > sum(len(l) for l in lines) + max_lines - 1:
        lines[-1] = lines[-1][: max(0, max_chars - 3)].rstrip() + "..."
    return lines


def _build_master_grids(
    scenes: list[dict[str, Any]],
    out_p: Path,
    cols: int = 5,
    per_grid: int = 50,
    tw: int = 320,
    th: int = 180,
) -> list[str]:
    """Build contact-sheet grid images (up to 50 scenes per sheet) with audio text captions."""
    if not scenes:
        return []
    cap_h = 38
    cell_h = th + cap_h
    grid_paths: list[str] = []
    for gi in range(0, len(scenes), per_grid):
        chunk = scenes[gi : gi + per_grid]
        rows = (len(chunk) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * tw, rows * cell_h), (11, 14, 20))
        draw = ImageDraw.Draw(sheet)

        for idx, sc in enumerate(chunk):
            tp = Path(sc["thumb_path"])
            if not tp.exists():
                continue
            r, c = divmod(idx, cols)
            x0, y0 = c * tw, r * cell_h
            with Image.open(tp) as im:
                sheet.paste(im.convert("RGB").resize((tw - 4, th - 4), Image.Resampling.BILINEAR), (x0 + 2, y0 + 2))

            pacing = sc["pacing"]
            badge_bg = (245, 158, 11) if pacing == "FIGHT" else ((16, 185, 129) if pacing == "CALM" else (30, 41, 59))
            badge_fg = (11, 14, 20) if pacing in ("FIGHT", "CALM") else (241, 245, 249)
            label = f"#{sc['index']:02d} {fmt_ts(sc['start'])} [{pacing}]"
            draw.rectangle([x0 + 6, y0 + 6, x0 + 6 + len(label) * 7 + 10, y0 + 26], fill=badge_bg)
            draw.text((x0 + 11, y0 + 10), label, fill=badge_fg)

            # Dark caption strip below thumbnail with spoken story audio
            draw.rectangle([x0 + 2, y0 + th - 2, x0 + tw - 2, y0 + cell_h - 2], fill=(15, 19, 28))
            spoken = (sc.get("transcript") or "").strip()
            if spoken:
                lines = _wrap_text(spoken, max_chars=48, max_lines=2)
                for li, ln in enumerate(lines):
                    draw.text((x0 + 8, y0 + th + 3 + li * 15), ln, fill=(226, 232, 240))
            else:
                draw.text((x0 + 8, y0 + th + 10), "(no spoken audio)", fill=(100, 116, 139))

        out_name = "scene_grid_all.jpg" if len(scenes) <= per_grid else f"scene_grid_{len(grid_paths) + 1:02d}.jpg"
        out_grid = out_p / out_name
        sheet.save(out_grid, "JPEG", quality=85)
        grid_paths.append(str(out_grid.resolve()))
    return grid_paths


def run_video_analysis(
    video_path: str,
    output_dir: str | None = None,
    threshold: float = 0.28,
    sync_audio: bool = True,
    model_size: str = "small",
    start_sec: float = 0.0,
    end_sec: float | None = None,
    progress_cb: Callable[[str, float], None] | None = None,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Analyze video cuts, pacing/fight windows, scene grids, and audio transcript."""
    def report_prog(stage: str, pct: float) -> None:
        if progress_cb:
            progress_cb(stage, round(max(0.0, min(100.0, pct)), 1))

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

    report_prog("Stage 1/4: Scanning video for scene cuts...", 5.0)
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
        progress_cb=progress_cb,
        stop_event=stop_event,
    )
    if stop_event and stop_event.is_set():
        raise InterruptedError("Analysis stopped by user.")

    shot_durs = [max(0.1, cuts[i + 1] - cuts[i]) for i in range(len(cuts) - 1)]
    avg_dur = statistics.mean(shot_durs) if shot_durs else 0.0
    med_dur = statistics.median(shot_durs) if shot_durs else 0.0
    total_cuts = max(1, len(cuts) - 1)

    # Stage 2: Chunked Whisper audio transcription (10-min chunks -> never hits timeout)
    whisper_segs: list[dict[str, Any]] = []
    vram_released = True
    if sync_audio and meta["has_audio"]:
        chunk_sec = 600.0
        chunk_ranges: list[tuple[float, float]] = []
        cur = win_start
        while cur < win_end - 0.1:
            nxt = min(win_end, cur + chunk_sec)
            chunk_ranges.append((cur, nxt))
            cur = nxt

        for ci, (cs, ce) in enumerate(chunk_ranges, 1):
            if stop_event and stop_event.is_set():
                raise InterruptedError("Analysis stopped by user.")
            report_prog(
                f"Stage 2/4: Transcribing story audio (chunk {ci}/{len(chunk_ranges)})...",
                15.0 + (ci - 1) / max(1, len(chunk_ranges)) * 45.0,
            )
            tmp_wav: Path | None = None
            try:
                tmp_wav = _extract_audio_wav(video_p, cs, ce)
                segs, _, vram_released = _transcribe_with_faster_whisper(tmp_wav, model_size=model_size)
                for s in segs:
                    whisper_segs.append({
                        "start": round(float(s["start"]) + cs, 3),
                        "end": round(float(s["end"]) + cs, 3),
                        "text": s["text"],
                    })
            finally:
                if tmp_wav and tmp_wav.exists():
                    try:
                        tmp_wav.unlink()
                    except Exception:
                        pass

    # Stage 3: Parallel thumbnail extraction (6 workers)
    report_prog(f"Stage 3/4: Extracting thumbnails (0/{total_cuts})...", 62.0)

    def _extract_frame(ts: float, out_jpg: Path) -> None:
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-ss", f"{ts:.3f}",
                "-i", str(video_p),
                "-frames:v", "1", "-vf", "scale=480:-1", "-q:v", "4",
                str(out_jpg),
            ],
            check=False,
        )

    def _extract_one(i: int) -> Path:
        st, en = cuts[i], cuts[i + 1]
        sd = en - st
        thumb_p = thumbs_dir / f"scene_{i + 1:04d}.jpg"
        if not thumb_p.exists():
            t_early = min(max(0.0, st + sd * 0.15), max(0.0, dur - 0.1))
            t_late = min(max(0.0, st + sd * 0.85), max(0.0, dur - 0.1))
            if sd >= 2.5 and (t_late - t_early) >= 1.2:
                tmp_a = thumbs_dir / f"_tmp_{i + 1:04d}_a.jpg"
                tmp_b = thumbs_dir / f"_tmp_{i + 1:04d}_b.jpg"
                _extract_frame(t_early, tmp_a)
                _extract_frame(t_late, tmp_b)
                if tmp_a.exists() and tmp_b.exists():
                    try:
                        with Image.open(tmp_a) as ia, Image.open(tmp_b) as ib:
                            a_rgb = ia.convert("RGB")
                            b_rgb = ib.convert("RGB")
                            arr_a = np.asarray(a_rgb.resize((160, 90)), dtype=np.float32)
                            arr_b = np.asarray(b_rgb.resize((160, 90)), dtype=np.float32)
                            slide_diff = float(np.mean(np.abs(arr_a - arr_b)))
                            if slide_diff > 12.0:
                                # Scene slid/panned: stitch Start (left) + End (right) so full scene is visible
                                w, h = a_rgb.size
                                comp = Image.new("RGB", (w, h), (11, 14, 20))
                                half_w = w // 2
                                comp.paste(a_rgb.resize((half_w - 1, h), Image.Resampling.BILINEAR), (0, 0))
                                comp.paste(b_rgb.resize((w - half_w - 1, h), Image.Resampling.BILINEAR), (half_w + 1, 0))
                                comp.save(thumb_p, "JPEG", quality=85)
                            else:
                                a_rgb.save(thumb_p, "JPEG", quality=85)
                    finally:
                        tmp_a.unlink(missing_ok=True)
                        tmp_b.unlink(missing_ok=True)
                else:
                    tmp_a.unlink(missing_ok=True)
                    tmp_b.unlink(missing_ok=True)
            if not thumb_p.exists():
                _extract_frame(min(max(0.0, st + sd * 0.35), max(0.0, dur - 0.1)), thumb_p)
        return thumb_p

    thumb_paths: dict[int, Path] = {}
    done_cnt = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(_extract_one, i): i for i in range(len(cuts) - 1)}
        for fut in as_completed(futs):
            if stop_event and stop_event.is_set():
                raise InterruptedError("Analysis stopped by user.")
            idx = futs[fut]
            thumb_paths[idx] = fut.result()
            done_cnt += 1
            if done_cnt % 5 == 0 or done_cnt == total_cuts:
                report_prog(
                    f"Stage 3/4: Extracting thumbnails ({done_cnt}/{total_cuts})...",
                    62.0 + (done_cnt / total_cuts) * 28.0,
                )

    win_total = max(1.0, win_end - win_start)
    n_mins = max(1, int((win_total + 59.9) // 60))
    cuts_per_min = [0] * n_mins
    for c in cuts[:-1]:
        mi = min(n_mins - 1, max(0, int((c - win_start) // 60)))
        cuts_per_min[mi] += 1

    scenes: list[dict[str, Any]] = []
    fight_count = 0
    calm_count = 0
    for i in range(len(cuts) - 1):
        st = cuts[i]
        en = cuts[i + 1]
        sd = round(en - st, 3)
        mi = min(n_mins - 1, max(0, int((st - win_start) // 60)))
        local_cpm = cuts_per_min[mi]

        spoken = " ".join(
            ws["text"] for ws in whisper_segs
            if ws["end"] >= st and ws["start"] <= en
        ).strip()

        pacing = _classify_pacing(sd, avg_dur, local_cpm=local_cpm, transcript=spoken)
        if pacing == "FIGHT":
            fight_count += 1
        elif pacing == "CALM":
            calm_count += 1

        scenes.append({
            "index": i + 1,
            "start": round(st, 3),
            "end": round(en, 3),
            "duration": sd,
            "pacing": pacing,
            "transcript": spoken,
            "thumb_path": str(thumb_paths[i].resolve()),
        })

    report_prog("Stage 4/4: Building scene grids & report...", 93.0)

    grid_paths = _build_master_grids(scenes, out_p, cols=5, per_grid=50)

    report = {
        "ok": True,
        "video_path": str(video_p),
        "video_name": video_p.name,
        "output_dir": str(out_p),
        "grid_path": grid_paths[0] if grid_paths else "",
        "grid_paths": grid_paths,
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

    report_prog("Complete!", 100.0)
    return report
