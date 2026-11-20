"""Recover saved story-fact evidence offline; never request a new model result."""
from pathlib import Path
import argparse
import json
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from manju_agent.aliyun import AliyunClient
from manju_agent.models import Settings
from manju_agent.util import AgentError,file_hash,write_json


class CacheOnlyClient(AliyunClient):
    def call(self,**kwargs):
        raise AgentError("离线恢复缺少有效的已有模型响应；没有发起新调用")


def recover(directory, settings):
    directory=Path(directory)
    response=directory/"story-facts-response.json"
    if not response.is_file():raise AgentError("没有已保存的故事解析响应，未调用模型")
    before=file_hash(response)
    source=(directory/"story.txt").read_text(encoding="utf-8-sig")
    client=CacheOnlyClient(settings)
    facts=client.story_facts(source,directory)
    report={"status":"story_evidence_and_structure_recovered","draft":str(directory),
            "response_unchanged":file_hash(response)==before,"source_sha256":facts.source_sha256,
            "alignment":str(directory/"story-facts-evidence-alignment.json"),
            "normalization":str(directory/"story-facts-normalization.json"),
            "new_model_calls":0,"new_gpu_tasks":0,"new_tts_requests":0,
            "remaining":["shot_plan","independent_semantic_review","casting_and_production"],
            "job_status":"failed planning job not relabeled succeeded; use existing retry entry"}
    write_json(directory/"evidence-recovery.json",report)
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--draft",required=True)
    args=parser.parse_args()
    directory=Path(args.draft).resolve()
    if not any(directory.is_relative_to((ROOT/name).resolve()) for name in ("projects","data")):
        parser.error("draft must be inside this project's projects or data directory")
    report=recover(directory,Settings.load(ROOT).aliyun)
    print(json.dumps(report,ensure_ascii=False))


if __name__=="__main__":main()
