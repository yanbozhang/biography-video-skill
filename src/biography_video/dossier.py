"""Preproduction facts and stage-photo evidence, independent of provider APIs."""
from __future__ import annotations

import calendar
from datetime import date
from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import Field, model_validator

from .models import Identifier, Model
from .store import digest, file_hash


class EvidenceDate(Model):
    value: str = Field(pattern=r"^\d{4}(-\d{2}){0,2}$")
    precision: Literal["year", "month", "day"]

    @model_validator(mode="after")
    def calendar_date(self):
        parts = list(map(int, self.value.split("-")))
        if len(parts) != {"year": 1, "month": 2, "day": 3}[self.precision]:
            raise ValueError("日期与精度不一致；未知月日不能补成1月1日")
        date(*(parts + [1] * (3 - len(parts))))
        return self

    def bounds(self):
        parts = list(map(int, self.value.split("-")))
        lower = date(*(parts + [1] * (3 - len(parts))))
        if len(parts) == 1:
            upper = date(parts[0], 12, 31)
        elif len(parts) == 2:
            upper = date(parts[0], parts[1], calendar.monthrange(*parts)[1])
        else:
            upper = lower
        return lower, upper


class Source(Model):
    id: Identifier
    title: str = Field(min_length=1)
    url: str = Field(pattern=r"^https?://[^\s]+$")


class Fact(Model):
    id: Identifier
    date: EvidenceDate
    text: str = Field(min_length=1)
    turning_point: str = Field(min_length=1)
    source_ids: list[Identifier] = Field(min_length=1)


class ReferencePhoto(Model):
    id: Identifier
    file: str
    source_id: Identifier
    source_image_url: str = Field(pattern=r"^https?://[^\s]+$")
    captured: EvidenceDate | None = None
    date_basis: str = Field(min_length=1)
    credit: str = Field(min_length=1)
    usage: Literal["reference_only", "licensed_for_film", "user_owned"] = "reference_only"
    subject_description: str = Field(min_length=1)
    # x0,y0,x1,y1 in original, EXIF-oriented pixel coordinates.
    crop: tuple[int, int, int, int] | None = None


class VisualStage(Model):
    id: Identifier
    label: str = Field(min_length=1)
    description: str = Field(min_length=1)
    photo_ids: list[Identifier] = Field(default_factory=list)
    evidence: Literal["stage_photo", "inferred", "symbolic"]
    limitation: str = ""


class Dossier(Model):
    schema_version: Literal["1"] = "1"
    person_name: str = Field(min_length=1)
    biography: str = Field(min_length=100)
    date_convention: str = Field(min_length=1)
    usage_basis: Literal["public_biography_reference", "licensed", "user_owned"]
    sources: list[Source] = Field(min_length=1)
    facts: list[Fact] = Field(min_length=1)
    photos: list[ReferencePhoto] = Field(min_length=1)
    stages: list[VisualStage] = Field(min_length=1)

    @model_validator(mode="after")
    def references(self):
        for rows in (self.sources, self.facts, self.photos, self.stages):
            if len({r.id for r in rows}) != len(rows):
                raise ValueError("输入包ID重复")
        sources = {r.id for r in self.sources}
        photos = {r.id: r for r in self.photos}
        for fact in self.facts:
            if set(fact.source_ids) - sources:
                raise ValueError("事实引用不存在的来源")
        for photo in self.photos:
            if photo.source_id not in sources:
                raise ValueError("照片引用不存在的来源")
        for stage in self.stages:
            if set(stage.photo_ids) - photos.keys():
                raise ValueError("阶段引用不存在的照片")
            if stage.evidence == "stage_photo":
                if not stage.photo_ids or not any(photos[p].captured for p in stage.photo_ids):
                    raise ValueError("真实阶段造型需要至少一张有拍摄时期依据的照片")
            elif not stage.limitation:
                raise ValueError("推演或象征画面需要说明素材缺口")
        return self


def local_file(base: Path, value: str) -> Path:
    path = (base / value).resolve()
    if not path.is_relative_to(base.resolve()) or not path.is_file():
        raise ValueError("输入文件须存在且位于输入包内")
    return path


def prepare(path: Path) -> dict:
    dossier = Dossier.model_validate_json(path.read_text(encoding="utf-8"))
    hashes = {}
    for photo in dossier.photos:
        asset = local_file(path.parent, photo.file)
        with Image.open(asset) as im:
            im.load()
            from PIL import ImageOps
            width, height = ImageOps.exif_transpose(im).size
            if photo.crop:
                x0, y0, x1, y1 = photo.crop
                if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
                    raise ValueError("照片裁剪超出原图范围")
        hashes[photo.id] = file_hash(asset)
    fingerprint = digest({"dossier": dossier.model_dump(mode="json"), "photos": hashes})
    return {"status": "PREPRODUCTION_READY", "fingerprint": fingerprint,
            "photo_sha256": hashes, "stages": len(dossier.stages), "facts": len(dossier.facts),
            "limitations": [s.limitation for s in dossier.stages if s.limitation],
            "note": "仅证明资料结构与文件可读；来源事实、许可、人物及日期仍须对照检查。公众传记用途不等于已获肖像或新闻图片转载授权。"}
