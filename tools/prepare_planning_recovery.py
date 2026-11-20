"""Prepare a strictly checked planning candidate from saved responses offline."""
import argparse
import contextlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from manju_agent.models import Settings
from manju_agent.util import AgentError, WorkspaceLock, digest, file_hash, read_json, write_json
from tools.repair_story_evidence import CacheOnlyClient


def prepare(root,directory,settings):
    root,directory=Path(root).resolve(),Path(directory).resolve()
    if not directory.is_relative_to(root/"projects") or directory.parent.name!="drafts":
        raise AgentError("只允许准备本项目内的规划草稿")
    for stage in ("story-facts","shot-plan"):
        if not (directory/(stage+"-response.json")).is_file():raise AgentError("缺少已有解析或分镜响应，没有发起新调用")
    with WorkspaceLock(root/"data/worker.lock"):
        with contextlib.closing(sqlite3.connect((root/"data/state.db").as_uri()+"?mode=ro",uri=True)) as db:
            db.row_factory=sqlite3.Row
            jobs=[dict(r) for r in db.execute("SELECT job_id,state,attempts,payload FROM jobs WHERE project_id=? AND kind='story'",(directory.parent.parent.name,))]
            matching=[r for r in jobs if directory.name=="draft-"+digest(json.loads(r["payload"]))[:20]]
            budget_before=[dict(r) for r in db.execute("SELECT * FROM director_reservations WHERE project=?",(directory.parent.parent.name,))]
        if len(matching)!=1 or matching[0]["state"]!="failed":raise AgentError("草稿不是唯一已知失败规划任务，保留原状态")
        job=matching[0];payload=json.loads(job["payload"])
        if payload["host"]!=settings.base_url or payload["model"]!=settings.llm_model:raise AgentError("当前配置与原规划供应商或模型不符")
        original={name:file_hash(directory/name) for name in ("story.txt","story-facts-response.json","shot-plan-response.json")}
        check=directory/"planning-check.json"
        if check.is_file():write_json(directory/"evidence-history"/("planning-check-"+file_hash(check)[:16]+".json"),read_json(check))
        source=(directory/"story.txt").read_text(encoding="utf-8-sig")
        client=CacheOnlyClient(settings)
        candidate=client.plan(source,payload["project_id"],payload["seconds"],payload["aspect"],payload["max_shots"],directory,prepare_only=True)
        with contextlib.closing(sqlite3.connect((root/"data/state.db").as_uri()+"?mode=ro",uri=True)) as db:
            db.row_factory=sqlite3.Row
            after=[dict(r) for r in db.execute("SELECT * FROM director_reservations WHERE project=?",(candidate.project_id,))]
        report={"status":"candidate_constraints_recovered_semantics_pending","candidate":str(directory/"planning-candidate.json"),
                "project":candidate.project_id,"draft":str(directory),"shots":len(candidate.shots),
                "original_hashes":original,"originals_unchanged":all(file_hash(directory/k)==v for k,v in original.items()),
                "budget_unchanged":digest(after)==digest(budget_before),"job_id":job["job_id"],"job_state":"failed","attempts":job["attempts"],
                "semantic_review":"not_performed","plan_created":(directory/"plan.json").exists(),
                "new_model_calls":0,"new_gpu_tasks":0,"new_tts_requests":0,"remaining":["independent_semantic_review","casting_and_production"]}
        if not report["originals_unchanged"] or not report["budget_unchanged"]:raise AgentError("恢复期间原响应或预算发生变化")
        write_json(directory/"planning-recovery.json",report)
        return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--draft",required=True)
    args=parser.parse_args()
    print(json.dumps(prepare(ROOT,args.draft,Settings.load(ROOT).aliyun),ensure_ascii=False))


if __name__=="__main__":main()
