from __future__ import annotations

import fcntl
import json
import math
import shutil
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Callable

from PIL import Image

from . import __version__
from . import media, prompts
from .models import Project, Settings, Storyboard
from .providers import ProviderRejected
from .store import Store, SubmissionUnknown, QualityFailed, atomic_json, digest, file_hash


@contextmanager
def project_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("同一工作目录已有运行任务") from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


class Runner:
    def __init__(self, project: Project, settings: Settings, provider, root: Path, base: Path):
        self.project, self.settings, self.provider = project, settings, provider
        self.root, self.base = root.resolve(), base.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.root / "jobs.sqlite", project.budget_usd)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir(exist_ok=True)
        self.qc_evidence = []

    def close(self):
        self.store.close()
        self.provider.close()

    def fingerprint(self, name: str, payload: dict, refs=()) -> str:
        # Content hashes, not file names, determine reuse. No credentials in the key.
        settings = self.settings.model_dump(mode="json", exclude={"poll_seconds", "poll_limit", "timeout_seconds", "ffmpeg_threads", "quality_attempts", "prices"})
        return digest({"runtime_version": __version__, "provider_demo": self.provider.demo,
                       "operation": name, "payload": payload, "refs": [file_hash(p) for p in refs],
                       "models_and_capabilities": settings})

    def _begin(self, key: str, name: str, cost: Decimal):
        row = self.store.reserve(key, name, Decimal(0) if self.provider.demo else cost)
        if row["status"] in {"SUBMITTING", "UNKNOWN"}:
            raise SubmissionUnknown(f"任务 {key[:12]} 提交状态未知；请通过 status 获取完整ID并核对提供商")
        if row["status"] == "FAILED":
            raise RuntimeError(f"任务 {key[:12]} 已失败；请修复输入或使用明确的新候选，未自动重发")
        return row

    def json_job(self, name: str, payload: dict, invoke: Callable[[], dict], refs=()) -> dict:
        key = self.fingerprint(name, payload, refs)
        row = self._begin(key, name, self.settings.prices.chat_usd)
        if row["status"] == "SUCCEEDED":
            return json.loads(row["result"])
        self.store.transition(key, "SUBMITTING")
        try:
            result = invoke()
        except ProviderRejected as exc:
            self.store.transition(key, "FAILED", error=str(exc))
            raise
        except Exception:
            self.store.transition(key, "UNKNOWN", error="response_or_submission_unavailable")
            raise
        self.store.transition(key, "SUCCEEDED", result=result)
        atomic_json(self.artifacts / f"{key}.json", result)
        return result

    def file_job(self, name: str, payload: dict, refs: list[Path], extension: str,
                 cost: Decimal, invoke: Callable[[Path], None]) -> Path:
        key = self.fingerprint(name, payload, refs)
        dest = self.artifacts / (key + extension)
        row = self._begin(key, name, cost)
        if row["status"] == "SUCCEEDED":
            result = json.loads(row["result"])
            if not dest.is_file() or file_hash(dest) != result["sha256"]:
                raise ValueError("缓存素材缺失或已改变；不会自动重复收费生成")
            return dest
        self.store.transition(key, "SUBMITTING")
        temp = dest.with_name(dest.stem + ".part" + extension)
        try:
            invoke(temp)
            if not temp.is_file() or temp.stat().st_size == 0:
                raise ValueError("输出文件为空")
            if extension == ".wav":
                media.duration(temp)
            else:
                with Image.open(temp) as im:
                    im.verify()
            temp.replace(dest)
        except ProviderRejected as exc:
            self.store.transition(key, "FAILED", error=str(exc))
            raise
        except Exception:
            self.store.transition(key, "UNKNOWN", error="submission_or_output_unverified")
            raise
        finally:
            temp.unlink(missing_ok=True)
        self.store.transition(key, "SUCCEEDED", result={"file": dest.name, "sha256": file_hash(dest)})
        return dest

    def video_job(self, prompt: str, first: Path, seconds: int, ratio: str, attempt: int) -> Path:
        payload = {"prompt": prompt, "seconds": seconds, "ratio": ratio, "attempt": attempt}
        key = self.fingerprint("video", payload, [first])
        dest = self.artifacts / (key + ".mp4")
        row = self._begin(key, "video", self.settings.prices.video_second_usd * seconds)
        if row["status"] == "SUCCEEDED":
            if not dest.is_file() or file_hash(dest) != json.loads(row["result"])["sha256"]:
                raise ValueError("已生成视频的本地缓存丢失或变化；不会自动重新收费")
            return dest
        if row["status"] == "RESERVED":
            self.store.transition(key, "SUBMITTING")
            try:
                remote_id = self.provider.submit_video(prompt, first, seconds, ratio)
            except ProviderRejected as exc:
                self.store.transition(key, "FAILED", error=str(exc))
                raise
            except Exception:
                self.store.transition(key, "UNKNOWN", error="submission_unconfirmed")
                raise
            self.store.transition(key, "PENDING", remote_id=remote_id)
        else:
            remote_id = row["remote_id"]
        for _ in range(self.settings.poll_limit):
            # Query/download failures keep PENDING: resume queries the same ID.
            result = self.provider.poll_video(remote_id)
            if result["status"] == "FAILED":
                self.store.transition(key, "FAILED", error="provider_task_failed")
                raise RuntimeError("提供商视频任务失败，未自动重发")
            if result["status"] == "SUCCEEDED":
                temp = dest.with_name(dest.stem + ".download.mp4")
                try:
                    self.provider.download(result["url"], temp)
                    actual = media.video_duration(temp)
                    if actual < seconds - 1 / self.project.fps:
                        raise ValueError("视频有效时长不足，不用静帧补足假装成功")
                    media.decode_check(temp, self.settings.ffmpeg_threads)
                    temp.replace(dest)
                finally:
                    temp.unlink(missing_ok=True)
                self.store.transition(key, "SUCCEEDED", result={"file": dest.name, "sha256": file_hash(dest)})
                return dest
            time.sleep(self.settings.poll_seconds)
        raise TimeoutError("本轮轮询已到上限；任务仍可通过resume查询，未重新提交")

    def visual_qc(self, label: str, candidate: list[Path], refs: list[Path], description: str,
                  previous: Path | None = None) -> dict:
        # Explicit roles and immutable original photos, not just previous generated frames.
        images = refs + ([previous] if previous else []) + candidate
        text = {"label": label, "style": self.project.style, "description": description,
                "original_and_anchor_count": len(refs), "previous_frame_count": int(previous is not None),
                "candidate_count": len(candidate), "sampling": "2fps; not exhaustive identity proof"}
        r = self.json_job("visual_qc", {**text, "system": prompts.QC}, lambda: self.provider.chat(prompts.QC, json.dumps(text, ensure_ascii=False), images), images)
        for field in ("identity", "continuity", "action"):
            if r.get(field) not in {"pass", "fail", "insufficient"}:
                raise ValueError("质检输出结构无效")
        evidence = {**text, "result": r, "files": [{"file": str(p), "sha256": file_hash(p)} for p in images]}
        self.qc_evidence.append(evidence)
        atomic_json(self.root / "qc-evidence.json", self.qc_evidence)
        return r

    def preflight(self):
        p, s = self.project, self.settings
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise ValueError("需要FFmpeg和FFprobe")
        if not self.provider.demo:
            if not p.consent_confirmed:
                raise ValueError("需确认照片、叙事与使用范围已获本人或权利人授权")
            cap = s.capabilities
            if not cap.verified or not cap.image_reference or not cap.real_people:
                raise ValueError("模型能力尚未按账号验证，拒绝收费调用")
            if any(p.age_at(e.date) < 18 for e in p.events) and not cap.children:
                raise ValueError("账号能力未确认支持儿童阶段素材")
            if any(not st.single_subject_confirmed for st in p.stages):
                raise ValueError("请提供主体已确认的单人裁剪照片")
        if f"{p.width}:{p.height}" not in s.capabilities.video_ratios:
            raise ValueError("目标宽高比未在视频能力表声明；首版按原生视频尺寸交付")
        for stage in p.stages:
            if len(stage.photos) + 1 > s.capabilities.image_max_references:
                raise ValueError("原图加阶段锚图超过参考图数量限制")
            for path in stage.photos:
                source = p.asset(path, self.base)
                with Image.open(source) as im:
                    im.verify()
        if p.storyboard_file:
            Storyboard.model_validate_json(p.asset(p.storyboard_file, self.base).read_text())
        if p.music:
            media.duration(p.asset(p.music, self.base))
        for path in p.narration_audio.values():
            media.duration(p.asset(path, self.base))
        for cue in p.sound_cues:
            if media.duration(p.asset(cue.file, self.base)) + .01 < cue.duration_seconds:
                raise ValueError("音效素材短于所需片段")
        self.provider.preflight()

    def run(self) -> dict:
        with project_lock(self.root):
            # Invalidate the prior review BEFORE validation; even missing new assets
            # must not leave an old result looking like this run succeeded.
            self.run_key = None
            self.qc_evidence = []
            atomic_json(self.root / "state.json", {"status": "RUNNING", "project_fingerprint": None})
            try:
                self.preflight()
                self.store.recover_crashes()
                inputs = [self.project.asset(v, self.base) for s in self.project.stages for v in s.photos]
                inputs += [self.project.asset(v, self.base) for v in self.project.narration_audio.values()]
                inputs += [self.project.asset(c.file, self.base) for c in self.project.sound_cues]
                if self.project.storyboard_file:
                    inputs.append(self.project.asset(self.project.storyboard_file, self.base))
                if self.project.music:
                    inputs.append(self.project.asset(self.project.music, self.base))
                self.run_key = digest({"project": self.project.model_dump(mode="json"),
                                       "settings": self.settings.model_dump(mode="json"),
                                       "demo": self.provider.demo, "inputs": [file_hash(x) for x in inputs]})
                atomic_json(self.root / "state.json", {"status": "RUNNING", "project_fingerprint": self.run_key})
                result = self._run()
                atomic_json(self.root / "state.json", {"status": "READY", "project_fingerprint": self.run_key})
                return result
            except Exception as exc:
                atomic_json(self.root / "state.json", {"status": "FAILED", "error_type": type(exc).__name__, "project_fingerprint": self.run_key})
                if (self.root / "result.json").exists():
                    old = json.loads((self.root / "result.json").read_text())
                    old["status"] = "STALE"
                    atomic_json(self.root / "result.json", old)
                raise
            finally:
                atomic_json(self.root / "costs.json", self.store.summary())

    def _run(self) -> dict:
        p, settings = self.project, self.settings
        atomic_json(self.root / "project.json", p.model_dump(mode="json"))
        audio, lengths = {}, {}
        for event in p.events:
            if event.id in p.narration_audio:
                path = p.asset(p.narration_audio[event.id], self.base)
            else:
                spoken = event.narration
                for written, pronunciation in p.pronunciations.items():
                    spoken = spoken.replace(written, pronunciation)
                path = self.file_job("speech", {"text": spoken}, [], ".wav", settings.prices.speech_usd,
                                     lambda dest, text=spoken: self.provider.speech(text, dest))
            audio[event.id], lengths[event.id] = path, media.duration(path)
        anchors, descriptions = {}, {}
        for stage in p.stages:
            originals = [p.asset(v, self.base) for v in stage.photos]
            description = self.json_job("stage_analysis", {"stage": stage.model_dump(mode="json"), "system": prompts.STAGE},
                lambda st=stage, images=originals: self.provider.chat(prompts.STAGE, st.description, images), originals)
            if description.get("ambiguous") is not False or not description.get("description"):
                raise QualityFailed(f"阶段 {stage.id} 的人物证据不足或存在歧义")
            descriptions[stage.id] = description["description"]
            portrait_prompt = (f"人物{p.person_name}，{p.age_at(stage.date)}岁阶段，风格{p.style}。"
                               f"身份以输入原始照片为准；{description['description']}。{stage.description}。"
                               "生成清晰半身中性人像，单人，自然柔光，避免过度修饰与文字。")
            for attempt in range(settings.quality_attempts):
                anchor = self.file_job("portrait", {"prompt": portrait_prompt, "attempt": attempt}, originals, ".png", settings.prices.image_usd,
                                       lambda dest: self.provider.image(portrait_prompt, originals, dest))
                review = self.visual_qc(f"stage:{stage.id}", [anchor], originals, portrait_prompt)
                if all(review[k] == "pass" for k in ("identity", "continuity", "action")):
                    anchors[stage.id] = anchor
                    break
            else:
                raise QualityFailed(f"阶段 {stage.id} 人物资产未通过检查，停止后续批量生成")
        director_input = {"events": [e.model_dump(mode="json") for e in p.events], "stage_descriptions": descriptions,
                          "style": p.style, "durations": settings.capabilities.video_durations,
                          "chapter_max_seconds": p.chapter_max_seconds, "audio_seconds": lengths,
                          "compiled_prompt_max_chars": settings.capabilities.video_prompt_max_chars}
        if p.storyboard_file:
            raw = json.loads(p.asset(p.storyboard_file, self.base).read_text())
        else:
            raw = self.json_job("storyboard", {**director_input, "system": prompts.DIRECTOR},
                                lambda: self.provider.chat(prompts.DIRECTOR, json.dumps(director_input, ensure_ascii=False)))
        board = Storyboard.model_validate(raw).check(p, settings, lengths)
        compiled = {s.id: prompts.compile_video(s, settings.capabilities.video_prompt_max_chars) for s in board.shots}
        atomic_json(self.root / "storyboard.json", board.model_dump(mode="json"))
        self.export_prompts(board, descriptions)
        # Cheap animatic uses verified anchors and measured audio before videos.
        atomic_json(self.root / "animatic.json", {"shots": [
            {"id": s.id, "still": str(anchors[s.stage_id]), "seconds": s.duration_seconds} for s in board.shots],
            "audio": {k: str(v) for k, v in audio.items()}, "status": "STILL_TIMING_PREVIEW"})
        stages = {s.id: s for s in p.stages}
        clips, previous, global_frame = [], None, 0
        last_stage = None
        for shot in board.shots:
            original = [p.asset(v, self.base) for v in stages[shot.stage_id].photos]
            refs = original + [anchors[shot.stage_id]]
            # Do not propagate previous-stage faces across an age transition.
            if last_stage != shot.stage_id:
                previous = None
            for attempt in range(settings.quality_attempts):
                image_prompt = f"风格{p.style}。前面的参考是原图，最后一张是获批阶段人像。保持身份和阶段。{shot.image_prompt}"
                keyframe = self.file_job("keyframe", {"prompt": image_prompt, "attempt": attempt}, refs, ".png", settings.prices.image_usd,
                                         lambda dest: self.provider.image(image_prompt, refs, dest))
                r = self.visual_qc(f"keyframe:{shot.id}", [keyframe], refs, shot.start_state, previous)
                if any(r[k] != "pass" for k in ("identity", "continuity", "action")):
                    continue
                fitted = self.artifacts / (file_hash(keyframe) + f"_{p.width}x{p.height}.png")
                media.fit_image(keyframe, fitted, p.width, p.height)
                video = self.video_job(compiled[shot.id], fitted, shot.duration_seconds, f"{p.width}:{p.height}", attempt)
                frame_dir = self.artifacts / (file_hash(video) + "_frames")
                frames = media.contact_frames(video, frame_dir, p.fps, shot.duration_seconds, settings.ffmpeg_threads)
                if not frames:
                    raise ValueError("视频无法抽取有效帧")
                review = self.visual_qc(f"video:{shot.id}", frames, refs, json.dumps(shot.model_dump(mode="json"), ensure_ascii=False), previous)
                if all(review[k] == "pass" for k in ("identity", "continuity", "action")):
                    clips.append({"shot_id": shot.id, "event_id": shot.event_id, "path": video,
                                  "start_frame": global_frame, "frames": shot.duration_seconds*p.fps})
                    global_frame += shot.duration_seconds*p.fps
                    previous, last_stage = frames[-1], shot.stage_id
                    break
            else:
                raise QualityFailed(f"镜头 {shot.id} 达到候选上限仍未通过检查")
        events, cursor = [], 0
        for event in p.events:
            frames = sum(c["frames"] for c in clips if c["event_id"] == event.id)
            events.append({"id": event.id, "date": event.date.isoformat(), "title": event.title,
                           "start": cursor/p.fps, "duration": frames/p.fps,
                           "narration": event.narration, "audio": audio[event.id], "audio_duration": lengths[event.id]})
            cursor += frames
        cues = []
        by_event = {e["id"]: e for e in events}
        for cue in p.sound_cues:
            event = by_event[cue.event_id]
            if cue.offset_seconds + cue.duration_seconds > event["duration"]:
                raise ValueError("音效时间超出事件区间")
            cues.append({"path": p.asset(cue.file, self.base), "start": event["start"] + cue.offset_seconds,
                         "duration": cue.duration_seconds, "gain_db": cue.gain_db})
        # Pack edit chapters <=30 seconds without changing shot semantics.
        chapters, current = [], {"shot_ids": [], "frames": 0}
        for clip in clips:
            if current["frames"] + clip["frames"] > p.chapter_max_seconds*p.fps:
                chapters.append(current)
                current = {"shot_ids": [], "frames": 0}
            current["shot_ids"].append(clip["shot_id"])
            current["frames"] += clip["frames"]
        if current["shot_ids"]:
            chapters.append(current)
        timeline = {"fps": p.fps, "total_frames": cursor, "shots": clips, "events": events, "chapters": chapters,
                    "camera_precision": "semantic_intent_only", "caption_precision": "frame_based_edit", "sound_cues": cues}
        atomic_json(self.root / "timeline.json", timeline)
        render_key = digest({"timeline": timeline, "media_hashes": [file_hash(c["path"]) for c in clips],
                             "audio_hashes": [file_hash(a) for a in audio.values()], "cue_hashes": [file_hash(c["path"]) for c in cues], "font": p.subtitle_font,
                             "music": file_hash(p.asset(p.music, self.base)) if p.music else None})
        result = media.assemble(clips, events, self.root / "renders" / render_key, width=p.width, height=p.height,
                                fps=p.fps, threads=settings.ffmpeg_threads, music=p.asset(p.music, self.base) if p.music else None,
                                demo=self.provider.demo, font=p.subtitle_font or "Noto Sans CJK SC", cues=cues)
        result.update({"project_fingerprint": self.run_key, "qc_evidence_sha256": file_hash(self.root / "qc-evidence.json"),
                       "status": "DEMO_ONLY" if self.provider.demo else "REVIEW_REQUIRED",
                       "demo": self.provider.demo, "sha256": file_hash(Path(result["path"])),
                       "identity_certified": False, "human_review_required": not self.provider.demo,
                       "qc_evidence_file": str(self.root / "qc-evidence.json"),
                       "costs": self.store.summary()})
        atomic_json(self.root / "result.json", result)
        return result

    def export_prompts(self, board: Storyboard, descriptions: dict):
        lines = ["# 人物回忆视频导演提示词", "", f"视觉风格：{self.project.style}。逐秒运镜是生成意图，字幕和切点由后期执行。", ""]
        for stage, text in descriptions.items():
            lines += [f"## 阶段 {stage}", "", text, ""]
        events = {e.id: e for e in self.project.events}
        for s in board.shots:
            event = events[s.event_id]
            lines += [f"## {s.id} · {s.duration_seconds}秒", "", f"事实日期：{event.date.isoformat()}；事件：{event.title}", f"旁白原文：{event.narration}",
                      f"场景事实：{event.scene}", f"叙事用途：{s.purpose}",
                      f"起始状态：{s.start_state}", f"结束状态：{s.end_state}", "", "生图提示词：", s.image_prompt,
                      "", "实际提交的视频提示词：", prompts.compile_video(s, self.settings.capabilities.video_prompt_max_chars), "", f"声音设计意图（不代表已合成音效）：{s.sound}", ""]
            lines += [f"- 第{b.second}—{b.second+1}秒：动作 {b.action}；运镜 {b.camera}" for b in s.beats]
            lines += [""]
        (self.root / "prompts.md").write_text("\n".join(lines), encoding="utf-8")
