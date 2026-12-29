import json
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path.home() / "muse-worker"

# Conservative safety thresholds
MIN_FREE_RAM_MB = 700
RESUME_RAM_MB = 1100
MIN_FREE_STORAGE_GB = 1.5
MAX_TEMP_C = 47.0
RESUME_TEMP_C = 43.0
MIN_BATTERY_PERCENT = 15


def memory_info():
    values = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            values[key] = int(value.strip().split()[0])
    except Exception:
        pass

    available = values.get("MemAvailable", 0) / 1024
    total = values.get("MemTotal", 0) / 1024
    return {
        "available_mb": round(available),
        "total_mb": round(total),
    }


def storage_info():
    usage = shutil.disk_usage(ROOT)
    return {
        "free_gb": round(usage.free / (1024 ** 3), 2),
    }


def thermal_info():
    readings = []

    for path in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
        try:
            raw = int(path.read_text().strip())
            if raw > 0:
                temp = raw / 1000 if raw > 1000 else raw
                if 0 < temp < 120:
                    readings.append(round(temp, 1))
        except Exception:
            continue

    return {
        "max_c": max(readings) if readings else None,
        "zones_read": len(readings),
    }


def battery_info():
    try:
        result = subprocess.run(
            ["termux-battery-status"],
            capture_output=True,
            text=True,
            timeout=5
        )
        data = json.loads(result.stdout)
        return {
            "percent": data.get("percentage"),
            "status": data.get("status"),
            "temperature_c": data.get("temperature"),
        }
    except Exception:
        return {
            "percent": None,
            "status": None,
            "temperature_c": None,
        }


def snapshot():
    mem = memory_info()
    disk = storage_info()
    thermal = thermal_info()
    battery = battery_info()

    temps = [t for t in (
        thermal["max_c"],
        battery["temperature_c"]
    ) if isinstance(t, (int, float))]

    max_temp = max(temps) if temps else None

    return {
        "ram": mem,
        "storage": disk,
        "thermal": {
            "max_c": max_temp,
            "thermal_zones_read": thermal["zones_read"],
        },
        "battery": battery,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def safety_check(data, previously_paused=False):
    reasons = []

    ram = data["ram"]["available_mb"]
    storage = data["storage"]["free_gb"]
    temp = data["thermal"]["max_c"]
    battery = data["battery"]

    ram_limit = RESUME_RAM_MB if previously_paused else MIN_FREE_RAM_MB
    temp_limit = RESUME_TEMP_C if previously_paused else MAX_TEMP_C

    if ram < ram_limit:
        reasons.append(f"Low available RAM: {ram} MB")

    if storage < MIN_FREE_STORAGE_GB:
        reasons.append(f"Low free storage: {storage} GB")

    if temp is not None and temp >= temp_limit:
        reasons.append(f"High device temperature: {temp} C")

    percent = battery.get("percent")
    status = str(battery.get("status") or "").upper()

    if isinstance(percent, (int, float)):
        charging = "CHARG" in status or "FULL" in status
        if percent < MIN_BATTERY_PERCENT and not charging:
            reasons.append(f"Low battery: {percent}%")

    return reasons


def recommended_threads(data):
    ram = data["ram"]["available_mb"]
    temp = data["thermal"]["max_c"]

    if ram < 1500 or (temp is not None and temp >= 42):
        return 1

    return 2


def wait_until_safe(scene_number, poll_seconds=20):
    paused = False

    while True:
        data = snapshot()
        reasons = safety_check(data, paused)

        if not reasons:
            if paused:
                print(
                    f"SAFETY RESUMED: device is safe; "
                    f"continuing before scene {scene_number}",
                    flush=True
                )
            print(
                f"SAFETY OK | RAM {data['ram']['available_mb']} MB "
                f"| Storage {data['storage']['free_gb']} GB "
                f"| Temp {data['thermal']['max_c']} C "
                f"| Threads {recommended_threads(data)}",
                flush=True
            )
            return data

        paused = True
        print(
            f"RENDER PAUSED before scene {scene_number}: "
            + "; ".join(reasons),
            flush=True
        )
        time.sleep(poll_seconds)


if __name__ == "__main__":
    data = snapshot()
    print(json.dumps(data, indent=2))
    print("Safety issues:", safety_check(data))
    print("Recommended FFmpeg threads:", recommended_threads(data))
