import os
import re
import json
import time
import uuid
import signal
import subprocess
import fcntl
from pathlib import Path
from datetime import datetime

from scene_engine import build_scene_plan
from visual_engine import build_visual_manifest
from renderer import render
from audio_engine import generate as generate_audio

ROOT = Path.home() / "muse-worker"
INBOX = ROOT / "inbox"
PROCESSING = ROOT / "processing"
FAILED = ROOT / "failed"
COMPLETED = ROOT / "completed"
STATE = ROOT / "state"
JOBS = STATE / "jobs"
ACCEPTED = STATE / "accepted"
LOGS = ROOT / "logs"

for folder in [INBOX, PROCESSING, FAILED, COMPLETED,
               STATE, JOBS, ACCEPTED, LOGS]:
    folder.mkdir(parents=True, exist_ok=True)

RUNNING = True
ACTIVE_JOB = None
RETRY_DELAY = 30
MAX_ATTEMPTS = 3


def now():
    return datetime.now().astimezone().isoformat()


def log(message):
    line = f"[{now()}] {message}"
    print(line, flush=True)
    with open(LOGS / "worker.log", "a") as f:
        f.write(line + "\n")


def save_json(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(temp, path)



def inspect_existing_video(output, job):
    """Return verified video metadata, or None if output is unsuitable."""
    output = Path(output)
    if not output.exists() or output.stat().st_size <= 0:
        return None

    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries",
                "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate",
                "-of", "json", str(output)
            ],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            return None

        data = json.loads(result.stdout)
        video = next(
            s for s in data.get("streams", [])
            if s.get("codec_type") == "video"
        )

        expected_duration = float(job.get("duration_seconds") or job.get("request", {}).get("duration_seconds") or 0)
        actual_duration = float(data["format"]["duration"])

        resolution = str(job.get("resolution", "source"))
        match = re.fullmatch(r"(\d+)x(\d+)", resolution)

        if match:
            expected_width, expected_height = map(int, match.groups())
        else:
            aspect = str(job.get("aspect_ratio", "16:9"))
            try:
                a, b = map(float, aspect.split(":"))
            except Exception:
                a, b = 16, 9

            if a > b:
                expected_width, expected_height = 1920, 1080
            elif a < b:
                expected_width, expected_height = 1080, 1920
            else:
                expected_width, expected_height = 1280, 720

        fps_text = video.get("r_frame_rate", "0/1")
        numerator, denominator = map(float, fps_text.split("/"))
        actual_fps = numerator / denominator if denominator else 0

        expected_fps = float(job.get("fps", 30))

        if video.get("codec_name") != "h264":
            return None
        if video.get("width") != expected_width:
            return None
        if video.get("height") != expected_height:
            return None
        if abs(actual_duration - expected_duration) > 1.0:
            return None
        if abs(actual_fps - expected_fps) > 0.1:
            return None

        return {
            "status": "rendered",
            "output": str(output),
            "duration": actual_duration,
            "resolution": f"{expected_width}x{expected_height}",
            "fps": actual_fps,
            "file_size": output.stat().st_size,
            "recovered_existing_output": True
        }

    except Exception:
        return None



