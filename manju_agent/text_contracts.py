"""Provenance-bound text evidence, optional OCR, and safe flat composition.

OCR is an injected local evidence channel, never a downloaded detector or a
blanket watermark check. Unknown words alone do not prove a spelling error.
"""
from pathlib import Path
from typing import Literal
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .util import file_hash, digest, write_json
from .diagnostics import fail
from .media import artifact


class TextRequirement(BaseModel):
    model_config=ConfigDict(extra="forbid")
    text_id: str = Field(min_length=1,max_length=64)
    kind: Literal["exact","story_free","forbidden_metadata","undetermined"]
    target: str | None = Field(default=None,max_length=2000)
    provenance: dict = Field(default_factory=dict)
    region: list[float] | None = Field(default=None,min_length=4,max_length=4)
    geometry: Literal["program_overlay","axis_aligned_verified","unknown"] = "unknown"
    source_sha256: str | None = None
    required: bool = True

    @model_validator(mode="after")
    def validate_target(self):
        if self.kind=="exact" and (not self.target or not self.provenance.get("source") or not self.provenance.get("source_sha256")):
            raise ValueError("精确文字必须有目标字符串及输入来源摘要")
        if self.kind=="exact":
            import re
            if not re.fullmatch(r"[a-fA-F0-9]{64}",str(self.provenance["source_sha256"])):
                raise ValueError("精确文字输入来源需要真实SHA256")
            if self.provenance["source"]=="user_input" and self.provenance["source_sha256"]!=digest(self.target):
                raise ValueError("用户精确目标字符串与其来源摘要不符")
        if self.region and (not all(0<=v<=1 for v in self.region) or self.region[2]<=self.region[0] or self.region[3]<=self.region[1]):
            raise ValueError("文字区域无效")
        return self


class TextEvidence(BaseModel):
    model_config=ConfigDict(extra="forbid")
    text_id: str
    status: Literal["pass","fail","undetermined"]
    observed: str | None = None
    evidence: str = Field(min_length=1,max_length=1000)
    frame_indices: list[int] = Field(min_length=1,max_length=64)
    region: list[float] | None = Field(default=None,min_length=4,max_length=4)


def validate_evidence(verdict, requirements, frame_count):
    expected={r["text_id"]:TextRequirement.model_validate(r) for r in requirements}
    observed={r.text_id:r for r in verdict.text_evidence}
    if len(observed)!=len(verdict.text_evidence) or set(observed)!=set(expected):
        duplicates=sorted(key for key in observed if sum(r.text_id==key for r in verdict.text_evidence)>1)
        missing=sorted(set(expected)-set(observed));unexpected=sorted(set(observed)-set(expected))
        fail("text_evidence_missing","文字检查记录存在缺项、重复或未指定条目，需要按原要求补查，尚不能据此判定画面文字错误",category="review_inconclusive",
             objects=sorted(set(missing+unexpected+duplicates)),evidence={"expected":list(expected),"observed":[r.text_id for r in verdict.text_evidence],
                                                                       "missing":missing,"unexpected":unexpected,"duplicates":duplicates})
    for key, req in expected.items():
        item=observed[key]
        if any(i<0 or i>=frame_count for i in item.frame_indices):fail("text_frame_invalid","文字证据引用了未输入的帧",category="review_inconclusive")
        if item.status=="pass" and (req.kind=="undetermined" or not item.region or (req.kind=="exact" and item.observed!=req.target)):
            fail("text_pass_without_evidence","不可确定文字或没有正确字符串/区域不能宣称通过",category="review_inconclusive")
        if verdict.decision=="pass" and req.required and item.status!="pass":
            fail("text_required_undetermined","必需文字证据尚未通过，不能正式采用",category="review_inconclusive")
    return [r.model_dump() for r in verdict.text_evidence]


def assess(requirement, path, *, ocr=None, threshold=.9):
    req=TextRequirement.model_validate(requirement)
    report={"text_id":req.text_id,"kind":req.kind,"source_sha256":file_hash(Path(path)),"provenance":req.provenance,
            "status":"undetermined","scope":"specified_region_only","reason":"OCR未配置或没有可靠区域"}
    if req.kind=="undetermined" or not ocr or req.region is None:return report
    if req.geometry=="unknown" or req.source_sha256 and req.source_sha256!=report["source_sha256"]:
        return {**report,"reason":"区域几何或来源不可靠"}
    observation=ocr(Path(path),req.region)
    report["observation"]=observation
    if not isinstance(observation,dict) or not isinstance(observation.get("confidence"),(int,float)) or observation["confidence"]<threshold:
        return {**report,"reason":"OCR低置信度"}
    text=observation.get("text")
    if not isinstance(text,str):return report
    if req.kind=="exact":report.update(status="pass" if text==req.target else "fail",reason="与有来源的精确目标比较")
    elif req.kind=="forbidden_metadata":
        # A user/story may legitimately mention field words. This is only an
        # explicitly configured forbidden phrase in this particular region.
        if not req.target:return report
        report.update(status="fail" if req.target in text else "pass",reason="区域内明确禁止的元数据")
    else:report.update(reason="剧情自由文字需要语义证据；陌生词不等于错字")
    return report


def composite_result(result, requirements, directory, font_file):
    exact=[TextRequirement.model_validate(r) for r in requirements if r.get("kind")=="exact"]
    if not exact:return result
    source=Path(result["path"]);source_sha=file_hash(source)
    if not font_file or not Path(font_file).is_file():fail("text_font_missing","精确文字合成缺少现有字体文件，未下载字体")
    with Image.open(source) as image:
        output=image.convert("RGB");draw=ImageDraw.Draw(output);w,h=output.size
        records=[]
        for req in exact:
            if not req.region or req.geometry=="unknown" or (req.geometry=="axis_aligned_verified" and req.source_sha256!=source_sha):
                fail("text_region_unverified","屏幕文字区域未定位或存在透视/遮挡，不能盲贴文字",category="review_inconclusive",objects=[req.text_id])
            box=tuple(round(v*(w if i%2==0 else h)) for i,v in enumerate(req.region))
            font=ImageFont.truetype(str(font_file),size=max(12,round((box[3]-box[1])*.45)))
            bounds=draw.textbbox((0,0),req.target,font=font)
            if bounds[2]-bounds[0]>box[2]-box[0] or bounds[3]-bounds[1]>box[3]-box[1]:
                fail("text_region_capacity","精确文字超出已验证区域，需调整排版",objects=[req.text_id])
            draw.rectangle(box,fill=(22,22,22));draw.text((box[0]+2,box[1]-bounds[1]+2),req.target,font=font,fill="white")
            records.append({"requirement":req.model_dump(),"source_sha256":source_sha,"box_pixels":box,"geometry":req.geometry,
                            "font":artifact(Path(font_file)),"font_size":font.size,"literal_text_sha256":digest(req.target),
                            "visual_text_check":"undetermined_until_review; rendering_does_not_prove_glyph_recognition"})
        target=Path(directory)/"text-composited.png";output.save(target)
    manifest=Path(directory)/"text-composition.json"
    write_json(manifest,{"version":"flat-text-v1","original":artifact(source),"output":artifact(target),"layers":records,"overwrites_original":False})
    return {**result,"path":str(target),"files":[artifact(target),*result["files"],artifact(manifest)],"text_composition":str(manifest)}
