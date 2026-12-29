import re
import math


def split_into_scenes(script):
    # First use paragraph boundaries.
    paragraphs = [
        p.strip()
        for p in re.split(r"\n\s*\n", script.strip())
        if p.strip()
    ]

    if len(paragraphs) > 1:
        return paragraphs

    # If there are no paragraphs, split by sentences.
    sentences = re.split(r"(?<=[.!?])\s+", script.strip())
    sentences = [s.strip() for s in sentences if s.strip()]

    if len(sentences) > 1:
        return sentences

    return [script.strip()]


def build_scene_plan(job):
    script = job["script"]
    total_duration = float(job["duration_seconds"])

    paragraphs = split_into_scenes(script)
    weights = [max(1, len(p.split())) for p in paragraphs]
    total_weight = sum(weights)

    # Allocate exact total duration, avoiding rounding drift.
    durations = []
    remaining = total_duration

    for i, weight in enumerate(weights):
        if i == len(weights) - 1:
            duration = remaining
        else:
            duration = round(total_duration * weight / total_weight, 3)
            remaining -= duration

        durations.append(max(0.001, duration))

    visual_style = str(job.get("visual_style", "cinematic"))
    aspect_ratio = str(job.get("aspect_ratio", "16:9"))
    language = str(job.get("language", "English"))
    title = str(job.get("title", "Untitled"))
    resolution = str(job.get("resolution", "source"))
    fps = job.get("fps", "source")

    shot_types = [
        "wide establishing shot",
        "medium contextual shot",
        "close-up detail shot",
        "environmental cutaway",
        "wide cinematic shot"
    ]

    camera_moves = [
        "slow cinematic push-in",
        "gentle lateral tracking",
        "subtle camera drift",
        "slow parallax movement",
        "stable cinematic framing"
    ]

    scenes = []
    cursor = 0.0

    for index, narration in enumerate(paragraphs):
        duration = durations[index]
        start = round(cursor, 3)
        end = round(cursor + duration, 3)
        cursor += duration

        shot = shot_types[index % len(shot_types)]
        movement = camera_moves[index % len(camera_moves)]

        prompt = (
            f"Create a {visual_style} visual for a documentary video. "
            f"Video title: {title}. "
            f"Scene context: {narration}. "
            f"Shot composition: {shot}. "
            f"Camera movement: {movement}. "
            f"Aspect ratio: {aspect_ratio}. "
            f"Language context: {language}. "
            f"Create imagery that visually communicates the narration. "
            f"Maintain visual continuity with the overall video. "
            f"No random unrelated subjects, no watermarks, "
            f"no unwanted text or captions."
        )

        scenes.append({
            "scene_number": index + 1,
            "narration": narration,
            "start_seconds": start,
            "end_seconds": end,
            "duration_seconds": round(duration, 3),
            "duration_share": round(weights[index] / total_weight, 5),
            "visual_prompt": prompt,
            "visual_settings": {
                "style": visual_style,
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
                "fps": fps
            },
            "visual_status": "waiting_for_visual_engine",
            "audio_status": "waiting_for_audio_engine"
        })

    return scenes