def mux_audio_video(video_path, audio_path, output_path, expected_duration):
    """Publish a final H.264/AAC MP4 only after full verification."""
    video_path = Path(video_path)
    audio_path = Path(audio_path)
    output_path = Path(output_path)
    temp_path = output_path.with_name(output_path.stem + ".audio.partial.mp4")

    if not video_path.exists() or video_path.stat().st_size == 0:
        raise RuntimeError("Silent video source is missing or empty")
    if not audio_path.exists() or audio_path.stat().st_size == 0:
        raise RuntimeError("Narration WAV is missing or empty")

    if temp_path.exists():
        temp_path.unlink()

    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-i", str(audio_path),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k",
        "-t", str(float(expected_duration)),
        "-movflags", "+faststart",
        str(temp_path)
    ]

    result = subprocess.run(
        command, capture_output=True, text=True, timeout=1800
    )
    if result.returncode != 0:
        raise RuntimeError("Audio mux failed: " + result.stderr[-2000:])

    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height",
            "-of", "json", str(temp_path)
        ],
        capture_output=True, text=True, timeout=60
    )
    if probe.returncode != 0:
        raise RuntimeError("Final MP4 ffprobe verification failed")

    import json
    data = json.loads(probe.stdout)
    streams = data.get("streams", [])
    video = next(
        (s for s in streams if s.get("codec_type") == "video"), None
    )
    audio = next(
        (s for s in streams if s.get("codec_type") == "audio"), None
    )
    actual = float(data.get("format", {}).get("duration", 0))

    if not video or video.get("codec_name") != "h264":
        raise RuntimeError("Final MP4 has no verified H.264 video")
    if not audio or audio.get("codec_name") != "aac":
        raise RuntimeError("Final MP4 has no verified AAC audio")
    if abs(actual - float(expected_duration)) > 1.0:
        raise RuntimeError(
            f"Final duration mismatch: {actual:.3f}s vs "
            f"{float(expected_duration):.3f}s"
        )

    # Atomic publish: the existing silent source remains untouched
    # until the new audio-video file has passed verification.
    os.replace(temp_path, output_path)

    return {
        "status": "completed",
        "output": str(output_path),
        "duration": actual,
        "video_codec": "h264",
        "audio_codec": "aac",
        "file_size": output_path.stat().st_size
    }


def inspect_completed_output(output, job):
    """Only accept a verified video that also contains AAC audio."""
    video_result = inspect_existing_video(output, job)
    if video_result is None:
        return None

    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name",
                "-of", "json", str(output)
            ],
            capture_output=True, text=True, timeout=30
        )
        if probe.returncode != 0:
            return None

        data = json.loads(probe.stdout)
        streams = data.get("streams", [])
        has_aac = any(
            s.get("codec_type") == "audio"
            and s.get("codec_name") == "aac"
            for s in streams
        )
        if not has_aac:
            return None

        video_result["status"] = "completed"
        video_result["audio_codec"] = "aac"
        return video_result
    except Exception:
        return None


def reconcile_existing_output(job_id, job, plan, manifest, manifest_path):
    """Reconcile only a fully verified audio-video final output."""
    output = COMPLETED / f"{job_id}.mp4"
    result = inspect_completed_output(output, job)

    if result is None:
        return False

    audio_manifest_path = (
        ROOT / "assets" / "audio" / job_id / "audio_manifest.json"
    )
    if not audio_manifest_path.exists():
        log(f"RECOVERY: Final MP4 has audio but audio manifest is missing: {job_id}")
        return False

    for scene in manifest.get("scenes", []):
        visual = scene.get("visual", {})
        scene["render_status"] = "passed"
        scene["audio_status"] = "generated"
        scene["visual_status"] = (
            "asset_used" if visual.get("selected_asset")
            else "procedural_fallback"
        )

    manifest["renderer_status"] = "passed"
    manifest["audio_status"] = "generated"
    manifest["audio_manifest"] = str(audio_manifest_path)
    manifest["audio_file"] = str(
        ROOT / "assets" / "audio" / job_id / "narration.wav"
    )
    save_json(manifest_path, manifest)

    plan["status"] = "completed"
    plan["video_status"] = "rendered"
    plan["audio_status"] = "generated"
    plan["video_qc"] = "passed"
    plan["audio_qc"] = "passed"
    plan["render_result"] = result
    plan["rendered_at"] = plan.get("rendered_at") or now()
    plan["completed_at"] = plan.get("completed_at") or now()
    plan["last_error"] = None
    plan["retry_after"] = None
    save_json(JOBS / f"{job_id}.json", plan)

    log(f"RECOVERY: Existing audio-video output verified: {job_id}")
    return True


def stop(signum, frame):
    global RUNNING
    RUNNING = False
    log("Shutdown requested")


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)


