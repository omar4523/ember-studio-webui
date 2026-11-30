"""Scene Checker for Ember Studio WebUI V2.

Audits expected #Tag prompt blocks (.txt file or folder of batch .txt files)
against downloaded scene images:
  1. Missing image check (strict token-boundary #Tag matching)
  2. File integrity check (non-empty, >= min_kb, Pillow decode verify)
  3. Aspect ratio check (9:16 vertical, 16:9 horizontal, or auto)
  4. Perceptual duplicate check (dhash hamming distance <= 4)
  5. Auto-generates RETRY_scenes.txt for missing/flagged scenes
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from PIL import Image

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _dhash(im: Image.Image, size: int = 8) -> int:
    gray = im.convert("L").resize((size + 1, size), Image.Resampling.BILINEAR)
    px = list(gray.getdata())
    bits = 0
    for row in range(size):
        offset = row * (size + 1)
        for col in range(size):
            bits = (bits << 1) | (1 if px[offset + col] > px[offset + col + 1] else 0)
    return bits


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def parse_prompt_blocks(txt_path: Path) -> list[tuple[str, str, str]]:
    """Return list of (tag, prompt_text, source_filename) from a .txt file."""
    text = txt_path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return []
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    items: list[tuple[str, str, str]] = []
    for idx, block in enumerate(blocks, 1):
        m = re.search(r"#([A-Za-z0-9_]+)\s*$", block)
        if m:
            tag = m.group(1)
        else:
            # Fallback: look for any #Tag in the block, or synthesize scene_XXX
            m_any = re.search(r"#([A-Za-z0-9_]+)", block)
            tag = m_any.group(1) if m_any else f"scene_{idx:03d}"
        items.append((tag, block, txt_path.name))
    return items


def collect_expected_scenes(prompts_paths: Path | str | list[Path | str]) -> list[tuple[str, str, str]]:
    """Collect (tag, prompt_text, source_filename) from one or more .txt files or folders."""
    raw_list = prompts_paths if isinstance(prompts_paths, list) else [prompts_paths]
    resolved_inputs: list[Path] = []
    seen: set[str] = set()

    for entry in raw_list:
        for part in str(entry).splitlines():
            cleaned = part.strip().strip('"')
            if not cleaned:
                continue
            p = Path(cleaned).resolve()
            if not p.exists() and not p.suffix and p.with_suffix(".txt").exists():
                p = p.with_suffix(".txt").resolve()
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                resolved_inputs.append(p)

    if not resolved_inputs:
        raise ValueError("At least one prompts .txt file or folder is required.")

    all_items: list[tuple[str, str, str]] = []
    for p in resolved_inputs:
        if not p.exists():
            raise FileNotFoundError(f"Prompts path not found: {p}")
        if p.is_file():
            all_items.extend(parse_prompt_blocks(p))
        else:
            txt_files = sorted(
                [f for f in p.iterdir() if f.is_file() and f.suffix.lower() == ".txt" and not f.name.upper().startswith("RETRY_")],
                key=lambda f: f.name.lower(),
            )
            for tf in txt_files:
                all_items.extend(parse_prompt_blocks(tf))
    return all_items


def index_images(images_dirs: Path | str | list[Path | str]) -> list[Path]:
    """Recursively index all image files across one or more folders."""
    raw_list = images_dirs if isinstance(images_dirs, list) else [images_dirs]
    resolved_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    for entry in raw_list:
        for part in str(entry).splitlines():
            cleaned = part.strip().strip('"')
            if not cleaned:
                continue
            p = Path(cleaned).resolve()
            if not p.exists() and not p.suffix and p.with_suffix(".txt").exists():
                p = p.with_suffix(".txt").resolve()
            key = str(p).lower()
            if key not in seen_dirs:
                seen_dirs.add(key)
                resolved_dirs.append(p)

    if not resolved_dirs:
        raise ValueError("At least one Scene Images folder is required.")

    files: list[Path] = []
    seen_files: set[str] = set()
    for d in resolved_dirs:
        if not d.exists() or not d.is_dir():
            raise FileNotFoundError(f"Images folder not found: {d}")
        for root, _, fnames in os.walk(d):
            for fn in sorted(fnames):
                p = Path(root) / fn
                if p.suffix.lower() in IMAGE_EXTS:
                    fkey = str(p.resolve()).lower()
                    if fkey not in seen_files:
                        seen_files.add(fkey)
                        files.append(p)
    return files


def match_tag_to_images(tag: str, image_files: list[Path]) -> list[Path]:
    """Match #Tag against image filenames using strict token boundaries."""
    pat = re.compile(rf"(?:^|[^A-Za-z0-9]){re.escape(tag)}(?:$|[^A-Za-z0-9])", re.IGNORECASE)
    return [p for p in image_files if pat.search(p.stem)]


