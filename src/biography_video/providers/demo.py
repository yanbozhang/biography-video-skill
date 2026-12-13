from __future__ import annotations

import hashlib
import json
import math
import shutil
import wave
from array import array
from pathlib import Path

from PIL import Image, ImageDraw

from ..media import command
from ..models import Settings


class DemoProvider:
    """Deterministic offline fixtures, explicitly not generative quality evidence."""
    demo = True

    def __init__(self, settings: Settings, root: Path):
        self.settings = settings
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def preflight(self):
        pass

    def close(self):
        pass

    def chat(self, system: str, user: str, images=None) -> dict:
        if "STAGE_ANALYSIS" in system:
            return {"description": "合成演示人物，圆形脸部与几何身体；不是本人身份分析", "ambiguous": False}
        if "VISUAL_QC" in system:
            return {"identity": "pass", "continuity": "pass", "action": "pass",
                    "evidence": "DEMO: deterministic fixture only; no real identity assessment", "issues": []}
        payload = json.loads(user)
        shots = []
        for event in payload["events"]:
            maximum = max(payload["durations"])
            minimum = min(payload["durations"])
            needed = payload["audio_seconds"][event["id"]] + 0.5
            count = max(1, math.ceil(needed / minimum))
            for i in range(count):
                n = minimum
                shots.append({"id": f"S{len(shots)+1:03}", "event_id": event["id"], "stage_id": event["stage_id"],
                              "duration_seconds": n, "image_prompt": f"DEMO {payload['style']}: {event['scene']}",
                              "video_prompt": "DEMO: stable slow push-in", "purpose": event["title"],
                              "start_state": "人物站定", "end_state": "人物站定", "sound": "演示提示音，无真人旁白",
                              "beats": [{"second": j, "action": "保持姿态", "camera": "轻微推进"} for j in range(n)]})
        return {"shots": shots}

    def image(self, prompt: str, refs: list[Path], dest: Path):
        with Image.open(refs[0]) as im:
            im.convert("RGB").resize((640, 360)).save(dest)
        with Image.open(dest) as im:
            draw = ImageDraw.Draw(im)
            draw.rectangle((0, 0, 640, 24), fill=(12, 12, 12))
            draw.text((8, 6), "SYNTHETIC DEMO - NOT IDENTITY VALIDATION", fill="white")
            im.save(dest)

    def speech(self, text: str, dest: Path):
        sr = 48000
        n = max(2.0, min(8.0, len(text) * .13))
        # Quiet tone, NOT pretend narration. Marked in project and final subtitles.
        samples = array("h", (int(500 * math.sin(2 * math.pi * 220 * i / sr)) for i in range(int(sr*n))))
        with wave.open(str(dest), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(sr)
            f.writeframes(samples.tobytes())

    def submit_video(self, prompt: str, image: Path, duration: int, ratio: str) -> str:
        task_id = hashlib.sha256((prompt + str(image) + str(duration) + ratio).encode()).hexdigest()
        dest = self.root / f"{task_id}.mp4"
        width, height = map(int, ratio.split(":"))
        command(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-i", str(image), "-vf",
                 f"scale={width}:{height},zoompan=z='min(zoom+0.0004,1.05)':d=1:s={width}x{height}:fps=24",
                 "-t", str(duration), "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                 "-threads", str(self.settings.ffmpeg_threads), str(dest)])
        return task_id

    def poll_video(self, task_id: str) -> dict:
        p = self.root / f"{task_id}.mp4"
        return {"status": "SUCCEEDED", "url": str(p)} if p.is_file() else {"status": "FAILED"}

    def download(self, url: str, dest: Path):
        source = Path(url).resolve()
        if not source.is_relative_to(self.root.resolve()):
            raise ValueError("演示下载路径不在演示目录内")
        shutil.copyfile(source, dest)
