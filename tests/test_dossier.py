import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from biography_video.dossier import Dossier, EvidenceDate, prepare
from biography_video.studio import edit_film, inspect_export
from biography_video.media import command


class DossierTests(unittest.TestCase):
    def setUp(self):
        parent = os.environ.get("BIOGRAPHY_TEST_TMP")
        if parent:
            Path(parent).mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        Image.new("RGB", (32, 32)).save(self.root / "photo.png")
        self.raw = dict(person_name="公开人物", biography="有来源的人物生平与转折。" * 20,
                        date_convention="事件发生地当地日期", usage_basis="public_biography_reference",
                        sources=[dict(id="news", title="新闻图注", url="https://example.com/photo")],
                        facts=[dict(id="career", date=dict(value="2000", precision="year"), text="职业转折",
                                    turning_point="开始职业生涯", source_ids=["news"])],
                        photos=[dict(id="early", file="photo.png", source_id="news",
                                     source_image_url="https://example.com/a.png", captured=dict(value="2000", precision="year"),
                                     date_basis="图注明确年份", credit="摄影者", subject_description="已核对的单人主体")],
                        stages=[dict(id="early", label="早期", description="短发", photo_ids=["early"], evidence="stage_photo")])
        self.path = self.root / "dossier.json"

    def write(self):
        self.path.write_text(json.dumps(self.raw, ensure_ascii=False))

    def test_partial_date_is_preserved_and_invalid_calendar_rejected(self):
        self.assertEqual(EvidenceDate(value="2000", precision="year").value, "2000")
        for value, precision in [("2000-01-01", "year"), ("2001-02-29", "day"), ("2000-13", "month")]:
            with self.assertRaises(ValueError):
                EvidenceDate(value=value, precision=precision)

    def test_missing_stage_photo_cannot_pass_as_original(self):
        self.raw["stages"][0]["photo_ids"] = []
        with self.assertRaises(ValueError):
            Dossier.model_validate(self.raw)
        self.raw["stages"][0].update(evidence="symbolic", limitation="未取得此阶段原照；仅拍空场景")
        self.assertEqual(Dossier.model_validate(self.raw).stages[0].photo_ids, [])

    def test_undated_headshot_is_not_a_dated_stage_photo(self):
        self.raw["photos"][0]["captured"] = None
        with self.assertRaises(ValueError):
            Dossier.model_validate(self.raw)

    def test_unknown_sources_and_invalid_crop_are_rejected(self):
        wrong = copy.deepcopy(self.raw)
        wrong["facts"][0]["source_ids"] = ["missing"]
        with self.assertRaises(ValueError):
            Dossier.model_validate(wrong)
        self.raw["photos"][0]["crop"] = [0, 0, 33, 32]
        self.write()
        with self.assertRaises(ValueError):
            prepare(self.path)

    def test_image_content_changes_invalidate_preproduction(self):
        self.write()
        first = prepare(self.path)
        Image.new("RGB", (32, 32), "blue").save(self.root / "photo.png")
        self.assertNotEqual(first["fingerprint"], prepare(self.path)["fingerprint"])

    def test_browser_export_is_review_required_and_rejects_stale_dossier(self):
        self.write()
        self.root.joinpath("prompt.txt").write_text("提交的真实提示词")
        self.root.joinpath("observation.txt").write_text("可见页面生成完成；测试记录，不代表真实模型")
        record = dict(dossier="dossier.json", preproduction_fingerprint=prepare(self.path)["fingerprint"],
                      model="test-only", kind="image", asset="photo.png", prompt_file="prompt.txt",
                      observation_file="observation.txt", reference_files=["photo.png"], review_notes="待检查")
        export = self.root / "export.json"
        export.write_text(json.dumps(record))
        result = inspect_export(export)
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["workflow"], "browser_export")
        self.raw["biography"] += "补充新事实。"
        self.write()
        with self.assertRaisesRegex(ValueError, "前期资料已改变"):
            inspect_export(export)

    def test_path_escape_is_rejected(self):
        self.raw["photos"][0]["file"] = "../photo.png"
        self.write()
        with self.assertRaises(ValueError):
            prepare(self.path)

    def export_video(self):
        self.write()
        self.root.joinpath("prompt.txt").write_text("明确标注的媒体管道测试，不是真实生成结果")
        self.root.joinpath("observation.txt").write_text("合成测试夹具")
        command(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=320x240:r=24:d=1",
                 "-c:v", "libx264", "-threads", "1", str(self.root / "clip.mp4")])
        command(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
                 str(self.root / "voice.wav")])
        record = dict(dossier="dossier.json", preproduction_fingerprint=prepare(self.path)["fingerprint"],
                      model="synthetic-test-only", kind="video", asset="clip.mp4", prompt_file="prompt.txt",
                      observation_file="observation.txt", reference_files=["photo.png"], review_notes="仅测试文件管道")
        self.root.joinpath("export.json").write_text(json.dumps(record))
        section = dict(export_record="export.json", seconds=1, date_label="2000", title="测试",
                       narration="测试字幕", narration_audio="voice.wav")
        return section

    def test_edit_pipeline_measures_voice_and_preserves_partial_date(self):
        section = self.export_video()
        path = self.root / "timeline.json"
        path.write_text(json.dumps(dict(sections=[section], width=320, height=240)))
        result = edit_film(path, self.root / "edit")
        self.assertEqual(result["frames"], 24)
        self.assertTrue(result["decode_passed"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertIn("2000 · 测试", self.root.joinpath("edit/subtitles.ass").read_text())
        section["seconds"] = 2
        path.write_text(json.dumps(dict(sections=[section], width=320, height=240)))
        with self.assertRaisesRegex(ValueError, "实际视频比剪辑区间短"):
            edit_film(path, self.root / "invalid")

    def test_native_audio_must_exist_if_requested(self):
        section = self.export_video()
        section["keep_generated_audio"] = True
        path = self.root / "timeline.json"
        path.write_text(json.dumps(dict(sections=[section])))
        with self.assertRaisesRegex(ValueError, "音轨不存在"):
            edit_film(path, self.root / "invalid")
