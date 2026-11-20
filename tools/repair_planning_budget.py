"""Offline recovery of a proven planning reservation collision; no new calls."""
import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import sys
import uuid
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from manju_agent.models import Settings
from manju_agent.source_evidence import source_sha
from manju_agent.util import AgentError, WorkspaceLock, digest, file_hash, read_json, write_json
from tools.repair_story_evidence import recover


def copy_receipt(source,target):
    """Preserve the exact provider receipt bytes and any bound overrides."""
    temporary=target.with_name(target.name+"."+uuid.uuid4().hex+".tmp")
    try:
        shutil.copyfile(source,temporary)
        os.replace(temporary,target)
    finally:
        temporary.unlink(missing_ok=True)


def repair(root,directory,donor,settings):
    root,directory,donor=map(lambda p:Path(p).resolve(),(root,directory,donor))
    if (not directory.is_relative_to(root/"projects") or directory.parent.name!="drafts"
            or donor.parent!=directory.parent or directory==donor):
        raise AgentError("恢复仅允许同一项目的不同草稿，不能修改外部目录")
    with WorkspaceLock(root/"data/worker.lock"):
        return _repair(root,directory,donor,settings)


def _repair(root,directory,donor,settings):
    marker_path=directory/"story-facts-request.json"
    response_path=directory/"story-facts-response.json"
    problem=read_json(directory/"problem.json")
    marker=read_json(marker_path)
    if problem.get("code")!="budget_reservation_conflict" or response_path.exists() or marker.get("state")!="submitting":
        raise AgentError("不是可证明未提交的首次故事预算冲突；保留原状态")
    with contextlib.closing(sqlite3.connect((root/"data/state.db").as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        row=db.execute("SELECT * FROM jobs WHERE job_id=?",(problem.get("evidence",{}).get("job_id"),)).fetchone()
        if row is None:raise AgentError("冲突记录未绑定实际任务")
        job=dict(row)
        if (job["kind"]!="story" or job["state"]!="failed" or job["error"]!="预算预留对象发生变化"
                or job["project_id"]!=directory.parent.parent.name or job["attempts"]<1):
            raise AgentError("实际任务不符合已知预算拦截条件")
        payload=json.loads(job["payload"])
        if directory.name!="draft-"+digest(payload)[:20]:raise AgentError("草稿与任务输入不符")
        parent="planning:"+digest(payload)+":"+str(job["attempts"])
        rows=[dict(r) for r in db.execute("SELECT * FROM director_reservations WHERE project=?",(job["project_id"],))]
        prior_jobs=[json.loads(r[0]) for r in db.execute("SELECT payload FROM jobs WHERE project_id=? AND kind='story'",(job["project_id"],))]
    if not any(r["key"]==parent and r["parent"] is None and json.loads(r["costs"])=={"model":3} for r in rows) or any(r["parent"]==parent for r in rows):
        raise AgentError("当前尝试已有调用预留或缺少对应预算，不能判定未提交")
    saved=read_json(donor/"story-facts-response.json")
    source=(directory/"story.txt").read_text(encoding="utf-8-sig")
    if (not saved.get("request_id") or saved.get("request_hash")!=marker.get("request_hash")
            or saved.get("finish_reason")=="length" or not isinstance(json.loads(saved["text"]),dict)
            or source!=(donor/"story.txt").read_text(encoding="utf-8-sig")
            or marker.get("model")!=settings.llm_model):
        raise AgentError("旧响应、原文或模型与当前请求不符，不能复用")
    known=[r for r in rows if r["key"].startswith("planning-call:") and r["state"]=="submitted"
           and r["parent"]!=parent and json.loads(r["costs"])=={"model":1}
           and json.loads(r["evidence"]).get("request_id")==saved["request_id"]]
    if len(known)!=1:raise AgentError("缺少唯一旧调用及不同预算归属的证据")
    owners=[p for p in prior_jobs if donor.name=="draft-"+digest(p)[:20]
            and known[0]["parent"].startswith("planning:"+digest(p)+":")]
    if (len(owners)!=1 or owners[0].get("host")!=payload.get("host")
            or owners[0].get("model")!=payload.get("model")
            or payload.get("host")!=settings.base_url or payload.get("model")!=settings.llm_model):
        raise AgentError("旧响应供应商地址、模型或原预算归属不符，不能复用")
    donor_hash=file_hash(donor/"story-facts-response.json")
    override=donor/"story-facts-evidence-overrides.json"
    if override.is_file():
        annotation=read_json(override)
        if annotation.get("source_sha256")!=source_sha(source) or annotation.get("response_sha256")!=donor_hash:
            raise AgentError("旧引文定位已过期，不能复制")
        if (directory/override.name).exists():raise AgentError("当前草稿已有引文定位，不能覆盖")
    before={"database_reservations_sha256":digest(rows),"donor_response_sha256":donor_hash,
            "source_sha256":source_sha(source),"marker":marker,"problem_sha256":file_hash(directory/"problem.json")}
    write_json(directory/"evidence-history"/("budget-conflict-marker-"+digest(marker)[:16]+".json"),marker)
    write_json(marker_path,{**marker,"state":"not_submitted","reason":"budget_reservation_conflict",
                            "recovery_actor":"agent","job_id":job["job_id"],"budget_parent":parent,
                            "evidence":before})
    copy_receipt(donor/"story-facts-response.json",response_path)
    if override.is_file():copy_receipt(override,directory/override.name)
    recovered=recover(directory,settings)  # CacheOnlyClient forbids supplier calls.
    with contextlib.closing(sqlite3.connect((root/"data/state.db").as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        after=[dict(r) for r in db.execute("SELECT * FROM director_reservations WHERE project=?",(job["project_id"],))]
    report={"policy":"planning-budget-recovery-v1","project":job["project_id"],"draft":str(directory),
            "donor":str(donor),"before":before,"copied_response_sha256":file_hash(response_path),
            "original_response_unchanged":file_hash(donor/"story-facts-response.json")==donor_hash,
            "budget_rows_unchanged":digest(after)==digest(rows),"job_state":"failed","attempts":job["attempts"],
            "remaining":recovered["remaining"],"new_model_calls":0,"new_gpu_tasks":0,"new_tts_requests":0}
    if (not report["budget_rows_unchanged"] or not report["original_response_unchanged"]
            or report["copied_response_sha256"]!=donor_hash):
        raise AgentError("恢复期间预算或旧回执发生变化，请核查保留记录")
    write_json(directory/"budget-recovery.json",report)
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--draft",required=True)
    parser.add_argument("--donor",required=True)
    args=parser.parse_args()
    print(json.dumps(repair(ROOT,args.draft,args.donor,Settings.load(ROOT).aliyun),ensure_ascii=False))


if __name__=="__main__":main()
