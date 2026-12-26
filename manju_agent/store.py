from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path

from .util import AgentError, UnknownSubmission, canonical, digest, file_hash


def _shot_lineage(logical_id: str) -> set[str]:
    """Return a shot ID and every split-parent ancestor (e.g. s1_p1_p2 -> s1_p1 -> s1)."""
    ancestors = {logical_id}
    current = logical_id
    while True:
        parent = re.sub(r"_p\d+$", "", current)
        if parent == current or not parent:
            break
        ancestors.add(parent)
        current = parent
    return ancestors


class Store:
    def __init__(self, path: Path, *, preview=False, read_only=False):
        self.path=Path(path)
        if read_only:
            self.db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
            preview = True
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        if not read_only:
            self._init_tables()
        # Only share verification results within one read transaction.
        self._preview_jobs = {} if preview else None
        self._preview_hashes = {} if preview else None
        if preview:
            self.db.execute("PRAGMA query_only=ON")
            self.db.execute("BEGIN")

    def _init_tables(self):
        with self.db:
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, kind TEXT NOT NULL,
                    logical_id TEXT NOT NULL, input_hash TEXT NOT NULL, payload TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'planned', prompt_id TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0, result TEXT, error TEXT,
                    updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dependencies (
                    job_id TEXT NOT NULL, dependency TEXT NOT NULL,
                    PRIMARY KEY(job_id, dependency)
                );
                CREATE TABLE IF NOT EXISTS revisions (
                    project_id TEXT PRIMARY KEY, revision TEXT NOT NULL, path TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS revision_jobs (
                    project_id TEXT NOT NULL, revision TEXT NOT NULL, job_id TEXT NOT NULL,
                    PRIMARY KEY(project_id, revision, job_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY, job_id TEXT, at REAL, detail TEXT
                );
                CREATE TABLE IF NOT EXISTS quality_runs (
                    run_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, shot_id TEXT NOT NULL,
                    report TEXT NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS quality_bindings (
                    project_id TEXT NOT NULL, revision TEXT NOT NULL, shot_id TEXT NOT NULL,
                    run_id TEXT NOT NULL, PRIMARY KEY(project_id,revision,shot_id)
                );
                CREATE TABLE IF NOT EXISTS quality_references (
                    project_id TEXT NOT NULL, character_id TEXT NOT NULL, asset TEXT NOT NULL,
                    PRIMARY KEY(project_id,character_id)
                );
                CREATE TABLE IF NOT EXISTS library_assets (
                    asset_id TEXT NOT NULL, version INTEGER NOT NULL, metadata TEXT NOT NULL,
                    PRIMARY KEY(asset_id,version)
                );
                CREATE TABLE IF NOT EXISTS video_quality_bindings (
                    project_id TEXT NOT NULL, revision TEXT NOT NULL, shot_id TEXT NOT NULL,
                    run_id TEXT NOT NULL, PRIMARY KEY(project_id,revision,shot_id)
                );
                CREATE TABLE IF NOT EXISTS video_quality_runs (
                    run_id TEXT PRIMARY KEY, report TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS keyframe_edits (
                    review_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    shot_id TEXT NOT NULL, report TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS assessments (
                    token TEXT PRIMARY KEY, report TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dependency_gates (
                    job_id TEXT NOT NULL, dependency TEXT NOT NULL, sha256 TEXT NOT NULL,
                    token TEXT, PRIMARY KEY(job_id,dependency)
                );
                CREATE TABLE IF NOT EXISTS problems (
                    problem_id INTEGER PRIMARY KEY, job_id TEXT, at REAL NOT NULL, detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS repair_strategies (
                    strategy_id TEXT PRIMARY KEY, project TEXT, shot TEXT,
                    fingerprint TEXT, owner TEXT, state TEXT, attempts INTEGER,
                    detail TEXT, outcome TEXT, updated REAL
                );
            """)

    def close(self):
        self.db.close()

    def asset_hash(self, path):
        """Read the bytes on every new snapshot and on every production check."""
        if self._preview_hashes is None:
            return file_hash(path)
        info = path.stat()
        key = (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if key not in self._preview_hashes:
            self._preview_hashes[key] = file_hash(path)
        return self._preview_hashes[key]

    def attempt_history(self, project_id, original_shot_id=None):
        from .director_memory import query
        return query(self, project_id, original_shot_id)

    def revision(self, project_id: str, revision: str, path: Path):
        with self.lock, self.db:
            self.db.execute("INSERT INTO revisions VALUES(?,?,?) ON CONFLICT(project_id) DO UPDATE SET revision=excluded.revision,path=excluded.path", (project_id, revision, str(path)))

    def current(self, project_id: str):
        with self.lock:
            row = self.db.execute("SELECT * FROM revisions WHERE project_id=?", (project_id,)).fetchone()
            if not row:
                raise AgentError("项目尚未导入；先运行 render --plan")
            return dict(row)

    def ensure(self, project_id: str, revision: str, kind: str, logical_id: str, payload: dict, dependencies=(), *, max_jobs=None):
        ih = digest(payload)
        jid = digest([project_id, kind, logical_id, ih])[:32]
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO jobs(job_id,project_id,kind,logical_id,input_hash,payload,updated) VALUES(?,?,?,?,?,?,?)", (jid, project_id, kind, logical_id, ih, canonical(payload), time.time()))
            linked = self.db.execute("INSERT OR IGNORE INTO revision_jobs VALUES(?,?,?)", (project_id, revision, jid))
            # Check the new membership in the same write transaction. Workers
            # use separate SQLite connections and may race for the last slot.
            if linked.rowcount and max_jobs is not None and self.job_count(project_id,revision)>max_jobs:
                raise AgentError("项目任务数量达到预算，请减少镜头或增加 limits.max_jobs",
                                 code="director_job_budget",category="input_constraint",
                                 objects=[logical_id],actions=["inspect_budget"],
                                 evidence={"revision":revision,"max_jobs":max_jobs,"kind":kind})
            self.db.execute("DELETE FROM dependencies WHERE job_id=?", (jid,))
            for dep in dependencies:
                self.db.execute("INSERT OR IGNORE INTO dependencies VALUES(?,?)", (jid, dep))
            self.db.execute("DELETE FROM dependency_gates WHERE job_id=? AND dependency NOT IN (SELECT dependency FROM dependencies WHERE job_id=?)", (jid,jid))
        return jid

    def get(self, jid: str):
        with self.lock:
            row = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
            if not row:
                raise AgentError("找不到任务")
            result = dict(row)
            result["payload"] = json.loads(result["payload"])
            result["result"] = json.loads(result["result"]) if result["result"] else None
            return result

    def update(self, jid: str, state: str, *, prompt_id=None, result=None, error=None):
        with self.lock, self.db:
            detail = {"state": state, "error": error}
            if isinstance(result, dict) and "cloud_usage" in result:
                # Preserve the confirmed quantity even if a later reset discards the file.
                from .production_cost import receipt_event
                receipt, usage = receipt_event(self, jid, state, result["cloud_usage"], prompt_id,
                                               request_id=result.get("request_id"))
                detail.update(receipt)
                result = {**result, "cloud_usage": usage}
            self.db.execute("UPDATE jobs SET state=?,prompt_id=COALESCE(?,prompt_id),result=COALESCE(?,result),error=?,updated=? WHERE job_id=?", (state, prompt_id, canonical(result) if result is not None else None, error, time.time(), jid))
            self.db.execute("INSERT INTO events(job_id,at,detail) VALUES(?,?,?)", (jid, time.time(), canonical(detail)))

    def require_dependencies(self, jid: str):
        with self.lock:
            missing = self.db.execute("SELECT j.state FROM dependencies d JOIN jobs j ON d.dependency=j.job_id WHERE d.job_id=? AND j.state!='succeeded'", (jid,)).fetchall()
            if missing:
                raise AgentError("上游任务尚未完成")
            # succeeded is execution status. Real files and required check/adoption
            # bindings must also survive, including a same-ID regenerated output.
            dependencies = self.db.execute("SELECT dependency FROM dependencies WHERE job_id=?", (jid,)).fetchall()
            for row in dependencies:
                if not self.reusable(row[0]):
                    raise AgentError("上游文件缺失或改变", code="dependency_output_changed", category="input_constraint", objects=[row[0]])
            from .acceptance import current
            for row in self.db.execute("SELECT * FROM dependency_gates WHERE job_id=?", (jid,)).fetchall():
                source = self.get(row["dependency"])
                assessment=self.assessment(row["token"]) if row["token"] else None
                if source["result"]["files"][0]["sha256"] != row["sha256"] or row["token"] and (not current(self,assessment) or assessment["binding"]["job_id"]!=row["dependency"] or assessment["binding"]["output_sha256"]!=row["sha256"]):
                    raise AgentError("上游检查或采用已失效", code="dependency_acceptance_stale", category="review_inconclusive", objects=[row["dependency"]])

    def _cloud_boundary(self, row):
        payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
        kind, lid = row["kind"], row["logical_id"]
        casting_decision = payload.get("casting_decision")
        has_decision = isinstance(casting_decision, str) and bool(casting_decision)
        is_casting = kind == "look_candidate"
        if not is_casting and kind == "image_candidate":
            basis_id = payload.get("repair_basis_job")
            is_casting = has_decision or (
                isinstance(basis_id, str) and bool(self.db.execute(
                    "SELECT 1 FROM jobs WHERE job_id=? AND project_id=? AND logical_id=? AND kind='look_candidate'",
                    (basis_id, row["project_id"], lid)).fetchone())
            )
        if is_casting:
            keys = {lid}
            # Workbench manual looks use character_id as logical_id, while director looks
            # use look_<digest([character_id, outfit_id])[:16]>. Map both into one boundary.
            if kind == "look_candidate" and not has_decision:
                oid = (payload.get("outfit_id") or None) if payload.get("kind") != "character" else None
                keys.add("look_" + digest([lid, oid])[:16])
            return "casting", keys
        if kind in ("image", "image_candidate"):
            return "image", lid
        if kind in ("video", "video_candidate"):
            return "video", lid
        return kind, lid

    def has_pending_cloud_shot(self, project_id: str, shot_id: str) -> bool:
        """True if this shot or any split ancestor/descendant has an unresolved cloud task."""
        target = _shot_lineage(shot_id)
        with self.lock:
            rows = self.db.execute(
                """SELECT job_id, project_id, logical_id, kind, payload FROM jobs
                   WHERE project_id=? AND attempts>0 AND state NOT IN ('failed','succeeded')
                   AND json_extract(payload,'$.provider')='aliyun'""", (project_id,)).fetchall()
            for row in rows:
                family, lid = self._cloud_boundary(row)
                if family != "casting" and (lid in target or shot_id in _shot_lineage(lid)):
                    return True
        return False

    def revert_unsubmitted(self, jid: str, state: str, attempts: int, *, cloud_run=None):
        """Roll back an attempt that stopped before any external call could be dispatched."""
        with self.lock, self.db:
            reverted = self.db.execute(
                "UPDATE jobs SET state=?,attempts=?,error=NULL,updated=? "
                "WHERE job_id=? AND state='submitting' AND attempts=? AND prompt_id IS NULL AND result IS NULL",
                (state, attempts, time.time(), jid, attempts + 1))
            if cloud_run and reverted.rowcount:
                # Keep the audit entry without attributing a later POST to this round.
                self.db.execute(
                    """UPDATE events SET detail=json_set(detail,'$.type','cloud_not_sent')
                       WHERE job_id=? AND json_extract(detail,'$.type')='cloud_submission'
                       AND json_extract(detail,'$.run_id')=? AND json_extract(detail,'$.attempt')=?""",
                    (jid, cloud_run, attempts + 1))

    def begin(self, jid: str, *, cloud_run=None, repair=False):
        with self.lock, self.db:
            self.require_dependencies(jid)
            sql = "UPDATE jobs SET state='submitting',attempts=attempts+1,error=NULL,updated=? WHERE job_id=?"
            if cloud_run is None:
                self.db.execute(sql, (time.time(), jid))
            else:
                # Claim once across SQLite connections, even after a generic reset.
                # The attempt and its round must be durable together before POST.
                from .production_cost import record_submission
                claimed = self.db.execute(sql + " AND state='planned' AND attempts=0 AND prompt_id IS NULL "
                                          "AND result IS NULL", (time.time(), jid))
                if not claimed.rowcount:
                    raise UnknownSubmission("云端任务已有提交记录，请核对原任务。")
                # A repair and its original share a submission boundary: shot
                # keyframes with shot repairs (and split ancestors), portraits
                # across workbench/director namespaces with casting repairs, and
                # videos with video repairs. Tail frames stay independent, and
                # portraits never collide with shot IDs.
                cur = self.db.execute(
                    "SELECT job_id, project_id, logical_id, kind, payload FROM jobs WHERE job_id=?",
                    (jid,)).fetchone()
                cur_family, cur_target = self._cloud_boundary(cur)
                cur_lineage = None if cur_family == "casting" else _shot_lineage(cur_target)
                others = self.db.execute(
                    """SELECT job_id, project_id, logical_id, kind, payload FROM jobs
                       WHERE project_id=? AND job_id<>? AND attempts>0
                       AND state NOT IN ('failed','succeeded')
                       AND json_extract(payload,'$.provider')='aliyun'""",
                    (cur["project_id"], jid)).fetchall()
                for old in others:
                    old_family, old_target = self._cloud_boundary(old)
                    if old_family != cur_family:
                        continue
                    if cur_family == "casting":
                        conflict = bool(cur_target & old_target)
                    else:
                        conflict = old_target in cur_lineage or cur_target in _shot_lineage(old_target)
                    if conflict:
                        target = "同角色定妆" if cur_family == "casting" else "同镜头"
                        raise UnknownSubmission(f"{target}原任务仍待核对，不能因输入变化重新提交。")
                record_submission(self, jid, cloud_run, repair=repair)

    def event(self, jid: str | None, detail: dict):
        with self.lock, self.db:
            self.db.execute("INSERT INTO events(job_id,at,detail) VALUES(?,?,?)", (jid, time.time(), canonical(detail)))

    def put_problem(self, detail, jid=None):
        with self.lock, self.db:
            self.db.execute("INSERT INTO problems(job_id,at,detail) VALUES(?,?,?)", (jid, time.time(), canonical(detail)))

    def problem_records(self, project_id):
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute("SELECT p.detail FROM problems p LEFT JOIN jobs j ON j.job_id=p.job_id WHERE j.project_id=? OR (p.job_id IS NULL AND p.detail LIKE ?) ORDER BY p.problem_id DESC LIMIT 100", (project_id, '%"'+project_id+'"%'))]

    def put_assessment(self, report):
        with self.lock, self.db:
            self.db.execute("INSERT INTO assessments VALUES(?,?) ON CONFLICT(token) DO UPDATE SET report=excluded.report", (report["token"], canonical(report)))

    def assessment(self, token):
        with self.lock:
            row = self.db.execute("SELECT report FROM assessments WHERE token=?", (token,)).fetchone()
            return json.loads(row[0]) if row else None

    def pending_assessments(self, project_id):
        """Read-only inspection of requested adoptions in the active revision.

        An old request may remain as evidence. Its output match is explicit; the
        producer still selects the token for the current requirements/policy.
        """
        with self.lock:
            rows = self.db.execute("""SELECT DISTINCT a.report FROM assessments a
                JOIN jobs j ON json_extract(a.report,'$.binding.job_id')=j.job_id
                JOIN revision_jobs r ON r.job_id=j.job_id
                JOIN revisions v ON v.project_id=r.project_id AND v.revision=r.revision
                WHERE r.project_id=? AND json_extract(a.report,'$.status')='needs_review'
                ORDER BY json_extract(a.report,'$.at') DESC""", (project_id,)).fetchall()
            pending = []
            for row in rows:
                report = json.loads(row[0])
                bound = report["binding"]
                job = self.get(bound["job_id"])
                files = (job["result"] or {}).get("files", [])
                path = Path(files[0]["path"]) if files else None
                matches = bool(path and path.is_file() and self.asset_hash(path)==bound["output_sha256"]
                               and job["input_hash"]==bound["input_hash"] and digest(bound)==report["token"])
                pending.append({**report, "output_path":str(path) if path else None,
                                "output_matches_binding":matches})
            return pending

    def gate(self, jid, dependency, sha256, token=None):
        with self.lock, self.db:
            self.db.execute("INSERT INTO dependency_gates VALUES(?,?,?,?) ON CONFLICT(job_id,dependency) DO UPDATE SET sha256=excluded.sha256,token=excluded.token", (jid,dependency,sha256,token))

    def reusable(self, jid: str, *, invalidate=True) -> bool:
        return self.verified_job(jid,invalidate=invalidate) is not None

    def verified_job(self, jid: str, *, invalidate=True):
        """Only share completed checks within a walk or one read-only snapshot."""
        with self.lock:
            if self._preview_jobs is not None:
                return self._reusable_locked(jid,set(),self._preview_jobs,False)
            return self._reusable_locked(jid,set(),{},invalidate)

    def _reusable_locked(self,jid,seen,verified,invalidate):
        if jid in seen:
            raise AgentError("任务依赖存在循环",code="dependency_cycle",category="input_constraint")
        if jid in verified:
            return verified[jid]
        seen = seen | {jid}
        job = self.get(jid)
        if job["state"] != "succeeded" or not job["result"]:
            return None
        for asset in job["result"].get("files", []):
            path = Path(asset["path"])
            if not path.is_file() or self.asset_hash(path) != asset["sha256"]:
                if invalidate:self.update(jid, "planned", error="素材缺失或哈希改变，将重建")
                return None
        for row in self.db.execute("SELECT dependency FROM dependencies WHERE job_id=?", (jid,)).fetchall():
            if not self._reusable_locked(row[0],seen,verified,invalidate):
                if invalidate:self.update(jid,"planned",error="上游文件或要求改变，将重建")
                return None
        for row in self.db.execute("SELECT * FROM dependency_gates WHERE job_id=?", (jid,)).fetchall():
            dep = verified.get(row["dependency"]) or self.get(row["dependency"])
            assessment = self.assessment(row["token"]) if row["token"] else None
            if assessment and assessment.get('evidence',{}).get('human_review'):
                from .human_review import valid_report
                if not valid_report(assessment):
                    if invalidate:self.update(jid,'planned',error='人工审核对应的文件或基准已经改变')
                    return None
            if (dep["result"]["files"][0]["sha256"] != row["sha256"]
                    or row["token"] and (not assessment or assessment["status"] not in {"passed","accepted_manual","accepted_agent","technical_passed","accepted_defective"} or assessment["binding"]["output_sha256"] != row["sha256"] or assessment["binding"]["job_id"]!=row["dependency"] or assessment["binding"]["input_hash"]!=dep["input_hash"] or digest(assessment["binding"])!=row["token"])):
                if invalidate:self.update(jid,"planned",error="上游检查/采用失效，将重建")
                return None
        if not job["result"].get("files"):
            return None
        verified[jid] = job
        return job

    def reusable_payload(self, kind, payload, *, exclude=None, invalidate=True):
        """Share immutable results between canvas and Agent identities."""
        with self.lock:
            rows = self.db.execute("SELECT job_id FROM jobs WHERE kind=? AND input_hash=? AND state='succeeded' ORDER BY updated DESC", (kind, digest(payload))).fetchall()
            for row in rows:
                if row[0] != exclude and self.reusable(row[0], invalidate=invalidate):
                    return self.get(row[0])
        return None

    def reset(self, jid: str, clear_prompt=False):
        with self.lock, self.db:
            self.db.execute("UPDATE jobs SET state='planned',error=NULL,result=NULL,prompt_id=CASE WHEN ? THEN NULL ELSE prompt_id END WHERE job_id=?", (clear_prompt, jid))

    def listing(self, project_id: str):
        with self.lock:
            rows = self.db.execute("SELECT j.job_id,j.kind,j.logical_id,j.state,j.attempts,j.prompt_id,j.error FROM jobs j JOIN revision_jobs r ON r.job_id=j.job_id JOIN revisions v ON v.project_id=r.project_id AND v.revision=r.revision WHERE r.project_id=? ORDER BY j.updated", (project_id,)).fetchall()
            return [dict(r) for r in rows]

    def quality_run(self, run_id):
        with self.lock:
            row = self.db.execute("SELECT report FROM quality_runs WHERE run_id=?", (run_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def put_quality(self, project_id, revision, shot_id, report):
        with self.lock, self.db:
            self.db.execute("INSERT INTO quality_runs VALUES(?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET report=excluded.report,updated=excluded.updated", (report["run_id"], project_id, shot_id, canonical(report), time.time()))
            self.db.execute("INSERT INTO quality_bindings VALUES(?,?,?,?) ON CONFLICT(project_id,revision,shot_id) DO UPDATE SET run_id=excluded.run_id", (project_id, revision, shot_id, report["run_id"]))

    def quality_reports(self, project_id, revision):
        with self.lock:
            rows = self.db.execute("SELECT q.shot_id,q.report FROM quality_runs q JOIN quality_bindings b ON b.run_id=q.run_id WHERE b.project_id=? AND b.revision=?", (project_id, revision)).fetchall()
            return {r["shot_id"]: json.loads(r["report"]) for r in rows}

    def quality_attempts(self, project_id, kind):
        with self.lock:
            return self.db.execute("SELECT COALESCE(SUM(attempts),0) FROM jobs WHERE project_id=? AND kind=?", (project_id, kind)).fetchone()[0]

    def job_count(self, project_id, revision):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM revision_jobs WHERE project_id=? AND revision=?", (project_id, revision)).fetchone()[0]

    def references(self, project_id):
        with self.lock:
            return {r["character_id"]: json.loads(r["asset"]) for r in self.db.execute("SELECT * FROM quality_references WHERE project_id=?", (project_id,))}

    def set_reference(self, project_id, character_id, asset=None):
        with self.lock, self.db:
            if asset is None:
                self.db.execute("DELETE FROM quality_references WHERE project_id=? AND character_id=?", (project_id, character_id))
            else:
                self.db.execute("INSERT INTO quality_references VALUES(?,?,?) ON CONFLICT(project_id,character_id) DO UPDATE SET asset=excluded.asset", (project_id, character_id, canonical(asset)))

    def library(self):
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute("SELECT metadata FROM library_assets ORDER BY asset_id,version DESC")]

    def library_asset(self, asset_id, version):
        with self.lock:
            row = self.db.execute("SELECT metadata FROM library_assets WHERE asset_id=? AND version=?", (asset_id, version)).fetchone()
            if not row:
                raise AgentError(f"缺少参考素材 {asset_id} v{version}；请导入该版本或重新绑定")
            return json.loads(row[0])

    def keyframe_edit(self, review_id):
        with self.lock:
            row = self.db.execute("SELECT report FROM keyframe_edits WHERE review_id=?", (review_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def put_keyframe_edit(self, project_id, shot_id, report):
        with self.lock, self.db:
            self.db.execute("INSERT INTO keyframe_edits VALUES(?,?,?,?) ON CONFLICT(review_id) DO UPDATE SET report=excluded.report", (report["review_id"], project_id, shot_id, canonical(report)))

    def put_video_quality(self, project_id, revision, shot_id, report):
        with self.lock, self.db:
            self.db.execute("INSERT INTO video_quality_runs VALUES(?,?) ON CONFLICT(run_id) DO UPDATE SET report=excluded.report", (report["run_id"], canonical(report)))
            self.db.execute("INSERT INTO video_quality_bindings VALUES(?,?,?,?) ON CONFLICT(project_id,revision,shot_id) DO UPDATE SET run_id=excluded.run_id", (project_id, revision, shot_id, report["run_id"]))

    def video_quality(self, project_id, revision):
        with self.lock:
            rows = self.db.execute("SELECT b.shot_id,q.report FROM video_quality_runs q JOIN video_quality_bindings b ON b.run_id=q.run_id WHERE b.project_id=? AND b.revision=?", (project_id,revision))
            return {r[0]:json.loads(r[1]) for r in rows}