def _resolve_expected_ar(expected_ar: str, tag: str, source_file: str) -> str:
    if expected_ar != "auto":
        return expected_ar
    hint = f"{tag} {source_file}".lower()
    if "16x9" in hint or "16_9" in hint or "endscreen" in hint or "landscape" in hint:
        return "16:9"
    return "9:16"


def run_scene_check(
    prompts_path: str = "",
    images_dir: str = "",
    expected_ar: str = "auto",
    min_kb: int = 30,
    check_duplicates: bool = True,
    output_dir: str | None = None,
    prompts_paths: list[str] | None = None,
    images_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """Run full scene audit across one or more prompt files and image folders."""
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

    first_img_dir = Path(combined_images[0].strip().strip('"')).resolve()
    out_dir = Path(output_dir).resolve() if output_dir and output_dir.strip() else first_img_dir

    expected = collect_expected_scenes(combined_prompts)
    image_files = index_images(combined_images)
    min_bytes = max(1, int(min_kb)) * 1024

    items: list[dict[str, Any]] = []
    retry_blocks: list[str] = []
    healthy_count = 0
    missing_count = 0
    flagged_count = 0
    duplicate_count = 0

    prev_hash: int | None = None
    prev_tag: str | None = None

    for idx, (tag, prompt_text, source_file) in enumerate(expected, 1):
        target_ar = _resolve_expected_ar(expected_ar, tag, source_file)
        matches = match_tag_to_images(tag, image_files)

        if not matches:
            missing_count += 1
            flagged_count += 1
            retry_blocks.append(prompt_text)
            items.append({
                "index": idx,
                "tag": tag,
                "source_file": source_file,
                "status": "MISSING",
                "issues": ["missing_file"],
                "image_path": "",
                "filename": "",
                "width": 0,
                "height": 0,
                "size_kb": 0.0,
                "expected_ar": target_ar,
                "prompt": prompt_text,
            })
            continue

        # Prefer largest file when multiple copies exist (e.g. "0_00 (1).png")
        img_path = max(matches, key=lambda p: p.stat().st_size)
        size_bytes = img_path.stat().st_size
        size_kb = round(size_bytes / 1024.0, 1)
        issues: list[str] = []
        width, height = 0, 0

        if size_bytes < min_bytes:
            issues.append(f"too_small ({size_kb} KB < {min_kb} KB)")

        try:
            with Image.open(img_path) as im:
                im.verify()
            with Image.open(img_path) as im:
                width, height = im.size
                ratio = width / max(1, height)
                if target_ar == "9:16" and not (0.48 <= ratio <= 0.68):
                    issues.append(f"wrong_aspect_ratio ({width}x{height}, expected 9:16)")
                elif target_ar == "16:9" and not (1.55 <= ratio <= 2.00):
                    issues.append(f"wrong_aspect_ratio ({width}x{height}, expected 16:9)")

                if check_duplicates:
                    cur_hash = _dhash(im)
                    if prev_hash is not None and _hamming(prev_hash, cur_hash) <= 4:
                        duplicate_count += 1
                        issues.append(f"duplicate_of_#{prev_tag}")
                    prev_hash = cur_hash
                    prev_tag = tag
        except Exception as exc:
            issues.append(f"corrupt_image ({exc})")

        if issues:
            flagged_count += 1
            retry_blocks.append(prompt_text)
            status = "FLAGGED"
        else:
            healthy_count += 1
            status = "OK"

        items.append({
            "index": idx,
            "tag": tag,
            "source_file": source_file,
            "status": status,
            "issues": issues,
            "image_path": str(img_path.resolve()),
            "filename": img_path.name,
            "width": width,
            "height": height,
            "size_kb": size_kb,
            "expected_ar": target_ar,
            "prompt": prompt_text,
        })

    retry_text = "\n\n".join(retry_blocks) + ("\n" if retry_blocks else "")
    retry_file_path = ""
    if retry_blocks:
        out_dir.mkdir(parents=True, exist_ok=True)
        rf = out_dir / "RETRY_scenes.txt"
        rf.write_text(retry_text, encoding="utf-8")
        retry_file_path = str(rf.resolve())

    return {
        "ok": True,
        "total_expected": len(expected),
        "total_images_scanned": len(image_files),
        "healthy_count": healthy_count,
        "missing_count": missing_count,
        "flagged_count": flagged_count,
        "duplicate_count": duplicate_count,
        "retry_file_path": retry_file_path,
        "retry_text": retry_text,
        "items": items,
    }
