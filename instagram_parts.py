"""Split long videos into numbered, Instagram-friendly MP4 parts."""
from __future__ import annotations

import math
from pathlib import Path
import subprocess
import threading
from typing import Any, Callable

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}


class VideoSplitStopped(InterruptedError):
    """Raised when a split is cancelled, retaining information about finished clips."""

    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("Splitting stopped by user.")
        self.result = result


def _probe_duration(video_path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise ValueError("Could not read the video's duration with ffprobe.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("The selected video has no valid duration.")
    return duration


def _make_output_dir(video_path: Path, output_root: str | Path | None) -> Path:
    root = Path(output_root).expanduser().resolve() if output_root else video_path.parent
    root.mkdir(parents=True, exist_ok=True)
    base_name = f"{video_path.stem}_instagram_parts"
    candidate = root / base_name
    suffix = 2
    while candidate.exists():
        candidate = root / f"{base_name}_{suffix:02d}"
        suffix += 1
    candidate.mkdir()
    return candidate


def split_video_into_parts(
    video_path: str,
    part_duration_sec: float = 90.0,
    output_dir: str | None = None,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    progress_cb: Callable[[str, float], None] | None = None,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Re-encode a video into sequential H.264/AAC MP4 clips without changing framing."""
    source = Path(video_path.strip().strip('"')).expanduser().resolve()
    if not source.exists() or not source.is_file():
        raise FileNotFoundError(f"Video file not found: {source}")
    if source.suffix.lower() not in VIDEO_EXTS:
        raise ValueError(f"Unsupported video format: {source.suffix or '(no extension)'}")

    try:
        part_duration = float(part_duration_sec)
    except (TypeError, ValueError) as exc:
        raise ValueError("Part duration must be a number of seconds.") from exc
    if not math.isfinite(part_duration) or not 5 <= part_duration <= 3600:
        raise ValueError("Part duration must be between 5 and 3600 seconds.")

    video_duration = _probe_duration(source)
    try:
        range_start = float(start_sec)
        range_end = video_duration if end_sec is None else float(end_sec)
    except (TypeError, ValueError) as exc:
        raise ValueError("Start and end times must be valid seconds.") from exc
    if not math.isfinite(range_start) or range_start < 0:
        raise ValueError("Start time must be zero or greater.")
    if not math.isfinite(range_end) or range_end > video_duration:
        raise ValueError(f"End time cannot exceed the video duration ({video_duration:.2f} seconds).")
    if range_start >= video_duration:
        raise ValueError("Start time must be before the end of the video.")
    if range_end <= range_start:
        raise ValueError("End time must be after start time.")

    selected_duration = range_end - range_start
    part_count = math.ceil(selected_duration / part_duration)
    out_dir = _make_output_dir(source, output_dir)
    parts: list[dict[str, Any]] = []

    def stopped_result() -> dict[str, Any]:
        return {
            "ok": True,
            "video_path": str(source),
            "output_dir": str(out_dir.resolve()),
            "video_duration_sec": round(video_duration, 3),
            "range_start_sec": round(range_start, 3),
            "range_end_sec": round(range_end, 3),
            "selected_duration_sec": round(selected_duration, 3),
            "part_duration_sec": part_duration,
            "part_count": len(parts),
            "parts": list(parts),
        }

    for index in range(part_count):
        if stop_event and stop_event.is_set():
            raise VideoSplitStopped(stopped_result())
        start = range_start + index * part_duration
        clip_duration = min(part_duration, range_end - start)
        target = out_dir / f"{source.stem}_part_{index + 1:03d}.mp4"
        if progress_cb:
            progress_cb(f"Encoding part {index + 1} of {part_count}…", index / part_count * 100)

        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(source), "-ss", f"{start:.3f}", "-t", f"{clip_duration:.3f}",
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", "-avoid_negative_ts", "make_zero",
            str(target),
        ]
        try:
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            while True:
                try:
                    _, stderr_text = process.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if stop_event and stop_event.is_set():
                        process.terminate()
                        try:
                            process.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.communicate()
                        target.unlink(missing_ok=True)
                        raise VideoSplitStopped(stopped_result())
            if process.returncode != 0:
                detail = (stderr_text or "").strip().splitlines()
                message = detail[-1] if detail else "FFmpeg could not encode this part."
                raise RuntimeError(f"Failed on part {index + 1}: {message}")
        except FileNotFoundError as exc:
            raise RuntimeError("FFmpeg was not found. Install FFmpeg and add it to PATH.") from exc

        parts.append({
            "index": index + 1,
            "filename": target.name,
            "path": str(target.resolve()),
            "start_sec": round(start, 3),
            "duration_sec": round(clip_duration, 3),
            "end_sec": round(start + clip_duration, 3),
        })
        if progress_cb:
            progress_cb(f"Finished part {index + 1} of {part_count}", (index + 1) / part_count * 100)

    return {
        "ok": True,
        "video_path": str(source),
        "output_dir": str(out_dir.resolve()),
        "video_duration_sec": round(video_duration, 3),
        "range_start_sec": round(range_start, 3),
        "range_end_sec": round(range_end, 3),
        "selected_duration_sec": round(selected_duration, 3),
        "part_duration_sec": part_duration,
        "part_count": len(parts),
        "parts": parts,
    }
