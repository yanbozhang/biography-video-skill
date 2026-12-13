from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageDraw

from .models import Project, Settings, Storyboard
from .providers import APIProvider, DemoProvider
from .runner import Runner, project_lock
from .store import Store, atomic_json, file_hash


def output(data):
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def load(path: Path, cls):
    return cls.model_validate_json(path.read_text(encoding="utf-8"))


def demo_input(root: Path, style: str) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    events, stages = [], []
    for i, (day, title, age, color) in enumerate([
        ("1986-09-01", "入学", 6, (72, 107, 154)),
        ("2002-07-01", "离乡工作", 22, (96, 142, 128)),
        ("2020-04-18", "翻开相册", 40, (161, 117, 85)),
    ]):
        image = Image.new("RGB", (640, 360), color)
        draw = ImageDraw.Draw(image)
        r = 53 if style == "chibi" else 35
        draw.ellipse((320-r, 70-r, 320+r, 70+r), fill=(224, 186, 150))
        draw.rectangle((278, 122, 362, 300), fill=(36, 45, 67))
        draw.text((18, 325), f"SYNTHETIC DEMO | AGE {age} | {style.upper()}", fill="white")
        photo = root / f"stage_{i}.png"
        image.save(photo)
        stages.append({"id": f"stage_{i}", "date": day, "photos": [photo.name],
                       "description": f"明确标注的几何合成人物，演示{age}岁阶段", "single_subject_confirmed": True})
        events.append({"id": f"event_{i}", "date": day, "stage_id": f"stage_{i}", "title": title,
                       "narration": f"这是{title}章节的合成流程演示，不是真人人像或语音。", "scene": "简洁背景，几何演示人物"})
    project = Project(id="synthetic_demo", title="合成流程演示", person_name="虚构演示人物", birth_date="1980-04-18",
                      style=style, stages=stages, events=events, width=640, height=360, budget_usd=Decimal("10"))
    settings = Settings(capabilities={"video_ratios": ["640:360"], "video_durations": [5, 10]}, quality_attempts=1)
    project_path, config_path = root / "project.json", root / "settings.json"
    atomic_json(project_path, project.model_dump(mode="json"))
    atomic_json(config_path, settings.model_dump(mode="json"))
    return project_path, config_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="人物照片与年月日事件生成视频；真实接口需显式允许费用")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "resume", "validate", "estimate"):
        p = sub.add_parser(name)
        p.add_argument("project", type=Path)
        p.add_argument("--settings", type=Path, required=True)
        p.add_argument("--out", type=Path, default=Path(".runs/current"))
        p.add_argument("--allow-paid", action="store_true")
    p = sub.add_parser("demo")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--style", choices=["realistic", "chibi"], default="realistic")
    p = sub.add_parser("schema")
    p.add_argument("kind", choices=["project", "settings", "storyboard", "dossier", "studio-export", "edit-timeline"])
    for name in ("prepare", "inspect-export"):
        p = sub.add_parser(name)
        p.add_argument("input", type=Path)
        p.add_argument("--report", type=Path)
    p = sub.add_parser("edit")
    p.add_argument("timeline", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("status")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("reconcile")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--fingerprint", required=True)
    p.add_argument("--remote-id", required=True)
    p.add_argument("--confirmed-existing-video-task", action="store_true", required=True)
    p = sub.add_parser("approve")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--reviewer", required=True)
    p.add_argument("--note", required=True)
    p.add_argument("--confirm-identity-and-facts", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        from .dossier import Dossier, prepare
        from .studio import EditTimeline, StudioExport, edit_film, inspect_export
        if args.command == "schema":
            output({"project": Project, "settings": Settings, "storyboard": Storyboard,
                    "dossier": Dossier, "studio-export": StudioExport,
                    "edit-timeline": EditTimeline}[args.kind].model_json_schema())
            return 0
        if args.command == "edit":
            root = args.out.resolve()
            # Each edit gets its own directory: an interrupted attempt cannot leave
            # an old result.json looking like approval of a new film.
            if root.exists() and any(root.iterdir()):
                raise ValueError("剪辑输出目录须为空，避免覆盖已审阅成片")
            with project_lock(root):
                output(edit_film(args.timeline.resolve(), root))
            return 0
        if args.command in {"prepare", "inspect-export"}:
            result = (prepare if args.command == "prepare" else inspect_export)(args.input.resolve())
            if args.report:
                if args.report.resolve() == args.input.resolve():
                    raise ValueError("报告不能覆盖输入文件")
                atomic_json(args.report, result)
            output(result)
            return 0
        if args.command in {"status", "reconcile", "approve"}:
            root = args.out.resolve()
            project = load(root / "project.json", Project)
            with project_lock(root):
                if args.command == "approve":
                    result = json.loads((root / "result.json").read_text())
                    state = json.loads((root / "state.json").read_text())
                    if state.get("status") != "READY" or state.get("project_fingerprint") != result.get("project_fingerprint"):
                        raise ValueError("当前工程尚未就绪或已变化，不能审核旧成片")
                    if file_hash(root / "qc-evidence.json") != result.get("qc_evidence_sha256"):
                        raise ValueError("质检证据已变化")
                    if result["demo"] or result["status"] != "REVIEW_REQUIRED":
                        raise ValueError("只能审核真实接口生成且待审核的结果，演示不能转为正式交付")
                    if file_hash(Path(result["path"])) != result["sha256"]:
                        raise ValueError("成片已变化，原质检证据失效")
                    if not args.reviewer.strip() or not args.note.strip():
                        raise ValueError("需记录实际审核人和意见")
                    result.update(status="DELIVERED", human_review_required=False,
                                  human_review={"reviewer": args.reviewer, "note": args.note,
                                                "at": datetime.now(timezone.utc).isoformat(), "sha256": result["sha256"]})
                    atomic_json(root / "result.json", result)
                    output(result)
                    return 0
                store = Store(root / "jobs.sqlite", project.budget_usd)
                try:
                    if args.command == "reconcile":
                        row = store.get(args.fingerprint)
                        if not row or row["name"] != "video" or row["status"] not in {"UNKNOWN", "SUBMITTING"}:
                            raise ValueError("只可恢复提交状态未知的视频任务")
                        if row["status"] == "SUBMITTING":
                            store.transition(args.fingerprint, "UNKNOWN", error="operator_reconciliation")
                        store.transition(args.fingerprint, "PENDING", remote_id=args.remote_id)
                    output({"summary": store.summary(), "jobs": [dict(r) for r in store.db.execute(
                        "SELECT fingerprint,name,status,remote_id,error,updated FROM jobs ORDER BY updated")]})
                finally:
                    store.close()
            return 0
        if args.command == "demo":
            root = args.out.resolve()
            project_path, config_path = demo_input(root / "input", args.style)
            project, settings = load(project_path, Project), load(config_path, Settings)
            provider = DemoProvider(settings, root / "demo-provider")
        else:
            project_path, config_path, root = args.project.resolve(), args.settings.resolve(), args.out.resolve()
            project, settings = load(project_path, Project), load(config_path, Settings)
            if args.command == "validate":
                # Local validation never accesses model endpoints or requires secrets.
                for stage in project.stages:
                    for photo in stage.photos:
                        project.asset(photo, project_path.parent)
                output({"status": "INPUT_VALID", "events": len(project.events), "stages": len(project.stages),
                        "capability_account_verified": settings.capabilities.verified})
                return 0
            if args.command == "estimate":
                # No duration guarantee without TTS: show cost units instead of invented total.
                output({"status": "ESTIMATE_ONLY", "budget_usd": str(project.budget_usd),
                        "prices": settings.prices.model_dump(mode="json"),
                        "formula": "chat_requests*chat + images*image + TTS_requests*speech + generated_seconds*video_second",
                        "note": "尚无实测旁白与镜头计划，不提供伪精确总费用；价格是用户配置的单次上界"})
                return 0
            if not args.allow_paid:
                raise ValueError("真实模型请求需要 --allow-paid；可先用 validate、estimate 或 demo")
            provider = APIProvider(settings)
        runner = Runner(project, settings, provider, root, project_path.parent)
        try:
            output(runner.run())
        finally:
            runner.close()
        return 0
    except Exception as exc:
        # Do not emit stack traces, response bodies, headers or signed download URLs.
        safe_types = (ValueError, RuntimeError, TimeoutError, FileNotFoundError)
        message = str(exc) if isinstance(exc, safe_types) else "执行失败；未输出可能包含敏感数据的异常内容"
        # Pydantic validation errors may echo user inputs. Report field locations only.
        from pydantic import ValidationError
        if isinstance(exc, ValidationError):
            message = "输入验证失败: " + ", ".join(".".join(map(str, e["loc"])) for e in exc.errors())
        output({"status": "FAILED", "error_type": type(exc).__name__, "message": message})
        return 1


if __name__ == "__main__":
    sys.exit(main())
