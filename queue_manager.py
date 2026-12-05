"""Auto-Render Batch Queue Manager for Ember Studio WebUI V2.

Persists queue items to render_queue.json and runs a lightweight background
Queue Worker Thread that chains Stage 1 (whisper_matcher.py -> free VRAM) ->
Stage 2 (render_engine.py with max_workers=5) hands-free when auto_start_next
is enabled.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from render_engine import RenderEngine
from whisper_matcher import run_whisper_match


class QueueManager:
    """Persistent batch queue with background auto-chaining worker."""

    def __init__(self, engine: RenderEngine, queue_file: Path) -> None:
        self.engine = engine
        self.queue_file = queue_file
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self.auto_start_next: bool = True
        self.items: list[dict[str, Any]] = []
        self._load()

        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker_thread.start()

    def _load(self) -> None:
        if not self.queue_file.exists():
            return
        try:
            data = json.loads(self.queue_file.read_text(encoding="utf-8"))
            self.auto_start_next = bool(data.get("auto_start_next", True))
            items = data.get("items", [])
            # Reset any interrupted RENDERING job back to QUEUED on startup
            for it in items:
                if it.get("status") == "RENDERING":
                    it["status"] = "QUEUED"
                    it["stage"] = None
            self.items = items
        except Exception:
            self.items = []

    def _save(self) -> None:
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "auto_start_next": self.auto_start_next,
            "items": self.items,
        }
        self.queue_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def get_list(self) -> dict[str, Any]:
        eng_status = self.engine.get_status()
        with self._lock:
            enriched: list[dict[str, Any]] = []
            for it in self.items:
                copy_it = dict(it)
                if copy_it.get("status") == "RENDERING" and eng_status.get("job_id") == copy_it.get("id"):
                    total = max(1, eng_status.get("total_segments", 0))
                    done = eng_status.get("completed_segments", 0)
                    if eng_status["status"] == "WHISPER":
                        copy_it["stage"] = "WHISPER"
                        copy_it["progress"] = 5.0
                    elif eng_status["status"] == "STITCHING":
                        copy_it["stage"] = "STITCHING"
                        bat_tot = max(1, eng_status.get("total_batches", 1))
                        bat_done = eng_status.get("completed_batches", 0)
                        copy_it["progress"] = round(90.0 + (bat_done / bat_tot) * 9.0, 1)
                    else:
                        copy_it["stage"] = "RENDERING"
                        copy_it["progress"] = round((done / total) * 90.0, 1)
                    copy_it["seg_per_min"] = eng_status.get("seg_per_min", 0.0)
                    copy_it["eta_sec"] = eng_status.get("eta_sec", 0.0)
                enriched.append(copy_it)
            return {
                "ok": True,
                "auto_start_next": self.auto_start_next,
                "items": enriched,
            }

    def add_item(
        self,
        project_name: str,
        audio_path: str,
        images_dir: str,
        output_dir: str = "",
        prompt_path: str = "",
        timeline_path: str = "",
        run_whisper: bool = True,
        model_size: str = "small",
        no_shake: bool = False,
    ) -> dict[str, Any]:
        out_dir = output_dir.strip() if output_dir and output_dir.strip() else str(Path(images_dir).resolve().parent / "output")
        item = {
            "id": f"job_{uuid.uuid4().hex[:10]}",
            "project_name": project_name.strip() or Path(images_dir).name,
            "audio_path": str(Path(audio_path).resolve()),
            "images_dir": str(Path(images_dir).resolve()),
            "prompt_path": str(Path(prompt_path).resolve()) if prompt_path and prompt_path.strip() else "",
            "output_dir": str(Path(out_dir).resolve()),
            "timeline_path": str(Path(timeline_path).resolve()) if timeline_path and timeline_path.strip() else "",
            "run_whisper": bool(run_whisper),
            "model_size": model_size or "small",
            "no_shake": bool(no_shake),
            "status": "QUEUED",
            "stage": None,
            "progress": 0.0,
            "seg_per_min": 0.0,
            "eta_sec": 0.0,
            "match_accuracy": 0.0,
            "total_scenes": 0,
            "output_file": "",
            "error": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self.items.append(item)
            self._save()
        return dict(item)

    def remove_item(self, item_id: str) -> bool:
        with self._lock:
            before = len(self.items)
            self.items = [it for it in self.items if it["id"] != item_id]
            removed = len(self.items) < before
            if removed:
                self._save()
            return removed

    def retry_item(self, item_id: str) -> bool:
        """Return a failed job to the queue without changing its project inputs."""
        with self._lock:
            for item in self.items:
                if item["id"] == item_id and item.get("status") == "ERROR":
                    item.update({
                        "status": "QUEUED",
                        "stage": None,
                        "progress": 0.0,
                        "seg_per_min": 0.0,
                        "eta_sec": 0.0,
                        "error": None,
                    })
                    self._save()
                    return True
            return False

    def reorder(self, ordered_ids: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            by_id = {it["id"]: it for it in self.items}
            new_list = [by_id[i] for i in ordered_ids if i in by_id]
            seen = set(ordered_ids)
            for it in self.items:
                if it["id"] not in seen:
                    new_list.append(it)
            self.items = new_list
            self._save()
            return [dict(it) for it in self.items]

    def toggle_auto(self, auto_start_next: bool | None = None) -> bool:
        with self._lock:
            if auto_start_next is None:
                self.auto_start_next = not self.auto_start_next
            else:
                self.auto_start_next = bool(auto_start_next)
            self._save()
            return self.auto_start_next

    def _pick_next_queued(self) -> dict[str, Any] | None:
        with self._lock:
            if not self.auto_start_next:
                return None
            if any(it.get("status") == "RENDERING" for it in self.items):
                return None
            for it in self.items:
                if it.get("status") == "QUEUED":
                    it["status"] = "RENDERING"
                    it["stage"] = "WHISPER" if it.get("run_whisper") else "RENDERING"
                    it["error"] = None
                    self._save()
                    return dict(it)
        return None

    def _update_item(self, item_id: str, **fields: Any) -> None:
        with self._lock:
            for it in self.items:
                if it["id"] == item_id:
                    it.update(fields)
                    break
            self._save()

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self.engine.is_running():
                    time.sleep(1.0)
                    continue

                job = self._pick_next_queued()
                if not job:
                    time.sleep(1.0)
                    continue

                job_id = job["id"]
                tl_path_str = job.get("timeline_path") or ""
                tl_exists = bool(tl_path_str and Path(tl_path_str).exists())
                default_tl = Path(job["output_dir"]) / "matched_timeline.json"
                if not tl_exists and default_tl.exists():
                    tl_path_str = str(default_tl)
                    tl_exists = True

                # Stage 1: Whisper Sync (if enabled and no matched_timeline.json yet)
                if job.get("run_whisper", True) and not tl_exists:
                    self.engine.set_stage("WHISPER", project_name=job["project_name"], job_id=job_id)
                    self._update_item(job_id, stage="WHISPER", progress=2.0)
                    res = run_whisper_match(
                        audio_path=job["audio_path"],
                        images_dir=job["images_dir"],
                        prompt_path=job.get("prompt_path") or None,
                        output_dir=job["output_dir"],
                        model_size=job.get("model_size", "small"),
                        no_shake=job.get("no_shake", False),
                    )
                    tl_path_str = res["timeline_path"]
                    self._update_item(
                        job_id,
                        timeline_path=tl_path_str,
                        match_accuracy=res["match_accuracy"],
                        total_scenes=res["total_scenes"],
                        stage="RENDERING",
                    )

                if not tl_path_str or not Path(tl_path_str).exists():
                    raise FileNotFoundError("No matched_timeline.json available for render")

                # Stage 2: NVENC Multi-Core Render
                self._update_item(job_id, stage="RENDERING")
                out_mp4 = self.engine.run_sync(
                    timeline_path=tl_path_str,
                    audio_path=job["audio_path"],
                    output_dir=job["output_dir"],
                    project_name=job["project_name"],
                    job_id=job_id,
                    no_shake=job.get("no_shake", False),
                )
                final_stat = self.engine.get_status()
                self._update_item(
                    job_id,
                    status="COMPLETED",
                    stage="DONE",
                    progress=100.0,
                    seg_per_min=final_stat.get("seg_per_min", 0.0),
                    eta_sec=0.0,
                    output_file=out_mp4,
                )
            except Exception as exc:
                if "job_id" in locals():
                    self._update_item(job_id, status="ERROR", stage=None, error=str(exc))
                time.sleep(1.0)


def open_folder_in_explorer(folder_path: str | Path) -> str:
    """Open a directory (or parent of a file) in Windows Explorer."""
    p = Path(folder_path).resolve()
    target = p if p.is_dir() else p.parent
    if not target.exists():
        raise FileNotFoundError(f"Folder does not exist: {target}")
    if hasattr(os, "startfile"):
        os.startfile(str(target))
    return str(target)
