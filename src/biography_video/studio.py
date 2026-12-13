"""Audit real media exported from a visible model UI; never fake an API run."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import Field

from .dossier import local_file, prepare
from .media import assemble, decode_check, duration, probe, video_duration
from .models import Model
from .store import atomic_json, file_hash


class StudioExport(Model):
    workflow: Literal["browser_export"] = "browser_export"
    dossier: str
    preproduction_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    model: str = Field(min_length=1)
    kind: Literal["image", "video"]
    asset: str
    prompt_file: str
    # Visible result ID if shown. Do not invent one when UI omits it.
    visible_result_id: str | None = None
    observation_file: str
    reference_files: list[str] = Field(min_length=1)
    review_notes: str = Field(min_length=1)


def inspect_export(path: Path) -> dict:
    export = StudioExport.model_validate_json(path.read_text(encoding="utf-8"))
    base = path.parent
    dossier = local_file(base, export.dossier)
    preproduction = prepare(dossier)
    if preproduction["fingerprint"] != export.preproduction_fingerprint:
        raise ValueError("前期资料已改变，导出记录不能继续绑定旧资料")
    files = [export.asset, export.prompt_file, export.observation_file, *export.reference_files]
    paths = {name: local_file(base, name) for name in files}
    for name, file in paths.items():
        if file.stat().st_size == 0:
            raise ValueError("导出证据不能是空文件")
    if not paths[export.prompt_file].read_text(encoding="utf-8").strip():
        raise ValueError("需保存实际提交的提示词")
    for name in export.reference_files:
        with Image.open(paths[name]) as im:
            im.verify()
    asset = paths[export.asset]
    if export.kind == "video":
        length = video_duration(asset)
        if length > 30.05:
            raise ValueError("单段生成视频超过30秒")
        decode_check(asset)
        metadata = probe(asset)
        details = {"seconds": length, "has_audio": any(s["codec_type"] == "audio" for s in metadata["streams"])}
    else:
        with Image.open(asset) as im:
            im.load()
            details = {"width": im.width, "height": im.height}
    return {"status": "REVIEW_REQUIRED", "workflow": "browser_export", "model": export.model,
            "kind": export.kind, "visible_result_id": export.visible_result_id,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "preproduction_fingerprint": preproduction["fingerprint"],
            "sha256": {name: file_hash(file) for name, file in paths.items()},
            "media": details, "review_notes": export.review_notes,
            "note": "技术检查未认证身份保真或艺术质量；未调用或伪称模型API。"}


class EditSection(Model):
    export_record: str
    seconds: int = Field(ge=1, le=30)
    # A display label preserving source precision, e.g. 2000—2002.
    date_label: str = Field(min_length=1)
    title: str = Field(min_length=1)
    narration: str = Field(min_length=1)
    narration_audio: str
    keep_generated_audio: bool = False


class EditTimeline(Model):
    sections: list[EditSection] = Field(min_length=1, max_length=120)
    width: int = Field(default=1920, ge=320, le=3840, multiple_of=2)
    height: int = Field(default=1080, ge=240, le=2160, multiple_of=2)
    fps: Literal[24, 25, 30] = 24
    font: str = "Noto Sans CJK SC"
    music: str | None = None


def edit_film(path: Path, out: Path) -> dict:
    """Deterministic post-production after browser export, with measured narration."""
    timeline = EditTimeline.model_validate_json(path.read_text(encoding="utf-8"))
    shots, events, cues, evidence = [], [], [], []
    cursor = 0
    fingerprint = None
    for section in timeline.sections:
        record_path = local_file(path.parent, section.export_record)
        record = StudioExport.model_validate_json(record_path.read_text(encoding="utf-8"))
        checked = inspect_export(record_path)
        if record.kind != "video":
            raise ValueError("剪辑输入必须是实际导出的视频")
        if fingerprint is None:
            fingerprint = checked["preproduction_fingerprint"]
        if checked["preproduction_fingerprint"] != fingerprint:
            raise ValueError("不能混合不同前期资料的视频")
        video = local_file(record_path.parent, record.asset)
        voice = local_file(path.parent, section.narration_audio)
        voice_seconds = duration(voice)
        if not any(s["codec_type"] == "audio" for s in probe(voice)["streams"]):
            raise ValueError("旁白素材没有音频流")
        if voice_seconds + 0.25 > section.seconds:
            raise ValueError("实测旁白超出镜头；调整剪辑，不能截断旁白")
        if checked["media"]["seconds"] + 1 / timeline.fps < section.seconds:
            raise ValueError("实际视频比剪辑区间短")
        shots.append({"path": video, "frames": section.seconds * timeline.fps})
        events.append({"start": cursor, "duration": section.seconds, "date": section.date_label,
                       "title": section.title, "narration": section.narration,
                       "audio": voice, "audio_duration": voice_seconds})
        if section.keep_generated_audio:
            if not checked["media"]["has_audio"]:
                raise ValueError("要求保留的生成音轨不存在")
            cues.append({"path": video, "start": cursor, "duration": section.seconds, "gain_db": -15})
        evidence.append({"export": checked, "narration_sha256": file_hash(voice),
                         "narration_seconds": voice_seconds, "start": cursor})
        cursor += section.seconds
    music = local_file(path.parent, timeline.music) if timeline.music else None
    result = assemble(shots, events, out, width=timeline.width, height=timeline.height, fps=timeline.fps,
                      threads=2, music=music, demo=False, font=timeline.font, cues=cues)
    result.update(status="REVIEW_REQUIRED", workflow="browser_export", sha256=file_hash(Path(result["path"])),
                  preproduction_fingerprint=fingerprint, timeline_sha256=file_hash(path),
                  music_sha256=file_hash(music) if music else None,
                  human_review_required=True)
    atomic_json(out / "export-evidence.json", evidence)
    atomic_json(out / "result.json", result)
    return result
