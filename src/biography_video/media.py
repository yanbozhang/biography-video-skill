from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path

from PIL import Image, ImageOps


def command(args: list[str]):
    if Path(args[0]).name == "ffmpeg":
        args = args[:1] + ["-filter_threads", "2", "-filter_complex_threads", "2"] + args[1:]
    result = subprocess.run(args, capture_output=True, text=True, timeout=600)
    if result.returncode:
        # FFmpeg errors can include source paths. Never log provider response or URLs.
        raise RuntimeError(f"媒体命令失败: {Path(args[0]).name}，退出码 {result.returncode}")
    return result.stdout


def probe(path: Path) -> dict:
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f"媒体文件为空或不存在: {path.name}")
    return json.loads(command(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)]))


def duration(path: Path) -> float:
    result = float(probe(path)["format"]["duration"])
    if not math.isfinite(result) or result <= 0:
        raise ValueError("媒体时长无效")
    return result


def video_duration(path: Path) -> float:
    streams = [s for s in probe(path)["streams"] if s["codec_type"] == "video"]
    if not streams:
        raise ValueError("素材没有视频流")
    stream = streams[0]
    try:
        length = float(stream["duration"])
    except (KeyError, ValueError):
        from fractions import Fraction
        try:
            length = int(stream["nb_frames"]) / float(Fraction(stream["avg_frame_rate"]))
        except (KeyError, ValueError, ZeroDivisionError):
            raise ValueError("无法核实视频流时长；不以音轨时长代替") from None
    if not math.isfinite(length) or length <= 0:
        raise ValueError("视频流时长无效")
    return length


def decode_check(path: Path, threads: int = 2):
    command(["ffmpeg", "-v", "error", "-xerror", "-threads", str(threads), "-i", str(path), "-f", "null", "-"])


def fit_image(source: Path, dest: Path, width: int, height: int):
    with Image.open(source) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        # Letterbox, never silently crop a face or historical photo.
        ImageOps.pad(im, (width, height), color=(16, 16, 16), method=Image.Resampling.LANCZOS).save(dest, "PNG")


def contact_frames(video: Path, dest: Path, fps: int, seconds: int, threads: int) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    # Two samples per second and actual boundary frames; not exhaustive proof.
    command(["ffmpeg", "-v", "error", "-y", "-threads", str(threads), "-i", str(video),
             "-vf", "fps=2,scale=640:-2", "-frames:v", str(seconds * 2), str(dest / "%04d.jpg")])
    first, last = dest / "first.jpg", dest / "last.jpg"
    command(["ffmpeg", "-v", "error", "-y", "-threads", str(threads), "-i", str(video),
             "-vf", "scale=640:-2", "-frames:v", "1", str(first)])
    command(["ffmpeg", "-v", "error", "-y", "-threads", str(threads), "-ss", str(max(0, seconds - 1/fps)),
             "-i", str(video), "-vf", "scale=640:-2", "-frames:v", "1", str(last)])
    if not first.is_file() or not last.is_file():
        raise ValueError("无法提取镜头边界帧")
    return [first] + sorted(dest.glob("[0-9]*.jpg")) + [last]


def srt_time(seconds: float) -> str:
    ms = round(seconds * 1000)
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def split_text(text: str, limit=20) -> list[str]:
    # Sentence-level display; this is NOT ASR/forced word alignment.
    import re
    phrases = [p for p in re.split(r"(?<=[。！？；.!?;])", text) if p.strip()]
    return [p[i:i+limit] for p in phrases for i in range(0, len(p), limit)]


def write_subtitles(events: list[dict], dest: Path):
    rows = []
    for event in events:
        chunks = split_text(event["narration"])
        total = sum(len(c) for c in chunks)
        cursor = event["start"]
        for chunk in chunks:
            end = cursor + event["audio_duration"] * len(chunk) / total
            rows.append(f"{len(rows)+1}\n{srt_time(cursor)} --> {srt_time(end)}\n{chunk}\n")
            cursor = end
    dest.write_text("\n".join(rows), encoding="utf-8")


def ass_escape(text: str) -> str:
    return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝").replace("\n", " ")


def ass_time(t: float) -> str:
    n = round(t * 100)
    h, n = divmod(n, 360000)
    m, n = divmod(n, 6000)
    s, n = divmod(n, 100)
    return f"{h}:{m:02}:{s:02}.{n:02}"


