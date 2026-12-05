"""Join multiple audio files sequentially into a single MP3 using FFmpeg."""
from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".wma", ".aiff", ".aif"}


def stitch_audio_files(audio_paths: list[str], output_dir: str = "", output_name: str = "stitched_audio.mp3") -> dict[str, Any]:
    """Concatenate audio tracks in the supplied order and encode the result as MP3."""
    if len(audio_paths) < 2:
        raise ValueError("Add at least two audio files to stitch.")

    sources: list[Path] = []
    seen: set[str] = set()
    for raw_path in audio_paths:
        source = Path(str(raw_path).strip().strip('"')).expanduser().resolve()
        if not source.exists() or not source.is_file():
            raise FileNotFoundError(f"Audio file not found: {source}")
        if source.suffix.lower() not in AUDIO_EXTS:
            raise ValueError(f"Unsupported audio format: {source.suffix or '(no extension)'}")
        key = str(source).casefold()
        if key in seen:
            raise ValueError(f"Audio file was added more than once: {source.name}")
        seen.add(key)
        sources.append(source)

    name = Path(output_name.strip().strip('"')).name
    if not name:
        raise ValueError("Enter an output filename.")
    if Path(name).suffix.lower() != ".mp3":
        name = f"{Path(name).stem or 'stitched_audio'}.mp3"

    destination_dir = Path(output_dir.strip().strip('"')).expanduser().resolve() if output_dir.strip() else sources[0].parent
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / name
    if destination in sources:
        raise ValueError("The output file cannot be one of the source audio files.")
    if destination.exists():
        raise FileExistsError(f"Output file already exists; choose a different name: {destination}")

    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-n"]
    command.extend(arg for source in sources for arg in ("-i", str(source)))
    inputs = "".join(f"[{index}:a:0]" for index in range(len(sources)))
    command.extend([
        "-filter_complex", f"{inputs}concat=n={len(sources)}:v=0:a=1[outa]",
        "-map", "[outa]", "-vn", "-ar", "44100", "-ac", "2",
        "-c:a", "libmp3lame", "-q:a", "2", str(destination),
    ])

    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
    except FileNotFoundError as exc:
        raise RuntimeError("FFmpeg was not found. Install FFmpeg and add it to PATH.") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip().splitlines()
        message = detail[-1] if detail else "FFmpeg could not stitch these audio files."
        raise RuntimeError(message) from exc

    return {
        "ok": True,
        "output_path": str(destination.resolve()),
        "output_dir": str(destination_dir.resolve()),
        "filename": destination.name,
        "input_count": len(sources),
        "inputs": [str(source) for source in sources],
    }
