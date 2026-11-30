"""NVENC Multi-Core Render Engine for Ember Studio WebUI V2.

Preserves the Story 3 V5 16:9 1080p Ken Burns AFFINE pan/zoom, blurred
background, 0.30s (9-frame) smoothright xfade batch stitching, and AAC audio
muxing, while upgrading concurrency to max_workers=5 (1-6), live nvidia-smi +
psutil telemetry, per-worker progress tracking, Auto-Heal retry, and GTX 1660 Ti
Max-Q NVENC concurrent-session auto-fallback (5 -> 4).
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import math
from pathlib import Path
import subprocess
import threading
import time
from typing import Any
from urllib.parse import quote

import numpy as np
from PIL import Image, ImageEnhance, ImageFilter
import psutil

FPS = 30
W, H = 1920, 1080
VP_W, VP_H = 640, 1080
X0 = (W - VP_W) // 2
TD_FRAMES = 9               # Exact 9 frames @ 30fps = 0.3000s (zero drift)
TD = TD_FRAMES / FPS
BATCH_SIZE = 25

SHAKE_MAX_PX = 6.0
SHAKE_DURATION_SEC = 0.22

NVENC_ERROR_TOKENS = (
    "openencodesessionex failed",
    "incompatible client key",
    "out of memory",
    "cannot init cuda",
    "no nvenc capable devices",
)


def probe_duration(path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1",
            str(path),
        ],
        text=True,
    ).strip()
    return float(out)


def check_nvenc_available() -> bool:
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return "h264_nvenc" in res.stdout
    except Exception:
        return False


def query_system_metrics() -> dict[str, Any]:
    """Read live GPU utilization/VRAM via nvidia-smi and RAM via psutil."""
    vm = psutil.virtual_memory()
    ram_used_gb = round((vm.total - vm.available) / (1024 ** 3), 2)
    ram_total_gb = round(vm.total / (1024 ** 3), 1)

    gpu_util = 0
    gpu_vram_used_mb = 0
    gpu_vram_total_mb = 6144
    try:
        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            line = res.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                gpu_util = int(float(parts[0]))
                gpu_vram_used_mb = int(float(parts[1]))
                gpu_vram_total_mb = int(float(parts[2]))
    except Exception:
        pass

    return {
        "gpu_util": gpu_util,
        "gpu_vram_used_mb": gpu_vram_used_mb,
        "gpu_vram_total_mb": gpu_vram_total_mb,
        "ram_used_gb": ram_used_gb,
        "ram_total_gb": ram_total_gb,
    }


def _is_nvenc_session_error(stderr_text: str) -> bool:
    low = (stderr_text or "").lower()
    return any(tok in low for tok in NVENC_ERROR_TOKENS)


class RenderEngine:
    """Thread-safe NVENC multi-core render engine with live telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._active_procs: set[subprocess.Popen] = set()
        self._thread: threading.Thread | None = None

        self.max_workers: int = 5
        self.auto_heal: bool = True
        self.auto_fallback: bool = True
        self.fallback_triggered: bool = False

        self.status: str = "IDLE"  # IDLE, WHISPER, RENDERING, STITCHING, COMPLETED, ERROR, STOPPED
        self.job_id: str | None = None
        self.project_name: str = ""
        self.completed_segments: int = 0
        self.total_segments: int = 0
        self.completed_batches: int = 0
        self.total_batches: int = 0
        self.output_file: str = ""
        self.error: str | None = None

        self._seg_done_times: deque[float] = deque(maxlen=400)
        self._speed_history: deque[float] = deque(maxlen=60)
        self._last_speed_sample: float = 0.0
        self._start_time: float = 0.0

        self._sys_cache: dict[str, Any] = {
            "ts": 0.0,
            "data": query_system_metrics(),
        }
        self._workers: dict[int, dict[str, Any]] = {}
        self._reset_workers(self.max_workers)

    def _reset_workers(self, count: int) -> None:
        self._workers = {
            wid: {
                "id": wid,
                "label": f"Worker {wid:02d}",
                "state": "IDLE",
                "scene_index": 0,
                "scene_name": "",
                "thumbnail_url": "",
                "progress": 0.0,
            }
            for wid in range(1, count + 1)
        }

    def set_config(
        self,
        max_workers: int | None = None,
        auto_heal: bool | None = None,
        auto_fallback: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if max_workers is not None:
                self.max_workers = max(1, min(6, int(max_workers)))
                for wid in range(1, self.max_workers + 1):
                    if wid not in self._workers:
                        self._workers[wid] = {
                            "id": wid,
                            "label": f"Worker {wid:02d}",
                            "state": "IDLE",
                            "scene_index": 0,
                            "scene_name": "",
                            "thumbnail_url": "",
                            "progress": 0.0,
                        }
            if auto_heal is not None:
                self.auto_heal = bool(auto_heal)
            if auto_fallback is not None:
                self.auto_fallback = bool(auto_fallback)
            return {
                "max_workers": self.max_workers,
                "auto_heal": self.auto_heal,
                "auto_fallback": self.auto_fallback,
            }

    def set_stage(self, status: str, project_name: str = "", job_id: str | None = None) -> None:
        with self._lock:
            self.status = status
            if project_name:
                self.project_name = project_name
            if job_id is not None:
                self.job_id = job_id

    def is_running(self) -> bool:
        with self._lock:
            return self.status in ("WHISPER", "RENDERING", "STITCHING")

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            if self.status in ("RENDERING", "STITCHING"):
                self.status = "STOPPED"
            procs = list(self._active_procs)
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass

    def _compute_speed_and_eta(self) -> tuple[float, float]:
        now = time.time()
        recent = [t for t in self._seg_done_times if now - t <= 600.0]
        seg_per_min = 0.0
        if len(recent) >= 2:
            span = max(5.0, recent[-1] - recent[0])
            seg_per_min = (len(recent) - 1) / (span / 60.0)
        elif len(recent) == 1 and self._start_time > 0:
            span = max(5.0, now - self._start_time)
            seg_per_min = 1.0 / (span / 60.0)

        rem_segs = max(0, self.total_segments - self.completed_segments)
        rem_batches = max(0, self.total_batches - self.completed_batches)
        eta_sec = 0.0
        if self.status in ("RENDERING", "STITCHING"):
            if rem_segs > 0 and seg_per_min > 0:
                eta_sec = (rem_segs / seg_per_min) * 60.0 + rem_batches * 12.0
            elif rem_segs == 0 and rem_batches > 0:
                eta_sec = rem_batches * 12.0

        if self.status in ("RENDERING", "STITCHING") and now - self._last_speed_sample >= 1.8:
            self._speed_history.append(round(seg_per_min, 2))
            self._last_speed_sample = now

        return round(seg_per_min, 1), round(eta_sec, 1)

    def get_status(self) -> dict[str, Any]:
        now = time.time()
        if now - self._sys_cache["ts"] >= 0.85:
            self._sys_cache = {"ts": now, "data": query_system_metrics()}
        sys_m = self._sys_cache["data"]

        with self._lock:
            seg_per_min, eta_sec = self._compute_speed_and_eta()
            workers_list = [
                dict(self._workers[wid])
                for wid in sorted(self._workers.keys())
                if wid <= self.max_workers or self._workers[wid]["state"] == "RENDERING"
            ]
            active_workers = sum(1 for w in workers_list if w["state"] == "RENDERING")
            return {
                "status": self.status,
                "job_id": self.job_id,
                "project_name": self.project_name,
                "seg_per_min": seg_per_min,
                "speed_history": list(self._speed_history),
                "active_workers": active_workers,
                "max_workers": self.max_workers,
                "auto_heal": self.auto_heal,
                "auto_fallback": self.auto_fallback,
                "fallback_triggered": self.fallback_triggered,
                "completed_segments": self.completed_segments,
                "total_segments": self.total_segments,
                "completed_batches": self.completed_batches,
                "total_batches": self.total_batches,
                "eta_sec": eta_sec,
                "gpu_util": sys_m["gpu_util"],
                "gpu_vram_used_mb": sys_m["gpu_vram_used_mb"],
                "gpu_vram_total_mb": sys_m["gpu_vram_total_mb"],
                "ram_used_gb": sys_m["ram_used_gb"],
                "ram_total_gb": sys_m["ram_total_gb"],
                "workers": workers_list,
                "output_file": self.output_file,
                "error": self.error,
            }

    @staticmethod
    def prepare_frames(timeline: list[dict[str, Any]], audio_dur: float, no_shake: bool = False) -> list[dict[str, Any]]:
        """Assign exact integer frame boundaries (0.00s cumulative drift)."""
        total_frames = max(FPS * 2, int(round(audio_dur * FPS)))
        prepared: list[dict[str, Any]] = []
        n = len(timeline)
        for i, item in enumerate(timeline):
            img_path = item.get("image_path") or item.get("file") or item.get("image")
            start_sec = float(item.get("start", item.get("sec", 0.0)))
            prepared.append({
                "index": int(item.get("index", i + 1)),
                "image": Path(str(img_path)).name,
                "image_path": str(Path(str(img_path)).resolve()),
                "start": start_sec,
                "has_shake": False if no_shake else bool(item.get("has_shake", False)),
                "start_frame": 0 if i == 0 else int(round(start_sec * FPS)),
            })

        for i in range(n):
            if i < n - 1:
                end_f = max(prepared[i]["start_frame"] + FPS, prepared[i + 1]["start_frame"])
                prepared[i + 1]["start_frame"] = end_f
                base_frames = end_f - prepared[i]["start_frame"]
                in_same_batch = ((i + 1) % BATCH_SIZE != 0)
                s_frames = base_frames + (TD_FRAMES if in_same_batch else 0)
            else:
                base_frames = max(FPS * 2, total_frames - prepared[i]["start_frame"])
                s_frames = base_frames
            prepared[i]["base_frames"] = base_frames
            prepared[i]["render_frames"] = s_frames
            prepared[i]["dur"] = s_frames / FPS
        return prepared

    def _render_one_segment(
        self,
        worker_id: int,
        idx: int,
        scene: dict[str, Any],
        seg_mp4: Path,
        v_codec: list[str],
    ) -> tuple[bool, str]:
        """Render one 16:9 1080p Ken Burns segment. Returns (ok, stderr_text)."""
        if self._stop_event.is_set():
            return False, "stopped"

        img_path = Path(scene["image_path"])
        thumb_url = f"/api/browse?thumbnail=1&path={quote(str(img_path))}"
        with self._lock:
            self._workers[worker_id] = {
                "id": worker_id,
                "label": f"Worker {worker_id:02d}",
                "state": "RENDERING",
                "scene_index": scene["index"],
                "scene_name": scene["image"],
                "thumbnail_url": thumb_url,
                "progress": 0.0,
            }

        if seg_mp4.exists() and seg_mp4.stat().st_size > 10_000:
            with self._lock:
                self._workers[worker_id]["progress"] = 100.0
                self._workers[worker_id]["state"] = "IDLE"
            return True, ""

        im = Image.open(img_path).convert("RGB")
        iw, ih = im.size
        bg_h = max(H, int(round(ih * (W / iw))))
        bg = im.resize((W, bg_h), Image.Resampling.BILINEAR)
        top_bg = max(0, (bg_h - H) // 2)
        bg = bg.crop((0, top_bg, W, top_bg + H))
        bg = bg.filter(ImageFilter.GaussianBlur(radius=32))
        bg = ImageEnhance.Brightness(bg).enhance(0.35)
        bg_arr = np.array(bg)

        n_frames = max(2, int(scene["render_frames"]))
        cmd = [
            "ffmpeg", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
            *v_codec, "-pix_fmt", "yuv420p", str(seg_mp4),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        with self._lock:
            self._active_procs.add(proc)

        has_shake = scene["has_shake"]
        try:
            for f in range(n_frames):
                if self._stop_event.is_set():
                    break
                t = f / max(1, n_frames - 1)
                ease = 0.5 - 0.5 * math.cos(math.pi * t)
                zoom = 1.10 + 0.05 * ease
                inv_scale = iw / (VP_W * zoom)
                visible_src_w = VP_W * inv_scale
                visible_src_h = VP_H * inv_scale

                max_src_y = max(0.0, ih - visible_src_h)
                src_x0 = (iw - visible_src_w) * 0.5
                src_y0 = max_src_y * ease

                dx_src = dy_src = 0.0
                t_sec = f / FPS
                if has_shake and 0.35 <= t_sec <= (0.35 + SHAKE_DURATION_SEC):
                    prog = (t_sec - 0.35) / SHAKE_DURATION_SEC
                    amp_px = (1.0 - prog) * SHAKE_MAX_PX
                    dx_src = math.sin(prog * math.pi * 4.0) * amp_px * inv_scale
                    dy_src = math.cos(prog * math.pi * 3.0) * amp_px * 0.5 * inv_scale

                x_off = max(0.0, min(max(0.0, iw - visible_src_w), src_x0 + dx_src))
                y_off = max(0.0, min(max(0.0, ih - visible_src_h), src_y0 + dy_src))

                fg_crop_im = im.transform(
                    (VP_W, VP_H),
                    Image.Transform.AFFINE,
                    (inv_scale, 0.0, x_off, 0.0, inv_scale, y_off),
                    resample=Image.Resampling.BICUBIC,
                )

                frame = bg_arr.copy()
                frame[:, X0 - 6 : X0 + VP_W + 6] = (12, 12, 16)
                frame[:, X0 : X0 + VP_W] = np.array(fg_crop_im)
                if proc.stdin:
                    proc.stdin.write(frame.tobytes())

                if f % 5 == 0 or f == n_frames - 1:
                    with self._lock:
                        self._workers[worker_id]["progress"] = round(((f + 1) / n_frames) * 100.0, 1)

            if proc.stdin:
                proc.stdin.close()
            stderr_bytes = proc.stderr.read() if proc.stderr else b""
            proc.wait()
            stderr_text = stderr_bytes.decode("utf-8", errors="ignore")
        finally:
            with self._lock:
                self._active_procs.discard(proc)

        if self._stop_event.is_set():
            return False, "stopped"
        if proc.returncode != 0 or not seg_mp4.exists() or seg_mp4.stat().st_size < 1000:
            if seg_mp4.exists():
                try:
                    seg_mp4.unlink()
                except OSError:
                    pass
            return False, stderr_text

        with self._lock:
            self._workers[worker_id]["progress"] = 100.0
            self._workers[worker_id]["state"] = "IDLE"
        return True, ""

    def run_sync(
        self,
        timeline_path: str | Path,
        audio_path: str | Path,
        output_dir: str | Path,
        output_name: str | None = None,
        project_name: str = "Ember Project",
        job_id: str | None = None,
        max_workers: int | None = None,
        auto_heal: bool | None = None,
        auto_fallback: bool | None = None,
        no_shake: bool = False,
    ) -> str:
        """Execute full render pipeline synchronously. Returns final MP4 path."""
        self._stop_event.clear()
        self.set_config(max_workers=max_workers, auto_heal=auto_heal, auto_fallback=auto_fallback)

        tl_path = Path(timeline_path).resolve()
        aud_path = Path(audio_path).resolve()
        out_dir = Path(output_dir).resolve()
        work_dir = out_dir / "_render_work"
        seg_dir = work_dir / "segs"
        batch_dir = work_dir / "batches"
        for d in (out_dir, work_dir, seg_dir, batch_dir):
            d.mkdir(parents=True, exist_ok=True)

        raw_tl = json.loads(tl_path.read_text(encoding="utf-8"))
        if not raw_tl:
            raise ValueError("Empty timeline manifest")

        audio_dur = probe_duration(aud_path)
        scenes = self.prepare_frames(raw_tl, audio_dur, no_shake=no_shake)
        total_batches = (len(scenes) + BATCH_SIZE - 1) // BATCH_SIZE

        safe_name = output_name.strip() if output_name and output_name.strip() else f"{Path(project_name).stem}_16x9.mp4"
        if not safe_name.lower().endswith(".mp4"):
            safe_name += ".mp4"
        out_mp4 = out_dir / safe_name

        with self._lock:
            self.status = "RENDERING"
            self.job_id = job_id
            self.project_name = project_name
            self.completed_segments = 0
            self.total_segments = len(scenes)
            self.completed_batches = 0
            self.total_batches = total_batches
            self.output_file = str(out_mp4)
            self.error = None
            self.fallback_triggered = False
            self._seg_done_times.clear()
            self._speed_history.clear()
            self._start_time = time.time()
            self._last_speed_sample = 0.0
            self._reset_workers(self.max_workers)

        use_nvenc = check_nvenc_available()
        v_codec = (
            ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "19"]
            if use_nvenc
            else ["-c:v", "libx264", "-preset", "fast", "-crf", "19"]
        )
        cpu_codec = ["-c:v", "libx264", "-preset", "fast", "-crf", "19"]

        # 1. Parallel segment rendering with dynamic concurrency & NVENC fallback
        pending: deque[tuple[int, dict[str, Any], int]] = deque(
            (idx, sc, 0) for idx, sc in enumerate(scenes)
        )
        in_flight: dict[Any, tuple[int, int, dict[str, Any], int]] = {}
        free_workers = list(range(1, 7))

        with ThreadPoolExecutor(max_workers=6) as pool:
            while (pending or in_flight) and not self._stop_event.is_set():
                with self._lock:
                    limit = self.max_workers
                while pending and len(in_flight) < limit and free_workers:
                    wid = free_workers.pop(0)
                    idx, sc, attempt = pending.popleft()
                    seg_mp4 = seg_dir / f"seg_{idx:04d}.mp4"
                    codec = v_codec if attempt < 2 else cpu_codec
                    fut = pool.submit(self._render_one_segment, wid, idx, sc, seg_mp4, codec)
                    in_flight[fut] = (wid, idx, sc, attempt)

                if not in_flight:
                    break

                done, _ = wait(in_flight.keys(), timeout=0.25, return_when=FIRST_COMPLETED)
                for fut in done:
                    wid, idx, sc, attempt = in_flight.pop(fut)
                    free_workers.append(wid)
                    free_workers.sort()
                    ok, err_txt = fut.result()
                    if ok:
                        with self._lock:
                            self.completed_segments += 1
                            self._seg_done_times.append(time.time())
                    elif self._stop_event.is_set():
                        break
                    else:
                        nvenc_err = _is_nvenc_session_error(err_txt)
                        with self._lock:
                            can_fallback = self.auto_fallback and nvenc_err and self.max_workers > 1
                            can_heal = self.auto_heal and attempt < 2
                            if can_fallback:
                                new_lim = max(1, self.max_workers - 1)
                                self.max_workers = new_lim
                                self.fallback_triggered = True
                        if can_fallback or can_heal:
                            pending.appendleft((idx, sc, attempt + 1))
                        else:
                            with self._lock:
                                self._workers[wid]["state"] = "ERROR"
                                self.status = "ERROR"
                                self.error = f"Segment {idx + 1} failed: {err_txt[-240:]}"
                            raise RuntimeError(self.error)

        if self._stop_event.is_set():
            with self._lock:
                self.status = "STOPPED"
            raise RuntimeError("Render stopped by user")

        # 2. Stitch 25-scene batches with 0.30s smoothright xfade
        with self._lock:
            self.status = "STITCHING"

        batch_files: list[Path] = []
        for bi in range(0, len(scenes), BATCH_SIZE):
            if self._stop_event.is_set():
                raise RuntimeError("Render stopped by user")
            chunk = scenes[bi : bi + BATCH_SIZE]
            b_mp4 = batch_dir / f"batch_{bi // BATCH_SIZE:03d}.mp4"
            batch_files.append(b_mp4)
            if not (b_mp4.exists() and b_mp4.stat().st_size > 20_000):
                seg_list = [seg_dir / f"seg_{bi + k:04d}.mp4" for k in range(len(chunk))]
                if len(seg_list) == 1:
                    subprocess.run(
                        ["ffmpeg", "-y", "-i", str(seg_list[0]), "-c", "copy", str(b_mp4)],
                        check=True,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    inputs: list[str] = []
                    for sp in seg_list:
                        inputs += ["-i", str(sp)]
                    parts: list[str] = []
                    cur = "[0:v]"
                    offset_frames = chunk[0]["base_frames"]
                    for k in range(1, len(seg_list)):
                        nxt = f"[{k}:v]"
                        out_lbl = f"[v{k}]" if k < len(seg_list) - 1 else "[vout]"
                        parts.append(
                            f"{cur}{nxt}xfade=transition=smoothright:duration={TD:.6f}:offset={offset_frames / FPS:.6f}{out_lbl}"
                        )
                        cur = out_lbl
                        if k < len(seg_list) - 1:
                            offset_frames += chunk[k]["base_frames"]
                    subprocess.run(
                        [
                            "ffmpeg", "-y", *inputs,
                            "-filter_complex", ";".join(parts),
                            "-map", "[vout]", *v_codec, "-pix_fmt", "yuv420p", str(b_mp4),
                        ],
                        check=True,
                        stderr=subprocess.DEVNULL,
                    )
            with self._lock:
                self.completed_batches += 1

        # 3. Lossless concat + mux master audio
        concat_list = work_dir / "concat.txt"
        concat_list.write_text(
            "\n".join(f"file '{bf.resolve().as_posix()}'" for bf in batch_files) + "\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-i", str(aud_path),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest",
                str(out_mp4),
            ],
            check=True,
            stderr=subprocess.DEVNULL,
        )

        # 4. Zero-error decode verification
        chk = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(out_mp4), "-f", "null", "-"],
            capture_output=True,
            text=True,
        )
        if chk.returncode != 0 or chk.stderr.strip():
            raise RuntimeError(f"FFmpeg decode errors: {chk.stderr[:300]}")

        with self._lock:
            self.status = "COMPLETED"
            for wid in self._workers:
                self._workers[wid]["state"] = "DONE"
        return str(out_mp4)

    def start_async(self, **kwargs: Any) -> str:
        """Launch run_sync in a background thread."""
        if self.is_running():
            raise RuntimeError("A render job is already running")
        job_id = kwargs.get("job_id") or f"render_{int(time.time())}"
        kwargs["job_id"] = job_id

        def _worker() -> None:
            try:
                self.run_sync(**kwargs)
            except Exception as exc:
                with self._lock:
                    if self.status != "STOPPED":
                        self.status = "ERROR"
                        self.error = str(exc)

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()
        return job_id
