"""Whisper Audio-to-Scene Matcher for Ember Studio WebUI V2.

Uses faster-whisper (small/medium, CUDA int8 with clean CPU fallback) and
word-level timestamps + VAD filtering to align ordered scene images (and
optional prompts/script) to spoken phrase boundaries monotonically, enforcing
>= 2.0s minimum scene duration and gap-free coverage from 0.00s to audio end.

CRITICAL 6 GB VRAM SAFETY:
Immediately unloads the Whisper model and calls gc.collect() +
torch.cuda.empty_cache() before returning.
"""
from __future__ import annotations

import ctypes
import gc
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
STRICT_CLIMAX_SFX_REGEX = re.compile(r"\b(BOOM|BOOOOM|KRAKOOM|CLANG|ROOOAR|SHATTER)\b")
SHAKE_COOLDOWN_SEC = 90.0

STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "under",
    "his", "her", "their", "your", "our", "its", "are", "was", "were", "have",
    "has", "had", "not", "but", "out", "off", "all", "one", "two", "top", "bottom",
    "panel", "panels", "vertical", "korean", "manhua", "webtoon", "page", "white",
    "gutter", "slanted", "diagonal", "clean", "lineart", "cel", "shading", "bright",
    "lighting", "english", "text", "only", "watermarks", "speech", "bubble", "reading",
    "close", "wide", "shot", "angle", "camera", "soft", "bokeh", "background", "robes",
    "standing", "looking", "eyes", "face", "hand", "hands", "left", "right", "center",
}


def _natural_key(path: Path) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", path.name)]


def normalize_words(text: str) -> list[str]:
    return [
        w for w in re.findall(r"[a-z0-9']+", text.lower())
        if len(w) >= 3 and w not in STOPWORDS
    ]


def probe_audio_duration(audio_path: Path) -> float:
    """Return exact audio duration in seconds using ffprobe."""
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1",
            str(audio_path),
        ],
        text=True,
    ).strip()
    return float(out)