def validate(job):
    if not isinstance(job, dict):
        raise ValueError("Job must be a JSON object")

    for field in ("title", "script", "duration_seconds", "aspect_ratio"):
        if field not in job:
            raise ValueError(f"Missing required field: {field}")

    if not isinstance(job["title"], str) or not job["title"].strip():
        raise ValueError("Invalid title")

    if not isinstance(job["script"], str) or not job["script"].strip():
        raise ValueError("Invalid script")

    duration = job["duration_seconds"]
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        raise ValueError("Invalid duration_seconds")

    if duration <= 0:
        raise ValueError("Duration must be greater than zero")

    if not isinstance(job["aspect_ratio"], str) or not job["aspect_ratio"].strip():
        raise ValueError("Invalid aspect_ratio")


def update_status():
    plans = []

    for plan_file in JOBS.glob("*.json"):
        if plan_file.name.endswith("_visual.json"):
            continue
        try:
            plans.append(json.loads(plan_file.read_text()))
        except Exception:
            continue

    statuses = [p.get("status") for p in plans]

    save_json(STATE / "worker_status.json", {
        "worker": "online" if RUNNING else "stopped",
        "updated_at": now(),
        "active_job": ACTIVE_JOB,
        "queued_jobs": len(list(INBOX.glob("*.json"))),
        "processing_jobs": len(list(PROCESSING.glob("*.json"))),
        "completed_jobs": statuses.count("completed"),
        "rendered_jobs": statuses.count("rendered_without_audio"),
        "failed_jobs": len(list(FAILED.glob("*.error.json")))
    })


def move_failed(path, job_id, error):
    destination = FAILED / f"{job_id}.json"

    if path.exists():
        os.replace(path, destination)

    save_json(FAILED / f"{job_id}.error.json", {
        "job_id": job_id,
        "error": str(error),
        "failed_at": now()
    })

    log(f"JOB FAILED PERMANENTLY: {job_id}: {error}")


def normalize_processing_id(path):
    if re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        path.stem
    ):
        return path

    new_path = PROCESSING / f"{uuid.uuid4()}.json"
    os.replace(path, new_path)
    return new_path


