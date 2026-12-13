from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Stage(Model):
    id: Identifier
    date: date
    photos: list[str] = Field(min_length=1, max_length=8)
    description: str = Field(min_length=1)
    # User-supplied, cropped, single-person photos; no implicit face selection.
    single_subject_confirmed: bool = False
    evidence: Literal["original_photos", "age_inference"] = "original_photos"


class Event(Model):
    id: Identifier
    date: date
    stage_id: Identifier
    title: str = Field(min_length=1, max_length=120)
    narration: str = Field(min_length=1, max_length=1500)
    scene: str = Field(min_length=1, max_length=2000)
    must_include: bool = True


class SoundCue(Model):
    event_id: Identifier
    file: str
    offset_seconds: float = Field(default=0, ge=0, le=3600)
    duration_seconds: float = Field(gt=0, le=3600)
    gain_db: float = Field(default=-12, ge=-60, le=0)


class Project(Model):
    schema_version: Literal["1"] = "1"
    id: Identifier
    title: str = Field(min_length=1, max_length=200)
    person_name: str = Field(min_length=1, max_length=100)
    birth_date: date
    style: Literal["realistic", "chibi"] = "realistic"
    stages: list[Stage] = Field(min_length=1)
    events: list[Event] = Field(min_length=1)
    fps: Literal[24, 25, 30] = 24
    width: int = Field(default=1280, ge=320, le=3840, multiple_of=2)
    height: int = Field(default=720, ge=240, le=2160, multiple_of=2)
    chapter_max_seconds: int = Field(default=30, ge=5, le=30)
    budget_usd: Decimal = Field(gt=0, max_digits=12, decimal_places=6)
    consent_confirmed: bool = False
    allow_age_inference: bool = False
    music: str | None = None
    # Avoid assuming cloned voices or implied dialogue.
    narration_audio: dict[str, str] = Field(default_factory=dict)
    subtitle_font: str | None = None
    storyboard_file: str | None = None
    sound_cues: list[SoundCue] = Field(default_factory=list)
    pronunciations: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def references_and_dates(self):
        stage_ids = [s.id for s in self.stages]
        event_ids = [e.id for e in self.events]
        if len(set(stage_ids)) != len(stage_ids) or len(set(event_ids)) != len(event_ids):
            raise ValueError("人物阶段和事件ID必须各自唯一")
        if len({s.date for s in self.stages}) != len(self.stages):
            raise ValueError("人物阶段开始日期不能相同")
        stages = {s.id: s for s in self.stages}
        for s in self.stages:
            if s.date < self.birth_date:
                raise ValueError("人物阶段早于出生日期")
            if s.evidence == "age_inference" and not self.allow_age_inference:
                raise ValueError("年龄推演需显式允许")
        for e in self.events:
            if e.stage_id not in stages:
                raise ValueError(f"事件 {e.id} 引用了不存在的阶段")
            if e.date < self.birth_date:
                raise ValueError("事件早于出生日期")
            stage_date = stages[e.stage_id].date
            later = [s.date for s in self.stages if s.date > stage_date]
            if e.date < stage_date or (later and e.date >= min(later)):
                raise ValueError("事件日期不在所引用阶段范围内；阶段日期是该阶段开始日")
        if any(c.event_id not in event_ids for c in self.sound_cues):
            raise ValueError("音效引用不存在的事件")
        if any(not k.strip() or not v.strip() for k, v in self.pronunciations.items()):
            raise ValueError("发音词典的原文与读法不能为空")
        if set(self.narration_audio) - set(event_ids):
            raise ValueError("旁白音频引用不存在的事件")
        if [e.date for e in self.events] != sorted(e.date for e in self.events):
            raise ValueError("首版按年月日顺序叙事，请按日期排序事件")
        return self

    def age_at(self, day: date) -> int:
        return day.year - self.birth_date.year - ((day.month, day.day) < (self.birth_date.month, self.birth_date.day))

    def asset(self, value: str, base: Path) -> Path:
        p = Path(value)
        p = (base / p).resolve() if not p.is_absolute() else p.resolve()
        if not p.is_file():
            raise ValueError(f"素材不存在: {p.name}")
        return p


