"""Image Arranger for Ember Studio WebUI V2.

Arranges scene images from one or more folders into a single sequentially
numbered output folder (`0001_<tag>.ext`, `0002_<tag>.ext`, ...) according to
the timestamps / #Tags in one or more prompt .txt files.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from scene_checker import collect_expected_scenes, index_images, match_tag_to_images

TS_TAG_RE = re.compile(r"^(\d+)_(\d{2})$")


def _tag_sort_key(idx: int, tag: str) -> tuple[int, float, int]:
    """Sort key for chronological timestamp ordering (MM_SS -> seconds)."""
    m = TS_TAG_RE.match(tag)
    if m:
        sec = int(m.group(1)) * 60 + int(m.group(2))
        return (0, float(sec), idx)
    # Non-timestamp tags (e.g. EndScreen_16x9) go after timestamped scenes in original order
    return (1, float(idx), idx)


def run_image_arrange(
    prompts_paths: list[str] | None = None,
    prompts_path: str = "",
    images_dirs: list[str] | None = None,
    images_dir: str = "",
    output_dir: str = "",
    sort_mode: str = "timestamp",
    copy_mode: bool = True,
    add_prefix: bool = False,
) -> dict[str, Any]:
    """Arrange matched scene images sequentially by timestamp or prompt order."""
    combined_prompts: list[str] = []
    if prompts_paths:
        combined_prompts.extend([p for p in prompts_paths if str(p).strip()])
    if prompts_path and prompts_path.strip():
        combined_prompts.append(prompts_path.strip())

    combined_images: list[str] = []
    if images_dirs:
        combined_images.extend([d for d in images_dirs if str(d).strip()])
    if images_dir and images_dir.strip():
        combined_images.append(images_dir.strip())

    if not combined_images:
        raise ValueError("At least one Scene Images folder is required.")

    expected = collect_expected_scenes(combined_prompts)
    image_files = index_images(combined_images)

    if sort_mode == "timestamp":
        ordered = [
            item for _, item in sorted(
                enumerate(expected),
                key=lambda pair: _tag_sort_key(pair[0], pair[1][0]),
            )
        ]
    else:
        ordered = expected

    first_img_dir = Path(combined_images[0].strip().strip('"')).resolve()
    out_p = Path(output_dir.strip().strip('"')).resolve() if output_dir and output_dir.strip() else (first_img_dir.parent / "arranged_scenes")
    out_p.mkdir(parents=True, exist_ok=True)

    arranged: list[dict[str, Any]] = []
    missing_tags: list[str] = []
    seq = 0

    for tag, prompt_text, source_file in ordered:
        matches = match_tag_to_images(tag, image_files)
        if not matches:
            missing_tags.append(tag)
            continue

        src = max(matches, key=lambda p: p.stat().st_size)
        seq += 1
        safe_tag = re.sub(r"[^A-Za-z0-9_-]", "_", tag)
        dest_name = f"{seq:04d}_{safe_tag}{src.suffix.lower()}" if add_prefix else f"{safe_tag}{src.suffix.lower()}"
        dest = out_p / dest_name

        if src.resolve() != dest.resolve():
            if copy_mode:
                shutil.copy2(src, dest)
            else:
                shutil.move(str(src), str(dest))

        m_ts = TS_TAG_RE.match(tag)
        ts_sec = (int(m_ts.group(1)) * 60 + int(m_ts.group(2))) if m_ts else None

        arranged.append({
            "seq": seq,
            "tag": tag,
            "timestamp_sec": ts_sec,
            "source_file": source_file,
            "original_name": src.name,
            "arranged_name": dest_name,
            "arranged_path": str(dest.resolve()),
        })

    manifest_path = out_p / "arranged_manifest.json"
    manifest_path.write_text(json.dumps(arranged, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "output_dir": str(out_p),
        "manifest_path": str(manifest_path),
        "total_expected": len(ordered),
        "arranged_count": len(arranged),
        "missing_count": len(missing_tags),
        "missing_tags": missing_tags,
        "items": arranged,
    }
