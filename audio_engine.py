import json
import subprocess
import sys
import os
import tempfile
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path.home() / "muse-worker"
AUDIO_ROOT = ROOT / "assets" / "audio"
ENGINE_VERSION = "1.0"

def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(p.stderr[-2500:])
    return p.stdout.strip()

def probe_duration(path):
    value = run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path)
    ])
    return float(value)

def atomic_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, path)

def get_language(manifest):
    language = manifest.get("language")
    if language:
        return str(language)

    plan_path = ROOT / "state" / "jobs" / f"{manifest['job_id']}.json"
    if plan_path.exists():
        try:
            plan = json.loads(plan_path.read_text())
            request = plan.get("request", {})
            if isinstance(request, dict):
                language = request.get("language")
                if language:
                    return str(language)
        except Exception:
            pass

    return "en"

def normalize_voice(language, requested_voice=None):
    aliases = {
        "english": "en",
        "en-us": "en-us",
        "en-gb": "en-gb",
        "hindi": "hi",
        "hi-in": "hi",
        "spanish": "es",
        "french": "fr",
        "german": "de",
        "italian": "it",
        "portuguese": "pt",
        "russian": "ru",
        "japanese": "ja",
        "chinese": "zh",
    }

    value = str(requested_voice or language or "en").strip()
    return aliases.get(value.lower(), value)

def generate(manifest_path, voice=None, rate=145):
    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text())

    job_id = str(manifest["job_id"])
    scenes = manifest.get("scenes", [])
    if not scenes:
        raise ValueError("Manifest contains no scenes")

    language = get_language(manifest)
    voice = normalize_voice(language, voice)

    output_dir = AUDIO_ROOT / job_id
    output_dir.mkdir(parents=True, exist_ok=True)

    scene_files = []
    results = []

    print(f"Audio Engine {ENGINE_VERSION}")
    print(f"Job: {job_id}")
    print(f"Language/voice: {language}/{voice}")
    print(f"Scenes: {len(scenes)}")

    for index, scene in enumerate(scenes, 1):
        narration = str(scene.get("narration") or "").strip()
        start = float(scene["start_seconds"])
        end = float(scene["end_seconds"])
        slot = end - start

        if not narration:
            raise ValueError(f"Scene {index}: narration is empty")
        if slot <= 0:
            raise ValueError(f"Scene {index}: invalid duration")

        raw = output_dir / f"scene_{index:03d}_raw.wav"
        final = output_dir / f"scene_{index:03d}.wav"

        print(f"Generating scene {index}/{len(scenes)}")

        run([
            "espeak",
            "-v", voice,
            "-s", str(int(rate)),
            "-w", str(raw),
            narration
        ])

        speech_duration = probe_duration(raw)
        tempo = 1.0

        if speech_duration > slot:
            tempo = speech_duration / slot
            if tempo > 1.35:
                raise RuntimeError(
                    f"Scene {index}: speech is {speech_duration:.2f}s "
                    f"but scene allows {slot:.2f}s. "
                    "Refusing to cut narration or excessively speed it up."
                )

        filters = []
        if tempo > 1.001:
            filters.append(f"atempo={tempo:.5f}")

        filters.extend([
            "apad",
            f"atrim=duration={slot:.6f}",
            "asetpts=N/SR/TB"
        ])

        run([
            "ffmpeg", "-y", "-v", "error",
            "-i", str(raw),
            "-af", ",".join(filters),
            "-ar", "48000",
            "-ac", "2",
            "-c:a", "pcm_s16le",
            str(final)
        ])

        final_duration = probe_duration(final)
        if abs(final_duration - slot) > 0.08:
            raise RuntimeError(
                f"Scene {index}: duration verification failed "
                f"({final_duration:.3f}s vs {slot:.3f}s)"
            )

        scene_files.append(final)
        results.append({
            "scene_number": index,
            "narration": narration,
            "start_seconds": start,
            "end_seconds": end,
            "target_duration": round(slot, 4),
            "original_speech_duration": round(speech_duration, 4),
            "tempo_factor": round(tempo, 4),
            "audio_file": str(final),
            "status": "generated",
            "sample_rate": 48000,
            "channels": 2
        })

    concat_file = output_dir / "audio_concat.txt"
    concat_file.write_text(
        "".join(f"file '{p}'\n" for p in scene_files)
    )

    final_audio = output_dir / "narration.wav"
    temp_audio = output_dir / "narration.partial.wav"

    run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_file),
        "-c:a", "pcm_s16le",
        str(temp_audio)
    ])

    expected = float(manifest["duration_seconds"])
    actual = probe_duration(temp_audio)

    if abs(actual - expected) > 0.15:
        raise RuntimeError(
            f"Full narration duration mismatch: "
            f"{actual:.3f}s vs {expected:.3f}s"
        )

    os.replace(temp_audio, final_audio)

    audio_manifest = {
        "engine": "Muse Audio Engine",
        "version": ENGINE_VERSION,
        "job_id": job_id,
        "language": language,
        "voice": voice,
        "rate": int(rate),
        "duration_seconds": actual,
        "sample_rate": 48000,
        "channels": 2,
        "scene_count": len(results),
        "audio_file": str(final_audio),
        "status": "generated",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scenes": results
    }

    atomic_json(output_dir / "audio_manifest.json", audio_manifest)

    manifest["audio_status"] = "generated"
    manifest["audio_file"] = str(final_audio)
    manifest["audio_manifest"] = str(output_dir / "audio_manifest.json")

    for scene, result in zip(scenes, results):
        scene["audio_status"] = "generated"
        scene["audio"] = result

    atomic_json(manifest_path, manifest)

    print("\nAUDIO GENERATION SUCCESS")
    print("Output:", final_audio)
    print("Duration:", round(actual, 3), "seconds")
    print("Scenes:", len(results))
    print("Manifest:", output_dir / "audio_manifest.json")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python audio_engine.py <visual_manifest.json> [voice] [rate]")
        sys.exit(2)

    voice = sys.argv[2] if len(sys.argv) > 2 else None
    rate = int(sys.argv[3]) if len(sys.argv) > 3 else 145

    try:
        generate(sys.argv[1], voice, rate)
    except Exception as exc:
        print("AUDIO GENERATION FAILED:", exc)
        sys.exit(1)
