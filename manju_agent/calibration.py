"""Offline recorded-verdict calibration. Never calls a model or certifies Mock."""
from pathlib import Path
from .util import digest, file_hash
from .diagnostics import fail

CATEGORIES=("wrong_person","missing_person","wrong_clothes","normal_angle","occluded","normal","image_static_pair")


def evaluate(manifest, *, base=None):
    frozen=manifest.get("frozen",{})
    required={"model","prompt_hash","sampling","thresholds"}
    if not required<=set(frozen):fail("calibration_unfrozen","标定缺少冻结模型、提示词、采样或阈值")
    samples=manifest.get("samples",[])
    ids=[s["sample_id"] for s in samples]
    if len(set(ids))!=len(ids):fail("calibration_duplicate","标定样本ID重复")
    contents={}
    groups={}
    report={"version":"recorded-calibration-v1","frozen":frozen,"frozen_hash":digest(frozen),
            "mode":manifest.get("mode","recorded"),"production_certified":False,"supplier_calls":0,"exploratory":[],"excluded":[],"categories":{}}
    counts={c:{"validation_samples":0,"tuning_samples":0,"reject_truth":0,"accept_truth":0,"unknown_truth":0,"false_accept":0,"false_reject":0,"undetermined":0,"known_decision":0} for c in CATEGORIES}
    for sample in samples:
        cid=sample["category"]
        if cid not in counts:fail("calibration_category","未知标定类别")
        if sample.get("config_hash")!=report["frozen_hash"]:fail("calibration_config_mixed","录制结果与冻结设置不符",objects=[sample["sample_id"]])
        split=sample.get("split")
        if split not in {"tuning","validation","exploration"}:fail("calibration_split","标定必须分离调参与验证集")
        for item in sample.get("files",[]):
            path=Path(item["path"]);path=Path(base)/path if base and not path.is_absolute() else path
            if not path.is_file() or file_hash(path)!=item["sha256"]:fail("calibration_file_changed","标定样本文件摘要不符")
            sha=item["sha256"]
            if sha in contents and contents[sha]!=split and {contents[sha],split}<={"tuning","validation"}:
                fail("calibration_split_leak","同一素材不能同时用于调参和验证")
            contents[sha]=split
        group=sample.get("pair_id",sample["sample_id"])
        if group in groups and groups[group]!=split:fail("calibration_pair_leak","图片/片段配对不能跨调参和验证集")
        groups[group]=split
        label=sample.get("label")
        provenance=sample.get("label_source",{})
        if split=="exploration" or label is None:
            report["exploratory"].append(sample["sample_id"]);continue
        if provenance.get("kind") not in {"independent_human","known_construction"} or not provenance.get("evidence"):
            report["excluded"].append({"sample_id":sample["sample_id"],"reason":"no independent label"});continue
        if label not in {"accept","reject","undetermined"}:fail("calibration_label","标定真值无效")
        row=counts[cid]
        row["tuning_samples" if split=="tuning" else "validation_samples"]+=1
        if split=="tuning":continue
        value=sample.get("recorded_decision","undetermined")
        if value not in {"accept","reject","undetermined"}:fail("calibration_decision","录制判定无效")
        row[{"accept":"accept_truth","reject":"reject_truth","undetermined":"unknown_truth"}[label]]+=1
        row["undetermined"]+=int(value=="undetermined")
        row["known_decision"]+=int(value!="undetermined")
        row["false_accept"]+=int(label=="reject" and value=="accept")
        row["false_reject"]+=int(label=="accept" and value=="reject")
    for cid,row in counts.items():
        row["false_accept_rate"]=row["false_accept"]/row["reject_truth"] if row["reject_truth"] else None
        row["false_reject_rate"]=row["false_reject"]/row["accept_truth"] if row["accept_truth"] else None
        row["undetermined_rate"]=row["undetermined"]/row["validation_samples"] if row["validation_samples"] else None
    report["categories"]=counts
    report["limitations"]=["Mock only tests report plumbing; it does not measure visual accuracy" if report["mode"]=="mock" else "Recorded verdicts require independent labels and sufficient held-out samples",
                            "Unlabeled historical shot5 is exploration only", "No automatic capability whitelist writes", "Real validation and registered sample-size/accuracy thresholds remain required"]
    return report