def process_job(path):
    global ACTIVE_JOB

    path = normalize_processing_id(path)
    job_id = path.stem
    ACTIVE_JOB = job_id

    plan_path = JOBS / f"{job_id}.json"
    manifest_path = JOBS / f"{job_id}_visual.json"

    log(f"PROCESSING JOB: {job_id}")

    # Load or create the persistent scene plan.
    try:
        if plan_path.exists():
            plan = json.loads(plan_path.read_text())
            log(f"RECOVERY: Existing scene plan loaded: {job_id}")

            # Detect and rebuild incomplete legacy scene plans.
            required_scene_fields = (
                "scene_number", "narration", "start_seconds",
                "end_seconds", "duration_seconds",
                "visual_prompt", "visual_settings"
            )

            scenes = plan.get("scenes")
            stale_plan = (
                not isinstance(scenes, list)
                or not scenes
                or any(
                    not isinstance(scene, dict)
                    or any(
                        field not in scene or scene[field] is None
                        for field in required_scene_fields
                    )
                    or not isinstance(scene.get("visual_prompt"), str)
                    or not scene.get("visual_prompt", "").strip()
                    for scene in scenes
                )
            )

            if stale_plan:
                request = plan.get("request")
                if not isinstance(request, dict):
                    raise ValueError("Legacy plan has no valid original request")

                request = dict(request)
                defaults = {
                    "visual_style": "cinematic",
                    "language": "English",
                    "title": "Untitled",
                    "resolution": "source",
                    "fps": "source"
                }
                for key, value in defaults.items():
                    if request.get(key) is None:
                        request[key] = value

                validate(request)
                rebuilt_scenes = build_scene_plan(request)

                plan.update({
                    "request": request,
                    "status": "scene_plan_created",
                    "scene_count": len(rebuilt_scenes),
                    "scenes": rebuilt_scenes,
                    "render_attempts": int(plan.get("render_attempts", 0))
                })

                save_json(plan_path, plan)
                log(
                    f"RECOVERY: Legacy scene plan rebuilt: {job_id}; "
                    f"scenes={len(rebuilt_scenes)}"
                )

        else:
            job = json.loads(path.read_text())
            validate(job)

            scenes = build_scene_plan(job)

            plan = {
                "job_id": job_id,
                "received_at": now(),
                "status": "scene_plan_created",
                "request": job,
                "scene_count": len(scenes),
                "scenes": scenes,
                "render_attempts": 0
            }

            save_json(plan_path, plan)
            log(f"SCENE PLAN CREATED: {job_id}; scenes={len(scenes)}")

    except Exception as error:
        move_failed(path, job_id, error)
        ACTIVE_JOB = None
        return

    # Build or recover the visual manifest.
    try:
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text())
            log(f"RECOVERY: Existing visual manifest loaded: {job_id}")
        else:
            manifest = build_visual_manifest(plan)
            save_json(manifest_path, manifest)

        plan["visual_manifest"] = str(manifest_path)
        plan["visual_assets_scanned"] = manifest.get("assets_scanned", 0)
        plan["matched_scenes"] = manifest.get("matched_scenes", 0)
        plan["missing_scenes"] = manifest.get("missing_scenes", 0)

    except Exception as error:
        move_failed(path, job_id, error)
        ACTIVE_JOB = None
        return

    # Reconcile an existing valid output before rendering again.
    try:
        job_data = plan.get("request") or json.loads(path.read_text())

        if reconcile_existing_output(
            job_id, job_data, plan, manifest, manifest_path
        ):
            accepted_path = ACCEPTED / f"{job_id}.json"
            if path.exists() and path.resolve() != accepted_path.resolve():
                os.replace(path, accepted_path)
            ACTIVE_JOB = None
            return

    except Exception as error:
        log(f"OUTPUT RECOVERY CHECK ERROR: {job_id}: {error}")

    # Respect retry limit and backoff.
    attempts = int(plan.get("render_attempts", 0))

    if attempts >= MAX_ATTEMPTS:
        move_failed(
            path, job_id,
            plan.get("last_error", "Maximum render attempts reached")
        )
        ACTIVE_JOB = None
        return

    retry_after = float(plan.get("retry_after") or 0)

    if time.time() < retry_after:
        ACTIVE_JOB = None
        return

    # Persist attempt before rendering, so restarts cannot lose it.
    attempts += 1
    plan["render_attempts"] = attempts
    plan["status"] = "rendering"
    plan["render_started_at"] = now()
    plan["retry_after"] = None
    save_json(plan_path, plan)

    update_status()

    log(f"RENDER START: {job_id}; attempt={attempts}/{MAX_ATTEMPTS}")

    try:
        result = render(manifest_path)

        if result.get("status") != "rendered":
            raise RuntimeError(f"Unexpected renderer result: {result}")

        silent_output = Path(result["output"])
        if not silent_output.exists() or silent_output.stat().st_size <= 0:
            raise RuntimeError("Rendered silent video missing or empty")

        manifest = json.loads(manifest_path.read_text())

        for scene in manifest.get("scenes", []):
            visual = scene.get("visual", {})
            scene["render_status"] = "passed"
            scene["visual_status"] = (
                "asset_used" if visual.get("selected_asset")
                else "procedural_fallback"
            )

        manifest["renderer_status"] = "passed"
        manifest["audio_status"] = "generating"
        save_json(manifest_path, manifest)

        log(f"AUDIO GENERATION START: {job_id}")
        generate_audio(manifest_path)

        manifest = json.loads(manifest_path.read_text())
        audio_output = Path(manifest.get("audio_file", ""))

        if not audio_output.exists():
            raise RuntimeError("Audio engine did not publish narration WAV")

        final_output = COMPLETED / f"{job_id}.mp4"
        mux_result = mux_audio_video(
            silent_output,
            audio_output,
            final_output,
            float(job_data.get("duration_seconds") or job_data.get("request", {}).get("duration_seconds") or 0)
        )

        # Final output is now verified to contain H.264 + AAC.
        manifest = json.loads(manifest_path.read_text())
        manifest["renderer_status"] = "passed"
        manifest["audio_status"] = "generated"
        manifest["final_output"] = str(final_output)

        for scene in manifest.get("scenes", []):
            scene["render_status"] = "passed"
            scene["audio_status"] = "generated"

        save_json(manifest_path, manifest)

        plan["status"] = "completed"
        plan["video_status"] = "rendered"
        plan["visual_status"] = "rendered_with_fallbacks"
        plan["audio_status"] = "generated"
        plan["video_qc"] = "passed"
        plan["audio_qc"] = "passed"
        plan["render_result"] = mux_result
        plan["rendered_at"] = plan.get("rendered_at") or now()
        plan["completed_at"] = now()
        plan["last_error"] = None
        plan["retry_after"] = None
        save_json(plan_path, plan)

        accepted_path = ACCEPTED / f"{job_id}.json"
        if path.exists() and path.resolve() != accepted_path.resolve():
            os.replace(path, accepted_path)

        log(
            f"JOB COMPLETED WITH AUDIO: {job_id}; "
            f"output={final_output}; size={mux_result['file_size']}"
        )

    except Exception as error:
        plan["last_error"] = f"{type(error).__name__}: {error}"
        plan["last_failed_at"] = now()

        if attempts >= MAX_ATTEMPTS:
            save_json(plan_path, plan)
            move_failed(path, job_id, plan["last_error"])
        else:
            plan["status"] = "render_retry_wait"
            plan["retry_after"] = time.time() + RETRY_DELAY
            save_json(plan_path, plan)

            log(
                f"RENDER RETRY SCHEDULED: {job_id}; "
                f"attempt={attempts}/{MAX_ATTEMPTS}; "
                f"error={plan['last_error']}"
            )

    finally:
        ACTIVE_JOB = None