class Capabilities(Model):
    # This is an operator-verified contract, not a claim based on model names.
    verified: bool = False
    verified_at: date | None = None
    evidence_id: str | None = None
    image_reference: bool = True
    image_max_references: int = Field(default=8, ge=1, le=16)
    video_mode: Literal["first_frame"] = "first_frame"
    video_prompt_max_chars: int = Field(default=1000, ge=100, le=5000)
    video_durations: list[int] = Field(default_factory=lambda: [5, 10], min_length=1)
    video_ratios: list[str] = Field(default_factory=lambda: ["1280:720", "720:1280"], min_length=1)
    real_people: bool = False
    children: bool = False

    @model_validator(mode="after")
    def validate_contract(self):
        if any(n <= 0 or n > 30 for n in self.video_durations):
            raise ValueError("单次生成时长需在1至30秒之间")
        if self.verified and (not self.verified_at or not self.evidence_id):
            raise ValueError("能力验证需记录日期和证据ID")
        return self


class Prices(Model):
    # Conservative upper bounds per request, not advertised provider prices.
    chat_usd: Decimal = Field(default=Decimal("0.05"), ge=0)
    image_usd: Decimal = Field(default=Decimal("0.20"), ge=0)
    speech_usd: Decimal = Field(default=Decimal("0.10"), ge=0)
    video_second_usd: Decimal = Field(default=Decimal("0.20"), ge=0)


class Settings(Model):
    schema_version: Literal["1"] = "1"
    openai_base_url: str = "https://api.openai.com/v1"
    openai_key_env: str = "OPENAI_API_KEY"
    chat_model: str = "gpt-4.1"
    image_model: str = "gpt-image-1"
    image_size: str = "1536x1024"
    image_quality: Literal["low", "medium", "high", "auto"] = "high"
    image_input_fidelity: Literal["low", "high"] | None = "high"
    speech_model: str = "gpt-4o-mini-tts"
    voice: str = "alloy"
    runway_base_url: str = "https://api.dev.runwayml.com/v1"
    runway_key_env: str = "RUNWAY_API_KEY"
    video_model: str = "gen4_turbo"
    capabilities: Capabilities = Field(default_factory=Capabilities)
    prices: Prices = Field(default_factory=Prices)
    timeout_seconds: int = Field(default=120, ge=1, le=600)
    poll_seconds: float = Field(default=5, ge=0.1, le=60)
    poll_limit: int = Field(default=120, ge=1, le=10000)
    quality_attempts: int = Field(default=2, ge=1, le=5)
    ffmpeg_threads: int = Field(default=2, ge=1, le=4)


class Beat(Model):
    second: int = Field(ge=0, lt=30)
    action: str = Field(min_length=1)
    camera: str = Field(min_length=1)


class Shot(Model):
    id: Identifier
    event_id: Identifier
    stage_id: Identifier
    duration_seconds: int = Field(ge=1, le=30)
    image_prompt: str = Field(min_length=1, max_length=10000)
    video_prompt: str = Field(min_length=1, max_length=5000)
    purpose: str = Field(min_length=1)
    start_state: str = Field(min_length=1)
    end_state: str = Field(min_length=1)
    sound: str = ""
    beats: list[Beat]

    @model_validator(mode="after")
    def complete_beats(self):
        if [b.second for b in self.beats] != list(range(self.duration_seconds)):
            raise ValueError("逐秒动作与运镜须完整覆盖镜头，且按秒排序")
        return self


class Storyboard(Model):
    shots: list[Shot] = Field(min_length=1, max_length=120)

    def check(self, project: Project, settings: Settings, audio_seconds: dict[str, float]):
        events = {e.id: e for e in project.events}
        ids: set[str] = set()
        order: list[str] = []
        seconds = {e.id: 0 for e in project.events}
        for s in self.shots:
            if s.id in ids or s.event_id not in events:
                raise ValueError("镜头ID重复或引用不存在的事件")
            ids.add(s.id)
            if s.stage_id != events[s.event_id].stage_id:
                raise ValueError("镜头人物阶段与事件不一致")
            if s.duration_seconds not in settings.capabilities.video_durations:
                raise ValueError("镜头时长不在模型能力列表中")
            if s.duration_seconds > project.chapter_max_seconds:
                raise ValueError("镜头长于章节上限")
            if not order or order[-1] != s.event_id:
                order.append(s.event_id)
            seconds[s.event_id] += s.duration_seconds
        # Keep each event contiguous; no unannounced flashbacks.
        if order != [e.id for e in project.events]:
            raise ValueError("镜头须按顺序连续覆盖所有输入事件")
        for e in project.events:
            if seconds[e.id] < audio_seconds[e.id] + 0.5:
                raise ValueError(f"事件 {e.id} 的镜头不足以承载实测旁白")
        for cue in project.sound_cues:
            if cue.offset_seconds + cue.duration_seconds > seconds[cue.event_id]:
                raise ValueError("音效时间超出事件区间")
        return self