def compute_waveform(audio_path: Path, num_bars: int = 120) -> list[float]:
    """Extract normalized RMS amplitude envelope bars [0.05..1.0] via ffmpeg."""
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", str(audio_path),
                "-ac", "1", "-ar", "4000", "-f", "s16le", "-",
            ],
            capture_output=True,
            check=True,
        )
        raw = proc.stdout
        total_samples = len(raw) // 2
        if total_samples < num_bars:
            return [0.25] * num_bars
        samples = struct.unpack(f"<{total_samples}h", raw[: total_samples * 2])
        bucket = max(1, total_samples // num_bars)
        bars: list[float] = []
        for i in range(num_bars):
            chunk = samples[i * bucket : (i + 1) * bucket]
            if not chunk:
                bars.append(0.05)
                continue
            rms = math.sqrt(sum(s * s for s in chunk) / len(chunk)) / 32768.0
            bars.append(rms)
        peak = max(bars) or 1.0
        return [round(max(0.06, min(1.0, b / peak)), 3) for b in bars]
    except Exception:
        return [0.25] * num_bars


def discover_images(images_dirs: Path | str | list[Path | str]) -> list[Path]:
    """Return sorted scene image files across one or more folders."""
    raw_list = images_dirs if isinstance(images_dirs, list) else [images_dirs]
    dirs: list[Path] = []
    seen_dirs: set[str] = set()
    for entry in raw_list:
        for part in str(entry).splitlines():
            cleaned = part.strip().strip('"')
            if not cleaned:
                continue
            p = Path(cleaned).resolve()
            key = str(p).lower()
            if key not in seen_dirs:
                seen_dirs.add(key)
                dirs.append(p)

    if not dirs:
        raise ValueError("At least one Scene Images folder is required.")

    all_imgs: list[Path] = []
    seen_files: set[str] = set()
    for d in dirs:
        if not d.exists() or not d.is_dir():
            raise FileNotFoundError(f"Images folder not found: {d}")
        folder_imgs = [
            p for p in d.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS
        ]
        folder_imgs.sort(key=_natural_key)
        for p in folder_imgs:
            fkey = str(p.resolve()).lower()
            if fkey not in seen_files:
                seen_files.add(fkey)
                all_imgs.append(p)

    if not all_imgs:
        raise ValueError("No scene images (.jpg/.png/.webp) found in the selected folder(s).")
    return all_imgs


def _parse_prompt_blocks(prompt_paths: Path | str | list[Path | str] | None, num_scenes: int) -> list[dict[str, Any]]:
    """Parse one or more optional prompt/script .txt files into per-scene metadata."""
    empty = [{"quotes": [], "quote_words": set(), "body_words": set(), "raw_shake": False} for _ in range(num_scenes)]
    if not prompt_paths:
        return empty

    raw_list = prompt_paths if isinstance(prompt_paths, list) else [prompt_paths]
    blocks: list[str] = []
    for entry in raw_list:
        for part in str(entry).splitlines():
            cleaned = part.strip().strip('"')
            if not cleaned:
                continue
            pp = Path(cleaned).resolve()
            if not pp.exists() or not pp.is_file():
                continue
            raw = pp.read_text(encoding="utf-8", errors="ignore").strip()
            if not raw:
                continue
            file_blocks = [b.strip() for b in re.split(r"\n\s*\n", raw) if b.strip()]
            if len(file_blocks) < 2:
                lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                if len(lines) >= len(file_blocks):
                    file_blocks = lines
            blocks.extend(file_blocks)

    if not blocks:
        return empty

    parsed: list[dict[str, Any]] = []
    for idx in range(num_scenes):
        b = blocks[idx] if idx < len(blocks) else ""
        quotes = [a or c for a, c in re.findall(r"'([^']{3,160})'|\"([^\"]{3,160})\"", b)]
        q_words: set[str] = set()
        for q in quotes:
            q_words.update(normalize_words(q))
        parsed.append({
            "quotes": quotes,
            "quote_words": q_words,
            "body_words": set(normalize_words(b)),
            "raw_shake": bool(STRICT_CLIMAX_SFX_REGEX.search(b)),
        })
    return parsed


_CUDA_AVAILABLE: bool | None = None


def _can_use_cuda() -> bool:
    """Check once whether CUDA + cublas64_12.dll are loadable without hanging."""
    global _CUDA_AVAILABLE
    if _CUDA_AVAILABLE is not None:
        return _CUDA_AVAILABLE
    if os.name == "nt":
        try:
            ctypes.WinDLL("cublas64_12.dll")
        except OSError:
            _CUDA_AVAILABLE = False
            return False
    _CUDA_AVAILABLE = True
    return True


def _transcribe_in_process(
    audio_path: Path,
    model_size: str = "small",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Run faster-whisper with word timestamps + VAD, then strictly free VRAM."""
    global _CUDA_AVAILABLE
    from faster_whisper import WhisperModel

    def _run_on_device(device: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        model = None
        segs_out: list[dict[str, Any]] = []
        wds_out: list[dict[str, Any]] = []
        try:
            model = WhisperModel(model_size, device=device, compute_type="int8")
            raw_segs, _ = model.transcribe(
                str(audio_path),
                beam_size=3,
                vad_filter=True,
                word_timestamps=True,
            )
            for seg in raw_segs:
                seg_text = (seg.text or "").strip()
                segs_out.append({
                    "start": float(seg.start),
                    "end": float(seg.end),
                    "text": seg_text,
                })
                if getattr(seg, "words", None):
                    for w in seg.words:
                        wt = (w.word or "").strip()
                        if wt:
                            wds_out.append({
                                "start": float(w.start),
                                "end": float(w.end),
                                "word": wt,
                            })
            return segs_out, wds_out
        finally:
            if model is not None:
                del model
            gc.collect()
            if device == "cuda":
                try:
                    import torch
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:
                    pass

    if _can_use_cuda():
        try:
            segments_out, words_out = _run_on_device("cuda")
            return segments_out, words_out, True
        except Exception:
            _CUDA_AVAILABLE = False

    segments_out, words_out = _run_on_device("cpu")
    return segments_out, words_out, True


def _transcribe_with_faster_whisper(
    audio_path: Path,
    model_size: str = "small",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Run Whisper in an isolated subprocess so VRAM & ctranslate2 state are 100% freed."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        tmp_json = Path(tf.name)
    try:
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--transcribe",
                str(audio_path),
                model_size,
                str(tmp_json),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        )
        data = json.loads(tmp_json.read_text(encoding="utf-8"))
        return data["segments"], data["words"], True
    finally:
        try:
            tmp_json.unlink(missing_ok=True)
        except OSError:
            pass


def _align_scenes_monotonic(
    images: list[Path],
    prompts: list[dict[str, Any]],
    whisper_segs: list[dict[str, Any]],
    whisper_words: list[dict[str, Any]],
    audio_dur: float,
    no_shake: bool = False,
) -> list[dict[str, Any]]:
    """Monotonic sequence alignment with >=2.0s min duration and gap-free coverage."""
    n = len(images)
    min_dur = 2.0 if audio_dur >= n * 2.0 else max(0.5, audio_dur / max(1, n))

    # Candidate phrase boundaries from whisper segments & word pauses
    boundaries: list[float] = [float(s["start"]) for s in whisper_segs]
    for i in range(1, len(whisper_words)):
        gap = whisper_words[i]["start"] - whisper_words[i - 1]["end"]
        if gap >= 0.22:
            boundaries.append(float(whisper_words[i]["start"]))
    boundaries = sorted(set(round(b, 3) for b in boundaries if 0.0 < b < audio_dur))

    seg_words = [set(normalize_words(s["text"])) for s in whisper_segs]
    seg_times = [float(s["start"]) for s in whisper_segs]

    # Build monotonic anchors using prompt keyword/quote matching if prompts exist
    anchors: list[tuple[int, float, float]] = [(0, 0.0, 0.98)]
    candidates: list[tuple[int, float, float]] = []
    window = max(60.0, audio_dur * 0.25)

    for i in range(1, n):
        p = prompts[i]
        if not p["quote_words"] and not p["body_words"]:
            continue
        expected_t = (i / n) * audio_dur
        best_score = 0.0
        best_t = None
        for j, sw in enumerate(seg_words):
            st = seg_times[j]
            if abs(st - expected_t) > window:
                continue
            q_hit = len(p["quote_words"] & sw)
            b_hit = len(p["body_words"] & sw)
            score = q_hit * 3.0 + b_hit * 0.7
            if score > best_score:
                best_score = score
                best_t = st
        if best_t is not None and best_score >= 2.1:
            candidates.append((i, best_t, min(0.99, 0.68 + 0.05 * best_score)))

    if candidates:
        m = len(candidates)
        dp = [c[2] for c in candidates]
        parent = [-1] * m
        for i in range(m):
            si, ti, wi = candidates[i]
            for j in range(i):
                sj, tj, _ = candidates[j]
                dt = ti - tj
                ds = si - sj
                if ds > 0 and dt >= ds * min_dur and dt <= ds * max(18.0, (audio_dur / n) * 4.0):
                    if dp[j] + wi > dp[i]:
                        dp[i] = dp[j] + wi
                        parent[i] = j
        best_end = max(range(m), key=lambda k: dp[k])
        chain: list[tuple[int, float, float]] = []
        cur = best_end
        while cur != -1:
            chain.append(candidates[cur])
            cur = parent[cur]
        chain.reverse()
        for si, ti, conf in chain:
            prev_i, prev_t, _ = anchors[-1]
            if ti >= prev_t + (si - prev_i) * min_dur and audio_dur - ti >= (n - si) * min_dur:
                anchors.append((si, ti, conf))

    anchors.append((n, audio_dur, 0.98))

    # Interpolate starts monotonically and snap to nearest spoken boundary
    starts: list[float] = [0.0] * n
    confs: list[float] = [0.85] * n
    for a_idx in range(len(anchors) - 1):
        i0, t0, c0 = anchors[a_idx]
        i1, t1, _ = anchors[a_idx + 1]
        span_n = max(1, i1 - i0)
        span_t = max(span_n * min_dur, t1 - t0)
        for k in range(span_n):
            idx = i0 + k
            if idx >= n:
                break
            if idx == 0:
                starts[0] = 0.0
                confs[0] = 0.98
                continue
            raw_t = t0 + (k / span_n) * span_t
            conf = c0 if k == 0 else 0.82
            if boundaries:
                nearest = min(boundaries, key=lambda b: abs(b - raw_t))
                dist = abs(nearest - raw_t)
                if dist <= 1.5:
                    raw_t = nearest
                    conf = max(conf, round(0.96 - dist * 0.12, 2))
                else:
                    conf = max(0.65, round(0.84 - min(0.19, dist * 0.03), 2))
            starts[idx] = raw_t
            confs[idx] = conf

    # Enforce strict monotonic order & minimum duration >= min_dur
    starts[0] = 0.0
    for i in range(1, n):
        min_allowed = starts[i - 1] + min_dur
        if starts[i] < min_allowed:
            starts[i] = min_allowed
    for i in range(n - 1, 0, -1):
        max_allowed = audio_dur - (n - i) * min_dur
        if starts[i] > max_allowed:
            starts[i] = max(starts[i - 1] + min_dur, max_allowed)

    # Build final gap-free timeline with climax shake cooldown
    last_shake_t = -999.0
    timeline: list[dict[str, Any]] = []
    for i in range(n):
        st = round(starts[i], 3)
        en = round(starts[i + 1], 3) if i < n - 1 else round(audio_dur, 3)
        if en < st:
            en = st
        spoken_parts = [
            s["text"] for s in whisper_segs
            if s["end"] >= st and s["start"] <= en
        ]
        spoken_text = " ".join(spoken_parts).strip()
        if len(spoken_text) > 160:
            spoken_text = spoken_text[:157].rstrip() + "..."

        has_shake = False
        if not no_shake and prompts[i]["raw_shake"] and (st - last_shake_t >= SHAKE_COOLDOWN_SEC):
            has_shake = True
            last_shake_t = st

        timeline.append({
            "index": i + 1,
            "image": images[i].name,
            "image_path": str(images[i].resolve()),
            "start": st,
            "end": en,
            "duration": round(en - st, 3),
            "confidence": round(float(confs[i]), 2),
            "text": spoken_text,
            "has_shake": has_shake,
        })

    return timeline


def _extract_audio_slice(audio_p: Path, start_sec: float, end_sec: float) -> Path:
    """Slice [start_sec, end_sec] into a temporary 16kHz mono WAV for fast Whisper sync."""
    fd, tmp_name = tempfile.mkstemp(suffix=".wav", prefix="ember_slice_")
    os.close(fd)
    tmp_wav = Path(tmp_name)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{start_sec:.3f}",
        "-to", f"{end_sec:.3f}",
        "-i", str(audio_p),
        "-ar", "16000", "-ac", "1",
        str(tmp_wav),
    ]
    subprocess.run(cmd, check=True)
    return tmp_wav


def run_whisper_match(
    audio_path: str | Path,
    images_dir: str | Path = "",
    prompt_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    model_size: str = "small",
    no_shake: bool = False,
    images_dirs: list[str | Path] | None = None,
    prompt_paths: list[str | Path] | None = None,
    sync_start: float = 0.0,
    sync_end: float | None = None,
) -> dict[str, Any]:
    """Run faster-whisper alignment, free VRAM, and write matched_timeline.json."""
    audio_p = Path(audio_path).resolve()
    if not audio_p.exists() or not audio_p.is_file():
        raise FileNotFoundError(f"Audio file not found: {audio_p}")

    combined_img_dirs: list[str | Path] = []
    if images_dirs:
        combined_img_dirs.extend([d for d in images_dirs if str(d).strip()])
    if images_dir and str(images_dir).strip():
        combined_img_dirs.append(images_dir)
    if not combined_img_dirs:
        raise ValueError("At least one Scene Images folder is required.")

    combined_prompt_paths: list[str | Path] = []
    if prompt_paths:
        combined_prompt_paths.extend([p for p in prompt_paths if str(p).strip()])
    if prompt_path and str(prompt_path).strip():
        combined_prompt_paths.append(prompt_path)

    first_img_p = Path(str(combined_img_dirs[0]).strip().strip('"')).resolve()
    out_p = Path(output_dir).resolve() if output_dir and str(output_dir).strip() else first_img_p.parent
    out_p.mkdir(parents=True, exist_ok=True)
    timeline_file = out_p / "matched_timeline.json"

    total_audio_dur = probe_audio_duration(audio_p)
    win_start = max(0.0, float(sync_start or 0.0))
    win_end = (
        total_audio_dur
        if (sync_end is None or float(sync_end) <= 0 or float(sync_end) > total_audio_dur)
        else float(sync_end)
    )
    if win_end <= win_start:
        raise ValueError(f"Audio sync end ({win_end:.2f}s) must be greater than start ({win_start:.2f}s).")
    win_dur = win_end - win_start
    is_sliced = win_start > 0.01 or win_end < (total_audio_dur - 0.01)

    images = discover_images(combined_img_dirs)
    prompts = _parse_prompt_blocks(combined_prompt_paths or None, len(images))

    tmp_slice: Path | None = None
    try:
        transcribe_target = audio_p
        if is_sliced:
            tmp_slice = _extract_audio_slice(audio_p, win_start, win_end)
            transcribe_target = tmp_slice
        whisper_segs, whisper_words, vram_released = _transcribe_with_faster_whisper(
            transcribe_target, model_size=model_size
        )
    finally:
        if tmp_slice and tmp_slice.exists():
            try:
                tmp_slice.unlink()
            except Exception:
                pass

    scenes = _align_scenes_monotonic(
        images=images,
        prompts=prompts,
        whisper_segs=whisper_segs,
        whisper_words=whisper_words,
        audio_dur=win_dur,
        no_shake=no_shake,
    )

    if win_start > 0.0:
        for s in scenes:
            s["start"] = round(s["start"] + win_start, 3)
            s["end"] = round(s["end"] + win_start, 3)
            s["duration"] = round(s["end"] - s["start"], 3)

    timeline_file.write_text(json.dumps(scenes, indent=2), encoding="utf-8")
    waveform = compute_waveform(audio_p, num_bars=120)
    match_accuracy = round(
        sum(s["confidence"] for s in scenes) / max(1, len(scenes)), 3
    )

    return {
        "ok": True,
        "timeline_path": str(timeline_file),
        "audio_path": str(audio_p),
        "images_dir": str(first_img_p),
        "images_dirs": [str(Path(str(d).strip().strip('"')).resolve()) for d in combined_img_dirs],
        "audio_duration": round(total_audio_dur, 3),
        "sync_start": round(win_start, 3),
        "sync_end": round(win_end, 3),
        "total_scenes": len(scenes),
        "match_accuracy": match_accuracy,
        "vram_released": vram_released,
        "waveform": waveform,
        "scenes": scenes,
    }


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "--transcribe":
        _aud = Path(sys.argv[2])
        _msize = sys.argv[3]
        _out_json = Path(sys.argv[4])
        _segs, _words, _ = _transcribe_in_process(_aud, _msize)
        _out_json.write_text(json.dumps({"segments": _segs, "words": _words}), encoding="utf-8")
