import json
import subprocess
import time
from pathlib import Path
from adaptive_manager import wait_until_safe, recommended_threads

ROOT = Path.home() / "muse-worker"
WORK = ROOT / "state" / "render"
OUTPUT = ROOT / "completed"

PALETTE = [
    "0x101B35",
    "0x182C45",
    "0x20243D",
    "0x132F36",
    "0x29213D"
]

def run(cmd):
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )
    if result.returncode:
        raise RuntimeError(result.stderr[-4000:])
    return result

def verify_video(path, expected_duration, width, height):
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        return False

    try:
        probe = run([
            "ffprobe", "-v", "error",
            "-show_entries",
            "format=duration:stream=codec_name,width,height",
            "-of", "json",
            str(path)
        ])
        details = json.loads(probe.stdout)
        video = next(
            item for item in details["streams"]
            if item.get("codec_name") == "h264"
        )
        actual = float(details["format"]["duration"])

        return (
            abs(actual - expected_duration) <= 1.0
            and video["width"] == width
            and video["height"] == height
        )
    except Exception:
        return False


def parse_resolution(value, aspect):
    if isinstance(value, str) and "x" in value.lower():
        w, h = value.lower().split("x", 1)
        return int(w), int(h)

    if ":" in str(aspect):
        a, b = map(float, aspect.split(":"))
        if a > b:
            return 1920, 1080
        return 1080, 1920

    return 1280, 720

def render(manifest_path):
    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text())

    job_id = manifest["job_id"]
    title = manifest["title"]
    duration = float(manifest["duration_seconds"])
    fps_value = manifest.get("fps", 30)

    if fps_value in (None, "", "source"):
        fps = 30
    else:
        fps = int(fps_value)

    if fps < 1 or fps > 60:
        raise ValueError("FPS must be between 1 and 60")

    width, height = parse_resolution(
        manifest.get("resolution"),
        manifest.get("aspect_ratio", "16:9")
    )

    if duration <= 0 or fps <= 0:
        raise ValueError("Invalid duration or FPS")

    if width <= 0 or height <= 0:
        raise ValueError("Invalid resolution")

    width -= width % 2
    height -= height % 2

    job_dir = WORK / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)

    segments = []
    total = 0.0

    for index, scene in enumerate(manifest["scenes"]):
        safety_data = wait_until_safe(index + 1)
        threads = recommended_threads(safety_data)
        seconds = float(scene["duration_seconds"])
        if seconds <= 0:
            raise ValueError("Invalid scene duration")

        total += seconds

        text_dir = job_dir / f"scene_{index:03d}"
        text_dir.mkdir(exist_ok=True)

        title_file = text_dir / "title.txt"
        narration_file = text_dir / "narration.txt"

        title_file.write_text(title, encoding="utf-8")
        narration_file.write_text(
            scene.get("narration", ""),
            encoding="utf-8"
        )

        visual = scene.get("visual", {})
        asset = visual.get("selected_asset")
        asset = Path(asset) if asset else None

        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]

        if asset and asset.is_file():
            if asset.suffix.lower() in {
                ".jpg", ".jpeg", ".png", ".webp"
            }:
                cmd += [
                    "-loop", "1",
                    "-framerate", str(fps),
                    "-i", str(asset)
                ]
            elif asset.suffix.lower() in {
                ".mp4", ".mov", ".mkv", ".webm"
            }:
                cmd += ["-stream_loop", "-1", "-i", str(asset)]
            else:
                asset = None

        if not asset or not asset.is_file():
            color = PALETTE[index % len(PALETTE)]
            cmd += [
                "-f", "lavfi",
                "-i",
                f"color=c={color}:s={width}x{height}:r={fps}:d={seconds}"
            ]

        fade = min(0.5, seconds / 4)
        fade_out_start = max(0, seconds - fade)

        filters = (
            f"scale={width}:{height}:"
            "force_original_aspect_ratio=increase,"
            f"crop={width}:{height},"
            f"fps={fps},"
            "setsar=1,"
            f"drawtext=textfile={title_file}:"
            "fontcolor=white:fontsize=h/22:"
            "x=(w-text_w)/2:y=h*0.25:"
            "box=1:boxcolor=black@0.4:boxborderw=24,"
            f"drawtext=textfile={narration_file}:"
            "fontcolor=white:fontsize=h/32:"
            "x=(w-text_w)/2:y=h*0.48:"
            "box=1:boxcolor=black@0.45:boxborderw=20,"
            f"fade=t=in:st=0:d={fade},"
            f"fade=t=out:st={fade_out_start}:d={fade},"
            "format=yuv420p"
        )

        segment = job_dir / f"segment_{index:03d}.mp4"

        # Recover previously completed scenes.
        if verify_video(segment, seconds, width, height):
            print(
                f"RECOVERY: scene {index + 1} already verified; skipping",
                flush=True
            )
            segments.append(segment)
            continue

        if segment.exists():
            segment.unlink()

        # Render to a temporary file; publish only after verification.
        segment_tmp = job_dir / f"segment_{index:03d}.partial.mp4"

        cmd += [
            "-t", str(seconds),
            "-vf", filters,
            "-an",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "19",
            "-threads", str(threads),
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(segment_tmp)
        ]

        print(f"Rendering scene {index + 1}/{len(manifest['scenes'])}")

        for attempt in range(1, 4):
            try:
                if segment_tmp.exists():
                    segment_tmp.unlink()

                run(cmd)

                if not verify_video(
                    segment_tmp, seconds, width, height
                ):
                    raise RuntimeError(
                        "Rendered scene failed verification"
                    )

                segment_tmp.replace(segment)
                print(
                    f"SCENE VERIFIED: {index + 1}; attempt {attempt}",
                    flush=True
                )
                break

            except Exception as exc:
                print(
                    f"SCENE RETRY: {index + 1}; "
                    f"attempt {attempt}/3; {exc}",
                    flush=True
                )

                if segment_tmp.exists():
                    segment_tmp.unlink()

                if attempt == 3:
                    raise

                time.sleep(attempt * 2)

        segments.append(segment)

    if abs(total - duration) > 0.1:
        raise ValueError(
            f"Scene duration mismatch: {total} vs {duration}"
        )

    concat_file = job_dir / "concat.txt"
    concat_file.write_text(
        "".join(f"file '{p}'\n" for p in segments),
        encoding="utf-8"
    )

    output = OUTPUT / f"{job_id}.mp4"
    output_tmp = OUTPUT / f"{job_id}.partial.mp4"

    if output_tmp.exists():
        output_tmp.unlink()

    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_file),
        "-t", str(duration),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output_tmp)
    ])

    # Verify the exported video before publishing it.
    probe = run([
        "ffprobe", "-v", "error",
        "-show_entries",
        "format=duration:stream=codec_name,width,height",
        "-of", "json",
        str(output_tmp)
    ])

    details = json.loads(probe.stdout)
    video = next(
        s for s in details["streams"]
        if s.get("codec_name") == "h264"
    )

    actual_duration = float(details["format"]["duration"])

    if abs(actual_duration - duration) > 1.0:
        raise RuntimeError("Output duration verification failed")

    if video["width"] != width or video["height"] != height:
        raise RuntimeError("Output resolution verification failed")

    output_tmp.replace(output)

    return {
        "status": "rendered",
        "output": str(output),
        "duration": actual_duration,
        "resolution": f"{width}x{height}",
        "fps": fps,
        "file_size": output.stat().st_size
    }


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        raise SystemExit(
            "Usage: python renderer.py PATH_TO_VISUAL_MANIFEST"
        )

    result = render(sys.argv[1])
    print(json.dumps(result, indent=2))
