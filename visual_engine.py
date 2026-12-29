import json
import re
from pathlib import Path

ROOT = Path.home() / "muse-worker"

ASSET_DIRS = {
    "images": ROOT / "assets/images",
    "video": ROOT / "assets/video"
}

SUPPORTED = {
    "images": {".jpg", ".jpeg", ".png", ".webp"},
    "video": {".mp4", ".mov", ".mkv", ".webm"}
}


def keywords(text):
    words = re.findall(r"[a-zA-Z0-9]+", text.lower())

    stopwords = {
        "the", "and", "for", "with", "from", "that",
        "this", "into", "every", "their", "visual",
        "scene", "create", "cinematic", "shot",
        "documentary", "style", "camera", "movement"
    }

    return {
        word for word in words
        if len(word) > 2 and word not in stopwords
    }


def scan_assets():
    assets = []

    for category, folder in ASSET_DIRS.items():
        folder.mkdir(parents=True, exist_ok=True)

        for path in folder.rglob("*"):
            if path.is_file() and path.suffix.lower() in SUPPORTED[category]:
                assets.append({
                    "path": str(path),
                    "category": category,
                    "keywords": keywords(path.stem.replace("_", " "))
                })

    return assets


def match_asset(scene, assets):
    prompt = scene.get("visual_prompt", "")
    narration = scene.get("narration", "")

    search_words = keywords(narration + " " + prompt)

    matches = []

    for asset in assets:
        overlap = search_words.intersection(asset["keywords"])

        if overlap:
            matches.append({
                "path": asset["path"],
                "category": asset["category"],
                "matched_keywords": sorted(overlap),
                "score": len(overlap) / max(1, len(search_words))
            })

    matches.sort(key=lambda item: item["score"], reverse=True)

    if matches:
        return {
            "status": "asset_matched",
            "selected_asset": matches[0]["path"],
            "asset_type": matches[0]["category"],
            "match_score": round(matches[0]["score"], 4),
            "alternatives": matches[1:4]
        }

    return {
        "status": "missing_asset",
        "selected_asset": None,
        "asset_type": None,
        "match_score": 0,
        "alternatives": []
    }


def build_visual_manifest(plan):
    assets = scan_assets()
    output_scenes = []

    for scene in plan["scenes"]:
        result = match_asset(scene, assets)

        output_scenes.append({
            "scene_number": scene["scene_number"],
            "start_seconds": scene["start_seconds"],
            "end_seconds": scene["end_seconds"],
            "duration_seconds": scene["duration_seconds"],
            "narration": scene["narration"],
            "visual_prompt": scene["visual_prompt"],
            "visual": result,
            "render_status": "waiting_for_renderer"
        })

    return {
        "job_id": plan["job_id"],
        "title": plan["request"]["title"],
        "duration_seconds": plan["request"]["duration_seconds"],
        "aspect_ratio": plan["request"]["aspect_ratio"],
        "resolution": plan["request"].get("resolution", "source"),
        "fps": plan["request"].get("fps", "source"),
        "scene_count": len(output_scenes),
        "assets_scanned": len(assets),
        "matched_scenes": sum(
            s["visual"]["status"] == "asset_matched"
            for s in output_scenes
        ),
        "missing_scenes": sum(
            s["visual"]["status"] == "missing_asset"
            for s in output_scenes
        ),
        "scenes": output_scenes,
        "renderer_status": "waiting_for_renderer"
    }
