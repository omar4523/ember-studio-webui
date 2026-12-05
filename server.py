"""FastAPI + Uvicorn server for Ember Studio WebUI V2."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import sys
import threading
from typing import Any
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from image_arranger import run_image_arrange
from audio_stitcher import AUDIO_EXTS, stitch_audio_files
from instagram_parts import VIDEO_EXTS, VideoSplitStopped, split_video_into_parts
from queue_manager import QueueManager, open_folder_in_explorer
from render_engine import RenderEngine
from scene_checker import run_scene_check
from video_analyzer import _classify_pacing, run_video_analysis
from whisper_matcher import IMAGE_EXTS, compute_waveform, probe_audio_duration, run_whisper_match

STATIC_DIR = APP_DIR / "static"
UPLOAD_DIR = APP_DIR / "_uploads"
QUEUE_FILE = APP_DIR / "render_queue.json"
DEFAULT_BROWSE_ROOT = Path(r"c:\video file")

STATIC_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

engine = RenderEngine()
queue_mgr = QueueManager(engine=engine, queue_file=QUEUE_FILE)

# In-memory cache of the most recent Whisper timeline result for Page 1 -> Page 2 handoff
_latest_whisper_state: dict[str, Any] = {}

app = FastAPI(title="Ember Studio WebUI V2", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------- Pydantic Request Models ----------------
class WhisperRunReq(BaseModel):
    audio_path: str
    images_dir: str = ""
    images_dirs: list[str] = []
    prompt_path: str | None = ""
    prompt_paths: list[str] = []
    output_dir: str | None = ""
    model_size: str = "small"
    no_shake: bool = False
    sync_start: float = 0.0
    sync_end: float | None = None


class WhisperSaveReq(BaseModel):
    timeline_path: str | None = ""
    audio_path: str | None = ""
    images_dir: str | None = ""
    audio_duration: float | None = None
    scenes: list[dict[str, Any]]


class RenderStartReq(BaseModel):
    timeline_path: str | None = ""
    audio_path: str
    output_dir: str | None = ""
    output_name: str | None = ""
    project_name: str | None = "Ember Project"
    max_workers: int | None = None
    auto_heal: bool | None = None
    auto_fallback: bool | None = None
    no_shake: bool = False


class RenderConfigReq(BaseModel):
    max_workers: int | None = None
    auto_heal: bool | None = None
    auto_fallback: bool | None = None


class QueueAddReq(BaseModel):
    project_name: str
    audio_path: str
    images_dir: str
    prompt_path: str | None = ""
    output_dir: str | None = ""
    timeline_path: str | None = ""
    run_whisper: bool = True
    model_size: str = "small"
    no_shake: bool = False


class QueueRemoveReq(BaseModel):
    id: str


class QueueReorderReq(BaseModel):
    ordered_ids: list[str]


class QueueToggleAutoReq(BaseModel):
    auto_start_next: bool | None = None


class OpenFolderReq(BaseModel):
    path: str


class SceneCheckReq(BaseModel):
    prompts_path: str = ""
    prompts_paths: list[str] = []
    images_dir: str = ""
    images_dirs: list[str] = []
    expected_ar: str = "auto"
    min_kb: int = 30
    check_duplicates: bool = True
    output_dir: str | None = ""


class VideoAnalyzeReq(BaseModel):
    video_path: str
    output_dir: str | None = ""
    threshold: float = 0.28
    sync_audio: bool = True
    model_size: str = "small"
    start_sec: float = 0.0
    end_sec: float | None = None


class InstagramPartsReq(BaseModel):
    video_path: str
    output_dir: str = ""
    part_duration_sec: float = 90.0
    start_sec: float = 0.0
    end_sec: float | None = None


class AudioStitchReq(BaseModel):
    audio_paths: list[str]
    output_dir: str = ""
    output_name: str = "stitched_audio.mp3"


# ---------------- SPA Routes ----------------
def _serve_spa() -> FileResponse:
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(status_code=404, detail="Frontend static/index.html not found")
    return FileResponse(idx)


@app.get("/")
@app.get("/overview")
@app.get("/whisper")
@app.get("/render")
@app.get("/queue")
@app.get("/checker")
@app.get("/analyze")
@app.get("/profiles")
@app.get("/arrange")
@app.get("/parts")
@app.get("/audio")
def spa_routes() -> FileResponse:
    return _serve_spa()


# ---------------- Page 1: Whisper Endpoints ----------------
@app.post("/api/whisper/upload")
async def api_whisper_upload(
    file: UploadFile = File(...),
    kind: str = Form("audio"),
) -> dict[str, Any]:
    safe_name = Path(file.filename or "upload.bin").name
    dest = UPLOAD_DIR / safe_name
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)

    info: dict[str, Any] = {
        "ok": True,
        "kind": kind,
        "path": str(dest.resolve()),
        "filename": safe_name,
        "size": dest.stat().st_size,
    }
    if kind == "audio" or dest.suffix.lower() in {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}:
        try:
            info["duration"] = round(probe_audio_duration(dest), 3)
        except Exception:
            info["duration"] = 0.0
    return info


@app.post("/api/whisper/run")
async def api_whisper_run(req: WhisperRunReq) -> dict[str, Any]:
    try:
        proj = Path(req.images_dir).name if req.images_dir else (Path(req.images_dirs[0]).name if req.images_dirs else "Whisper Project")
        engine.set_stage("WHISPER", project_name=proj)
        result = await asyncio.to_thread(
            run_whisper_match,
            audio_path=req.audio_path,
            images_dir=req.images_dir,
            images_dirs=req.images_dirs,
            prompt_path=req.prompt_path or None,
            prompt_paths=req.prompt_paths,
            output_dir=req.output_dir or None,
            model_size=req.model_size,
            no_shake=req.no_shake,
            sync_start=req.sync_start,
            sync_end=req.sync_end,
        )
        _latest_whisper_state.clear()
        _latest_whisper_state.update(result)
        return result
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404 if isinstance(exc, FileNotFoundError) else 400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    finally:
        if engine.status == "WHISPER":
            engine.set_stage("IDLE")


@app.get("/api/whisper/timeline")
def api_whisper_get_timeline(path: str | None = Query(None)) -> dict[str, Any]:
    if path and path.strip():
        p = Path(path).resolve()
        if not p.exists():
            raise HTTPException(status_code=404, detail=f"Timeline not found: {p}")
        scenes = json.loads(p.read_text(encoding="utf-8"))
        dur = max((float(s.get("end", 0.0)) for s in scenes), default=0.0)
        acc = round(sum(float(s.get("confidence", 0.85)) for s in scenes) / max(1, len(scenes)), 3)
        return {
            "ok": True,
            "timeline_path": str(p),
            "audio_duration": dur,
            "total_scenes": len(scenes),
            "match_accuracy": acc,
            "vram_released": True,
            "waveform": _latest_whisper_state.get("waveform", [0.25] * 120),
            "scenes": scenes,
        }
    if _latest_whisper_state:
        return _latest_whisper_state
    return {"ok": False, "error": "No active timeline loaded yet", "scenes": []}


@app.post("/api/whisper/timeline")
def api_whisper_save_timeline(req: WhisperSaveReq) -> dict[str, Any]:
    tl_path_str = req.timeline_path or _latest_whisper_state.get("timeline_path")
    if not tl_path_str:
        base_dir = Path(req.images_dir).resolve().parent if req.images_dir else APP_DIR
        tl_path = base_dir / "matched_timeline.json"
    else:
        tl_path = Path(tl_path_str).resolve()

    tl_path.parent.mkdir(parents=True, exist_ok=True)
    scenes = req.scenes
    for i, s in enumerate(scenes):
        st = float(s.get("start", 0.0))
        en = float(s.get("end", st + 2.0))
        s["index"] = i + 1
        s["start"] = round(st, 3)
        s["end"] = round(en, 3)
        s["duration"] = round(max(0.1, en - st), 3)

    tl_path.write_text(json.dumps(scenes, indent=2), encoding="utf-8")
    acc = round(sum(float(s.get("confidence", 0.9)) for s in scenes) / max(1, len(scenes)), 3)
    dur = req.audio_duration or max((float(s.get("end", 0.0)) for s in scenes), default=0.0)

    _latest_whisper_state.update({
        "ok": True,
        "timeline_path": str(tl_path),
        "audio_path": req.audio_path or _latest_whisper_state.get("audio_path", ""),
        "images_dir": req.images_dir or _latest_whisper_state.get("images_dir", ""),
        "audio_duration": dur,
        "total_scenes": len(scenes),
        "match_accuracy": acc,
        "scenes": scenes,
    })
    return {
        "ok": True,
        "timeline_path": str(tl_path),
        "total_scenes": len(scenes),
        "match_accuracy": acc,
    }


# ---------------- Page 2: Render Endpoints ----------------
@app.post("/api/render/start")
def api_render_start(req: RenderStartReq) -> dict[str, Any]:
    tl_path = req.timeline_path or _latest_whisper_state.get("timeline_path", "")
    if not tl_path or not Path(tl_path).exists():
        raise HTTPException(status_code=400, detail="Valid timeline_path is required")
    if not Path(req.audio_path).exists():
        raise HTTPException(status_code=404, detail=f"Audio file not found: {req.audio_path}")

    out_dir = req.output_dir.strip() if req.output_dir and req.output_dir.strip() else str(Path(tl_path).parent / "output")
    scenes = json.loads(Path(tl_path).read_text(encoding="utf-8"))
    try:
        job_id = engine.start_async(
            timeline_path=tl_path,
            audio_path=req.audio_path,
            output_dir=out_dir,
            output_name=req.output_name,
            project_name=req.project_name or "Ember Project",
            max_workers=req.max_workers,
            auto_heal=req.auto_heal,
            auto_fallback=req.auto_fallback,
            no_shake=req.no_shake,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return {
        "ok": True,
        "job_id": job_id,
        "status": "RENDERING",
        "total_segments": len(scenes),
        "total_batches": (len(scenes) + 24) // 25,
    }


@app.post("/api/render/stop")
def api_render_stop() -> dict[str, Any]:
    engine.stop()
    return {"ok": True, "status": "STOPPING"}


@app.post("/api/render/config")
def api_render_config(req: RenderConfigReq) -> dict[str, Any]:
    cfg = engine.set_config(
        max_workers=req.max_workers,
        auto_heal=req.auto_heal,
        auto_fallback=req.auto_fallback,
    )
    return {"ok": True, "config": cfg}


@app.get("/api/render/status")
def api_render_status() -> dict[str, Any]:
    return engine.get_status()


# ---------------- Page 3: Queue Endpoints ----------------
@app.get("/api/queue/list")
def api_queue_list() -> dict[str, Any]:
    return queue_mgr.get_list()


@app.post("/api/queue/add")
def api_queue_add(req: QueueAddReq) -> dict[str, Any]:
    item = queue_mgr.add_item(
        project_name=req.project_name,
        audio_path=req.audio_path,
        images_dir=req.images_dir,
        output_dir=req.output_dir or "",
        prompt_path=req.prompt_path or "",
        timeline_path=req.timeline_path or "",
        run_whisper=req.run_whisper,
        model_size=req.model_size,
        no_shake=req.no_shake,
    )
    return {"ok": True, "item": item}


@app.delete("/api/queue/remove")
def api_queue_remove_delete(id: str = Query(...)) -> dict[str, Any]:
    return {"ok": queue_mgr.remove_item(id)}


@app.post("/api/queue/remove")
def api_queue_remove_post(req: QueueRemoveReq) -> dict[str, Any]:
    return {"ok": queue_mgr.remove_item(req.id)}


@app.post("/api/queue/retry")
def api_queue_retry(req: QueueRemoveReq) -> dict[str, Any]:
    retried = queue_mgr.retry_item(req.id)
    if not retried:
        raise HTTPException(status_code=404, detail="Failed queue job not found.")
    return {"ok": True}


@app.post("/api/queue/reorder")
def api_queue_reorder(req: QueueReorderReq) -> dict[str, Any]:
    items = queue_mgr.reorder(req.ordered_ids)
    return {"ok": True, "items": items}


@app.post("/api/queue/toggle-auto")
def api_queue_toggle_auto(req: QueueToggleAutoReq | None = None) -> dict[str, Any]:
    val = queue_mgr.toggle_auto(req.auto_start_next if req else None)
    return {"ok": True, "auto_start_next": val}


# ---------------- Page 4: Scene Checker Endpoints ----------------
@app.post("/api/checker/upload")
async def api_checker_upload(files: list[UploadFile] = File(...)) -> dict[str, Any]:
    checker_dir = UPLOAD_DIR / "checker"
    checker_dir.mkdir(parents=True, exist_ok=True)
    uploaded: list[dict[str, Any]] = []
    for file in files:
        safe_name = Path(file.filename or "prompts.txt").name
        dest = checker_dir / safe_name
        with dest.open("wb") as f:
            shutil.copyfileobj(file.file, f)
        uploaded.append({
            "filename": safe_name,
            "path": str(dest.resolve()),
            "size": dest.stat().st_size,
        })
    return {"ok": True, "files": uploaded}


@app.post("/api/checker/run")
async def api_checker_run(req: SceneCheckReq) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            run_scene_check,
            prompts_path=req.prompts_path,
            prompts_paths=req.prompts_paths,
            images_dir=req.images_dir,
            images_dirs=req.images_dirs,
            expected_ar=req.expected_ar,
            min_kb=req.min_kb,
            check_duplicates=req.check_duplicates,
            output_dir=req.output_dir or None,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404 if isinstance(exc, FileNotFoundError) else 400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------- Page 5: Video Analyzer Endpoints ----------------
_analyze_lock = threading.Lock()
_analyze_stop_event = threading.Event()
_analyze_state: dict[str, Any] = {
    "status": "IDLE",
    "stage": "Ready",
    "progress": 0.0,
    "error": None,
    "result": None,
}


def _run_analyze_bg(req: VideoAnalyzeReq) -> None:
    def on_prog(stage: str, pct: float) -> None:
        with _analyze_lock:
            _analyze_state["stage"] = stage
            _analyze_state["progress"] = pct

    try:
        res = run_video_analysis(
            video_path=req.video_path,
            output_dir=req.output_dir or None,
            threshold=req.threshold,
            sync_audio=req.sync_audio,
            model_size=req.model_size,
            start_sec=req.start_sec,
            end_sec=req.end_sec,
            progress_cb=on_prog,
            stop_event=_analyze_stop_event,
        )
        with _analyze_lock:
            _analyze_state["status"] = "COMPLETED"
            _analyze_state["stage"] = "Complete!"
            _analyze_state["progress"] = 100.0
            _analyze_state["result"] = res
            _analyze_state["error"] = None
    except InterruptedError:
        with _analyze_lock:
            _analyze_state["status"] = "STOPPED"
            _analyze_state["stage"] = "Stopped by user"
            _analyze_state["error"] = None
    except Exception as exc:
        with _analyze_lock:
            _analyze_state["status"] = "ERROR"
            _analyze_state["stage"] = str(exc)
            _analyze_state["error"] = str(exc)


@app.post("/api/analyze/run")
def api_analyze_run(req: VideoAnalyzeReq) -> dict[str, Any]:
    vp = Path(req.video_path.strip().strip('"')).resolve()
    if not vp.exists() or not vp.is_file():
        raise HTTPException(status_code=404, detail=f"Video file not found: {vp}")
    with _analyze_lock:
        if _analyze_state["status"] == "RUNNING":
            raise HTTPException(status_code=409, detail="Video analysis is already running.")
        _analyze_stop_event.clear()
        _analyze_state["status"] = "RUNNING"
        _analyze_state["stage"] = "Starting video analysis..."
        _analyze_state["progress"] = 1.0
        _analyze_state["error"] = None
        _analyze_state["result"] = None

    t = threading.Thread(target=_run_analyze_bg, args=(req,), daemon=True)
    t.start()
    return {"ok": True, "status": "RUNNING"}


@app.get("/api/analyze/status")
def api_analyze_status() -> dict[str, Any]:
    with _analyze_lock:
        return dict(_analyze_state)


@app.post("/api/analyze/stop")
def api_analyze_stop() -> dict[str, Any]:
    _analyze_stop_event.set()
    return {"ok": True, "status": "STOPPING"}


class AnalyzeLoadReq(BaseModel):
    path: str


class ImageArrangeReq(BaseModel):
    prompts_path: str = ""
    prompts_paths: list[str] = []
    images_dir: str = ""
    images_dirs: list[str] = []
    output_dir: str = ""
    sort_mode: str = "timestamp"
    copy_mode: bool = True
    add_prefix: bool = False


@app.post("/api/analyze/load")
def api_analyze_load(req: AnalyzeLoadReq) -> dict[str, Any]:
    p = Path(req.path.strip().strip('"')).resolve()
    if p.is_dir():
        p = p / "video_analysis.json"
    elif p.is_file() and p.suffix.lower() in {".mp4", ".mkv", ".mov", ".avi", ".webm"}:
        cand = p.parent / f"{p.stem}_analysis" / "video_analysis.json"
        if cand.exists():
            p = cand
    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail=f"Saved analysis not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


@app.post("/api/analyze/reclassify")
def api_analyze_reclassify(req: AnalyzeLoadReq) -> dict[str, Any]:
    """Re-run improved multi-signal FIGHT/NORMAL/CALM pacing classifier on saved analysis."""
    p = Path(req.path.strip().strip('"')).resolve()
    if p.is_dir():
        p = p / "video_analysis.json"
    elif p.is_file() and p.suffix.lower() in {".mp4", ".mkv", ".mov", ".avi", ".webm"}:
        cand = p.parent / f"{p.stem}_analysis" / "video_analysis.json"
        if cand.exists():
            p = cand
    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail=f"Saved analysis not found: {p}")

    d = json.loads(p.read_text(encoding="utf-8"))
    cpm = d.get("cuts_per_min", [])
    avg = float(d.get("avg_shot_sec", 5.0) or 5.0)
    counts = {"FIGHT": 0, "NORMAL": 0, "CALM": 0}
    for sc in d.get("scenes", []):
        mi = min(len(cpm) - 1, max(0, int(float(sc.get("start", 0)) // 60))) if cpm else 0
        local_cpm = cpm[mi] if cpm else 0
        pacing = _classify_pacing(
            float(sc.get("duration", 0)),
            avg,
            local_cpm=local_cpm,
            transcript=sc.get("transcript", ""),
        )
        sc["pacing"] = pacing
        counts[pacing] += 1

    d["fight_scenes"] = counts["FIGHT"]
    d["normal_scenes"] = counts["NORMAL"]
    d["calm_scenes"] = counts["CALM"]
    p.write_text(json.dumps(d, indent=2), encoding="utf-8")
    return d


@app.get("/api/analyze/profiles")
def api_analyze_profiles() -> dict[str, Any]:
    """Discover all saved *_analysis/video_analysis.json profiles under workspace."""
    profiles: list[dict[str, Any]] = []
    roots = [DEFAULT_BROWSE_ROOT, APP_DIR]
    seen: set[str] = set()
    for root in roots:
        if not root.exists():
            continue
        for cand in root.glob("*_analysis/video_analysis.json"):
            key = str(cand.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                d = json.loads(cand.read_text(encoding="utf-8"))
                first_thumb = ""
                if d.get("scenes"):
                    first_thumb = d["scenes"][0].get("thumb_path", "")
                profiles.append({
                    "video_name": d.get("video_name") or cand.parent.name,
                    "json_path": str(cand.resolve()),
                    "output_dir": d.get("output_dir") or str(cand.parent.resolve()),
                    "duration": d.get("duration", 0.0),
                    "total_scenes": d.get("total_scenes", 0),
                    "avg_shot_sec": d.get("avg_shot_sec", 0.0),
                    "fight_scenes": d.get("fight_scenes", 0),
                    "calm_scenes": d.get("calm_scenes", 0),
                    "thumb_path": first_thumb,
                    "modified_at": cand.stat().st_mtime,
                })
            except Exception:
                continue
    profiles.sort(key=lambda x: x.get("modified_at", 0.0), reverse=True)
    return {"ok": True, "profiles": profiles}


# ---------------- Page 7: Image Arranger Endpoint ----------------
@app.post("/api/arrange/run")
async def api_arrange_run(req: ImageArrangeReq) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            run_image_arrange,
            prompts_paths=req.prompts_paths,
            prompts_path=req.prompts_path,
            images_dirs=req.images_dirs,
            images_dir=req.images_dir,
            output_dir=req.output_dir,
            sort_mode=req.sort_mode,
            copy_mode=req.copy_mode,
            add_prefix=req.add_prefix,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404 if isinstance(exc, FileNotFoundError) else 400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------- Page 8: Instagram Video Parts ----------------
_parts_lock = threading.Lock()
_parts_stop_event = threading.Event()
_parts_state: dict[str, Any] = {
    "status": "IDLE",
    "stage": "Ready",
    "progress": 0.0,
    "error": None,
    "result": None,
}


def _run_instagram_parts_bg(req: InstagramPartsReq) -> None:
    def on_progress(stage: str, progress: float) -> None:
        with _parts_lock:
            _parts_state["stage"] = stage
            _parts_state["progress"] = round(max(0.0, min(100.0, progress)), 1)

    try:
        result = split_video_into_parts(
            video_path=req.video_path,
            output_dir=req.output_dir or None,
            part_duration_sec=req.part_duration_sec,
            start_sec=req.start_sec,
            end_sec=req.end_sec,
            progress_cb=on_progress,
            stop_event=_parts_stop_event,
        )
        with _parts_lock:
            _parts_state.update({
                "status": "COMPLETED",
                "stage": f"Created {result['part_count']} parts",
                "progress": 100.0,
                "error": None,
                "result": result,
            })
    except VideoSplitStopped as exc:
        with _parts_lock:
            _parts_state.update({
                "status": "STOPPED",
                "stage": "Stopped by user",
                "error": None,
                "result": exc.result,
            })
    except Exception as exc:
        with _parts_lock:
            _parts_state.update({
                "status": "ERROR",
                "stage": "Splitting failed",
                "error": str(exc),
            })


@app.post("/api/instagram-parts/run")
def api_instagram_parts_run(req: InstagramPartsReq) -> dict[str, Any]:
    video_path = Path(req.video_path.strip().strip('"')).expanduser().resolve()
    if not video_path.exists() or not video_path.is_file():
        raise HTTPException(status_code=404, detail=f"Video file not found: {video_path}")
    if video_path.suffix.lower() not in VIDEO_EXTS:
        raise HTTPException(status_code=400, detail=f"Unsupported video format: {video_path.suffix or '(no extension)'}")
    if not 5 <= req.part_duration_sec <= 3600:
        raise HTTPException(status_code=400, detail="Part duration must be between 5 and 3600 seconds.")
    if req.start_sec < 0 or (req.end_sec is not None and req.end_sec <= req.start_sec):
        raise HTTPException(status_code=400, detail="End time must be after a non-negative start time.")

    with _parts_lock:
        if _parts_state["status"] == "RUNNING":
            raise HTTPException(status_code=409, detail="An Instagram parts job is already running.")
        _parts_state.update({
            "status": "RUNNING",
            "stage": "Starting FFmpeg…",
            "progress": 0.0,
            "error": None,
            "result": None,
        })
        _parts_stop_event.clear()

    worker = threading.Thread(target=_run_instagram_parts_bg, args=(req,), daemon=True)
    worker.start()
    return {"ok": True, "status": "RUNNING"}


@app.post("/api/instagram-parts/stop")
def api_instagram_parts_stop() -> dict[str, Any]:
    with _parts_lock:
        if _parts_state["status"] not in ("RUNNING", "STOPPING"):
            return {"ok": True, "status": _parts_state["status"]}
        _parts_state["status"] = "STOPPING"
        _parts_state["stage"] = "Stopping FFmpeg…"
        _parts_stop_event.set()
    return {"ok": True, "status": "STOPPING"}


@app.get("/api/instagram-parts/status")
def api_instagram_parts_status() -> dict[str, Any]:
    with _parts_lock:
        return dict(_parts_state)


# ---------------- Page 9: Audio Stitcher ----------------
@app.post("/api/audio-stitch/upload")
def api_audio_stitch_upload(files: list[UploadFile] = File(...)) -> dict[str, Any]:
    uploaded: list[dict[str, Any]] = []
    for file in files:
        safe_name = Path(file.filename or "audio.bin").name
        if Path(safe_name).suffix.lower() not in AUDIO_EXTS:
            raise HTTPException(status_code=400, detail=f"Unsupported audio format: {safe_name}")
    for file in files:
        safe_name = Path(file.filename or "audio.mp3").name
        unique_name = f"{Path(safe_name).stem}_{uuid.uuid4().hex[:8]}{Path(safe_name).suffix.lower()}"
        destination = UPLOAD_DIR / unique_name
        with destination.open("wb") as output_file:
            shutil.copyfileobj(file.file, output_file)
        uploaded.append({"path": str(destination.resolve()), "filename": safe_name})
    return {"ok": True, "files": uploaded}


@app.post("/api/audio-stitch/run")
async def api_audio_stitch_run(req: AudioStitchReq) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            stitch_audio_files,
            audio_paths=req.audio_paths,
            output_dir=req.output_dir,
            output_name=req.output_name,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------- Utility Endpoints ----------------
@app.post("/api/open-folder")
def api_open_folder(req: OpenFolderReq) -> dict[str, Any]:
    try:
        opened = open_folder_in_explorer(req.path)
        return {"ok": True, "path": opened}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/browse")
def api_browse(
    path: str | None = Query(None),
    kind: str = Query("all"),
    thumbnail: int = Query(0),
):
    target = Path(path).resolve() if path and path.strip() else DEFAULT_BROWSE_ROOT
    if not target.exists():
        target = DEFAULT_BROWSE_ROOT if DEFAULT_BROWSE_ROOT.exists() else APP_DIR

    if thumbnail == 1:
        if not target.is_file() or target.suffix.lower() not in IMAGE_EXTS:
            raise HTTPException(status_code=404, detail="Image not found")
        return FileResponse(target)

    if target.is_file():
        target = target.parent

    allowed_exts: set[str] | None = None
    if kind == "images":
        allowed_exts = IMAGE_EXTS
    elif kind == "audio":
        allowed_exts = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
    elif kind == "txt":
        allowed_exts = {".txt", ".md", ".srt"}
    elif kind == "video":
        allowed_exts = {".mp4", ".mkv", ".mov", ".avi", ".webm"}

    entries: list[dict[str, Any]] = []
    image_count = 0
    try:
        for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            is_dir = entry.is_dir()
            if not is_dir and entry.suffix.lower() in IMAGE_EXTS:
                image_count += 1
            if not is_dir and allowed_exts is not None and entry.suffix.lower() not in allowed_exts:
                continue
            entries.append({
                "name": entry.name,
                "path": str(entry.resolve()),
                "is_dir": is_dir,
                "size": 0 if is_dir else entry.stat().st_size,
            })
    except PermissionError:
        pass

    parent = str(target.parent) if target.parent != target else str(target)
    return JSONResponse({
        "ok": True,
        "path": str(target),
        "parent": parent,
        "entries": entries,
        "image_count": image_count,
    })


# ---------------- WebSocket Telemetry ----------------
@app.websocket("/ws/telemetry")
async def ws_telemetry(ws: WebSocket) -> None:
    await ws.accept()
    try:
        while True:
            payload = await asyncio.to_thread(engine.get_status)
            await ws.send_json(payload)
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="info")