def write_ass(events: list[dict], dest: Path, width: int, height: int, demo: bool, font: str):
    size = max(18, round(height * .043))
    margin = round(height * .08)
    lines = [f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Narration,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,{margin},{margin},{margin},1
Style: Date,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,0,0,0,0,100,100,0,0,1,2,1,7,{margin},{margin},{margin},1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"""]
    for event in events:
        start, end = event["start"], event["start"] + event["duration"]
        label = event["date"] + " · " + event["title"]
        if demo:
            label = "DEMO / 合成演示 · " + label
        lines.append(f"Dialogue: 1,{ass_time(start)},{ass_time(min(end,start+4))},Date,,0,0,0,,{ass_escape(label)}")
        chunks = split_text(event["narration"])
        total = sum(len(c) for c in chunks)
        cursor = start
        for c in chunks:
            stop = cursor + event["audio_duration"] * len(c) / total
            lines.append(f"Dialogue: 0,{ass_time(cursor)},{ass_time(stop)},Narration,,0,0,0,,{ass_escape(c)}")
            cursor = stop
    dest.write_text("\n".join(lines)+"\n", encoding="utf-8")


def assemble(shots: list[dict], events: list[dict], dest: Path, *, width: int, height: int,
             fps: int, threads: int, music: Path | None, demo: bool, font: str, cues: list[dict] | None = None) -> dict:
    dest.mkdir(parents=True, exist_ok=True)
    clips = []
    for i, shot in enumerate(shots):
        clip = dest / f"clip_{i:04}.mp4"
        frames = shot["frames"]
        command(["ffmpeg", "-v", "error", "-y", "-threads", str(threads), "-i", str(shot["path"]),
                 "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps}",
                 "-frames:v", str(frames), "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                 "-pix_fmt", "yuv420p", "-threads", str(threads), str(clip)])
        clips.append(clip)
    # Generated names only; no user paths in concat grammar.
    (dest / "concat.txt").write_text("\n".join(f"file '{p.name}'" for p in clips))
    command(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "1", "-i", str(dest / "concat.txt"),
             "-c", "copy", str(dest / "picture.mp4")])
    total_frames = sum(s["frames"] for s in shots)
    total_seconds = total_frames / fps
    args = ["ffmpeg", "-v", "error", "-y", "-filter_complex_threads", str(threads)]
    for event in events:
        args += ["-i", str(event["audio"])]
    if music:
        args += ["-stream_loop", "-1", "-i", str(music)]
    cues = cues or []
    cue_start = len(events) + int(music is not None)
    for cue in cues:
        args += ["-i", str(cue["path"])]
    filters = []
    for i, event in enumerate(events):
        delay = round(event["start"] * 1000)
        filters.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,adelay={delay}:all=1[a{i}]")
    streams = "".join(f"[a{i}]" for i in range(len(events)))
    filters.append(f"{streams}amix=inputs={len(events)}:normalize=0,apad,atrim=duration={total_seconds}[voice]")
    if music:
        idx = len(events)
        filters += ["[voice]asplit=2[vo][sc]", f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,volume=0.12,atrim=duration={total_seconds}[music]",
                    "[music][sc]sidechaincompress=threshold=0.02:ratio=8:attack=20:release=400[ducked]",
                    "[vo][ducked]amix=inputs=2:normalize=0[mix]"]
        mix = "mix"
    else:
        mix = "voice"
    if cues:
        for i, cue in enumerate(cues):
            gain = 10 ** (cue["gain_db"] / 20)
            delay = round(cue["start"] * 1000)
            filters.append(f"[{cue_start+i}:a]aresample=48000,aformat=channel_layouts=stereo,atrim=duration={cue['duration']},volume={gain},adelay={delay}:all=1[cue{i}]")
        cue_streams = "".join(f"[cue{i}]" for i in range(len(cues)))
        filters.append(f"[{mix}]{cue_streams}amix=inputs={len(cues)+1}:normalize=0,atrim=duration={total_seconds}[withfx]")
        mix = "withfx"
    filters.append(f"[{mix}]loudnorm=I=-16:TP=-1:LRA=11,aresample=48000[aout]")
    command(args + ["-filter_complex", ";".join(filters), "-map", "[aout]", "-ac", "2", "-t", str(total_seconds), str(dest / "mix.wav")])
    write_subtitles(events, dest / "subtitles.srt")
    write_ass(events, dest / "subtitles.ass", width, height, demo, font)
    # Run from output directory; ASS filter uses a constant filename, no path interpolation.
    output = dest / "film.mp4"
    cmd = ["ffmpeg", "-filter_threads", "2", "-filter_complex_threads", "2", "-v", "error", "-y", "-threads", str(threads), "-i", "picture.mp4", "-i", "mix.wav",
           "-vf", "ass=subtitles.ass", "-map", "0:v", "-map", "1:a", "-frames:v", str(total_frames),
           "-c:v", "libx264", "-crf", "20", "-preset", "fast", "-threads", str(threads), "-c:a", "aac",
           "-ar", "48000", "-movflags", "+faststart", "film.mp4"]
    r = subprocess.run(cmd, cwd=dest, capture_output=True, timeout=600)
    if r.returncode:
        raise RuntimeError("字幕烧录或封装失败，请确认FFmpeg包含libass")
    p = probe(output)
    stream = next(s for s in p["streams"] if s["codec_type"] == "video")
    if int(stream.get("nb_frames", -1)) != total_frames:
        raise ValueError("成片总帧数与时间线不一致")
    if (int(stream["width"]), int(stream["height"])) != (width, height):
        raise ValueError("成片尺寸错误")
    decode_check(output, threads)
    return {"path": str(output), "frames": total_frames, "seconds": total_seconds,
            "width": width, "height": height, "decode_passed": True,
            "subtitle_alignment": "estimated_sentence_timing_not_word_alignment",
            "audio_normalization": "single_pass_loudnorm_target_-16LUFS_not_measured_certification"}