def main():
    lock_file = open(STATE / "worker.lock", "w")

    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("Worker already running; exiting.")
        return

    log("MUSE AUTOMATIC VIDEO WORKER ONLINE")

    while RUNNING:
        try:
            # Recover interrupted processing jobs.
            for path in sorted(PROCESSING.glob("*.json")):
                if RUNNING:
                    process_job(path)

            # Claim new jobs using a permanent UUID filename.
            for source in sorted(INBOX.glob("*.json")):
                if not RUNNING:
                    break

                job_id = str(uuid.uuid4())
                claimed = PROCESSING / f"{job_id}.json"

                try:
                    os.replace(source, claimed)
                except FileNotFoundError:
                    continue

                log(f"JOB CLAIMED: {job_id}")
                process_job(claimed)

            # Recover accepted jobs that were waiting for later engines.
            terminal_statuses = {"completed", "failed"}

            for source in sorted(ACCEPTED.glob("*.json")):
                if not RUNNING:
                    break

                try:
                    plan_path = JOBS / source.name
                    if plan_path.exists():
                        existing_plan = json.loads(plan_path.read_text())
                        if existing_plan.get("status") in terminal_statuses:
                            continue

                    log(f"ACCEPTED JOB RECOVERY: {source.stem}")
                    process_job(source)

                except Exception as error:
                    log(
                        f"ACCEPTED RECOVERY ERROR: {source.stem}: "
                        f"{type(error).__name__}: {error}"
                    )

            update_status()

        except Exception as error:
            log(f"WORKER ERROR: {type(error).__name__}: {error}")

        for _ in range(5):
            if not RUNNING:
                break
            time.sleep(1)

    update_status()
    log("MUSE AUTOMATIC VIDEO WORKER STOPPED")


if __name__ == "__main__":
    main()
