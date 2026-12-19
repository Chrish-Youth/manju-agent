"""Project-wide, transactional reservations; revisions and restarts do not reset caps."""
import json
import time
import re
from collections import Counter
from .util import AgentError, canonical, digest
from .diagnostics import fail


def check_episode_jobs(store, settings, plan, *, static_only=False, keyframes_only=False,
                       no_voice=False, simulated=False):
    """Estimate this revision's base job slots, not paid calls or review outcomes.

    A retry of an existing job doesn't need a second slot. A changed input
    may still create a new job at dispatch, where the live check remains in
    force. Casting locks create separate revisions before the shot workers.
    """
    revision = digest(plan.model_dump())[:20]
    needed = set()
    for shot in plan.shots:
        sid = shot.shot_id
        needed.update({("image",sid), ("director_review",sid+"_image")})
        if keyframes_only:
            continue
        needed.update({("clip",sid), ("director_review",sid+"_clip"), ("director_review",sid+"_export")})
        if not no_voice:
            needed.update(("tts",line) for line in shot.dialogue_ids)
        if static_only or shot.workflow_kind=="text_to_image":
            continue
        needed.update({("video_prompt",sid), ("video",sid), ("director_review",sid+"_video")})
        if plan.story_facts:
            needed.add(("prompt_semantic_review",sid))
        if shot.video_mode=="first_last":
            needed.update({("end_frame_asset" if shot.end_frame else "end_frame",sid),
                           ("director_review",sid+"_tail")})
        if settings.upscale.enabled:
            needed.update({("upscale",sid), ("director_review",sid+"_upscale")})
    if not keyframes_only:
        needed.update({("export","film"), ("delivery_audit","film")})
        if (not simulated and not no_voice and plan.dialogue and settings.quality.asr_model
                and settings.quality.asr_max_calls):
            needed.add(("speech_audit","film"))

    with store.lock:
        rows = store.db.execute(
            "SELECT j.kind,j.logical_id FROM revision_jobs r JOIN jobs j ON j.job_id=r.job_id "
            "WHERE r.project_id=? AND r.revision=?", (plan.project_id,revision)).fetchall()
        # A retained image adoption or manual decision can satisfy a review
        # without registering another review job on this revision. Allow for
        # that possibility here; only the live approval checks can reuse it.
        images = store.db.execute(
            "SELECT k.shot_id,j.payload FROM keyframe_edits k JOIN jobs j "
            "ON j.job_id=json_extract(k.report,'$.source_job') "
            "WHERE k.project_id=? AND j.state='succeeded' "
            "AND json_extract(k.report,'$.status')='accepted_agent'", (plan.project_id,)).fetchall()
        manual = store.db.execute(
            "SELECT json_extract(report,'$.evidence.human_review.shot_id'), "
            "json_extract(report,'$.evidence.human_review.stage') FROM assessments "
            "WHERE json_extract(report,'$.evidence.human_review.project_id')=? "
            "AND json_extract(report,'$.status')='accepted_manual'", (plan.project_id,)).fetchall()
    missing = needed.difference((row["kind"],row["logical_id"]) for row in rows)
    possible = {("director_review",sid+"_"+stage) for sid,stage in manual if sid and stage}
    shots = {s.shot_id:s for s in plan.shots}
    for sid,raw in images:
        shot = shots.get(sid)
        payload = json.loads(raw)
        if shot and (payload.get("prompt"),payload.get("generation"),payload.get("seed")) == (
                shot.positive_prompt,shot.generation,shot.seed):
            possible.add(("director_review",sid+"_image"))
    possible.intersection_update(missing)
    missing.difference_update(possible)
    total = len(rows)+len(missing)
    limit = settings.limits.max_jobs
    kinds = Counter(kind for kind,_ in missing)
    estimate = {"revision":revision, "shots":len(plan.shots), "base_jobs":len(needed),
                "registered":len(rows), "possible_review_reuse":len(possible), "additional_jobs":len(missing),
                "additional_by_kind":dict(sorted(kinds.items())),
                "generation_tasks":sum(kinds[k] for k in ("image","end_frame","video","upscale")),
                "visual_reviews":kinds["director_review"],
                "estimated_jobs":total, "max_jobs":limit, "shortfall":max(0,total-limit)}
    if missing and total>limit:
        fail("director_job_budget",
             f"本版 {len(plan.shots)} 镜预计需要 {total} 个任务（已登记 {len(rows)}，"
             f"预计新增 {len(missing)}），超过 limits.max_jobs 上限 {limit}，缺少 {total-limit} 个名额。"
             "请调整任务预算或分镜；额外补查和返工另计。",
             actions=["inspect_budget","edit_plan"], objects=[plan.project_id], evidence=estimate)
    return estimate


class Budget:
    def __init__(self, store, project, policy):
        self.store,self.project=store,project
        self.episode = None
        with store.lock,store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS director_budgets(project TEXT PRIMARY KEY, policy TEXT, started REAL);
                CREATE TABLE IF NOT EXISTS director_reservations(
                    project TEXT, key TEXT, parent TEXT, costs TEXT, shot TEXT, problem TEXT,
                    state TEXT, evidence TEXT, PRIMARY KEY(project,key));
                CREATE TABLE IF NOT EXISTS director_runs(project TEXT PRIMARY KEY, report TEXT);
                CREATE TABLE IF NOT EXISTS director_runtime(project TEXT PRIMARY KEY, elapsed REAL);
                CREATE TABLE IF NOT EXISTS director_decisions(
                    decision_id TEXT PRIMARY KEY, project TEXT, observation TEXT, proposal TEXT,
                    state TEXT, result TEXT, updated REAL);
            """)
            store.db.execute("INSERT OR IGNORE INTO director_budgets VALUES(?,?,?)",(project,canonical(policy.model_dump()),time.time()))
            store.db.execute("INSERT OR IGNORE INTO director_runtime VALUES(?,0)",(project,))
        row=store.db.execute("SELECT * FROM director_budgets WHERE project=?",(project,)).fetchone()
        self.policy=json.loads(row["policy"]);self.started=row["started"]
        self.tick=time.monotonic()

    def runtime(self):
        with self.store.lock,self.store.db:
            now=time.monotonic();delta=max(0,now-self.tick);self.tick=now
            self.store.db.execute("UPDATE director_runtime SET elapsed=elapsed+? WHERE project=?",(delta,self.project))
            return self.store.db.execute("SELECT elapsed FROM director_runtime WHERE project=?",(self.project,)).fetchone()[0]

    def rows(self):
        with self.store.lock:
            return [dict(r) for r in self.store.db.execute("SELECT * FROM director_reservations WHERE project=?",(self.project,))]

    def snapshot(self):
        with self.store.lock:
            return self._snapshot(self.rows(), self.runtime())

    def _snapshot(self, rows, elapsed):
        roots=[r for r in rows if r["parent"] is None]
        used={k:sum(json.loads(r["costs"]).get(k,0) for r in roots) for k in ("model","gpu","repair")}
        submitted={k:sum(json.loads(r["costs"]).get(k,0) for r in rows if r["state"]=="submitted" and (r["parent"] is not None or not any(c["parent"]==r["key"] for c in rows))) for k in ("model","gpu")}
        rate=self.policy.get("estimated_model_call_cost")
        return {"reserved":used,"submitted":submitted,"limits":self.policy,
                "elapsed_seconds":round(elapsed,2),
                "estimated_cost":None if rate is None else round(used["model"]*rate,4),
                "actual_supplier_cost":None,"billing":"supplier billing is not inferred from reservations"}

    def reserve(self,key,costs,*,parent=None,shot="",problem=""):
        with self.store.lock,self.store.db:
            elapsed = self.runtime()
            self.store.db.execute("BEGIN IMMEDIATE")
            return self._reserve_locked(key,costs,elapsed,parent=parent,shot=shot,problem=problem)

    def _reserve_locked(self,key,costs,elapsed,*,parent=None,shot="",problem=""):
        """Called inside the reservation or strategy claim transaction. Never commit here."""
        shot=self.origin(shot)
        if elapsed>self.policy["max_runtime_seconds"]:
            fail("director_runtime_budget","累计执行时间达到预算；暂停和关闭时间不计入",actions=["inspect_budget"],objects=[self.project])
        old=self.store.db.execute("SELECT * FROM director_reservations WHERE project=? AND key=?",(self.project,key)).fetchone()
        if old:
            if json.loads(old["costs"])!=costs or old["parent"]!=parent:
                fail("budget_reservation_conflict","预算预留对象发生变化")
            return key
        rows=self.rows()
        if parent:
            owner=next((r for r in rows if r["key"]==parent),None)
            if not owner:fail("budget_parent_missing","缺少生成及复查的预留预算")
            allocated=json.loads(owner["costs"])
            consumed={k:sum(json.loads(r["costs"]).get(k,0) for r in rows if r["parent"]==parent) for k in costs}
            if any(consumed[k]+v>allocated.get(k,0) for k,v in costs.items()):
                fail("budget_bundle_exhausted","预留的候选复查预算已用尽",objects=[shot],evidence={"key":key,"parent":parent,"allocated":allocated,"consumed":consumed})
        else:
            snapshot=self._snapshot(rows,elapsed)
            used=snapshot["reserved"]
            caps={"model":self.policy["max_model_calls"],"gpu":self.policy["max_gpu_tasks"],"repair":self.policy["max_episode_repairs"]}
            if any(used[k]+v>caps[k] for k,v in costs.items()):
                fail("director_budget_exhausted","整集累计调用或返工预算不足",objects=[self.project,shot],actions=["inspect_budget"],evidence=snapshot)
            if costs.get("repair"):
                roots=[r for r in rows if r["parent"] is None]
                for field,value,cap in (("shot",shot,"max_repairs_per_shot"),("problem",problem,"max_repairs_per_problem")):
                    if value and sum(json.loads(r["costs"]).get("repair",0) for r in roots if r[field]==value)+costs["repair"]>self.policy[cap]:
                        fail("director_repair_budget","该问题或镜头的累计返工达到上限",objects=[shot,problem])
        self.store.db.execute("INSERT INTO director_reservations VALUES(?,?,?,?,?,?,?,?)",(self.project,key,parent,canonical(costs),shot,problem,"reserved","{}"))
        return key

    def submitted(self,key,evidence=None):
        with self.store.lock,self.store.db:
            self.store.db.execute("UPDATE director_reservations SET state='submitted',evidence=? WHERE project=? AND key=?",(canonical(evidence or {}),self.project,key))

    @staticmethod
    def bundle_key(operation):
        return "bundle:"+operation

    @staticmethod
    def bundle_costs(repair):
        # Generation, its visual review and the next director decision are held
        # together. Failed reviews cannot consume the reserved follow-up elsewhere.
        return {"model":2,"gpu":1,"repair":int(repair)}

    def bundle(self,operation,*,repair=False,shot="",problem=""):
        return self.reserve(self.bundle_key(operation),self.bundle_costs(repair),shot=shot,problem=problem)

    def check_episode(self, settings, plan, **options):
        estimate = check_episode_jobs(self.store,settings,plan,**options)
        self.episode = (settings,plan,options)
        return estimate

    @staticmethod
    def semantic_key(shot, input_hash):
        return "repair-semantic:"+digest([shot,input_hash])

    def _forecast_repair(self, shot, stage, decision, bundle, new_semantic):
        """Inside the strategy transaction, account for both the repair and its rechecks."""
        settings,plan,options = self.episode
        estimate = check_episode_jobs(self.store,settings,plan,**options)
        row = self.store.db.execute(
            "SELECT json_extract(observation,'$.origin_stage') FROM director_decisions WHERE project=? AND decision_id=?",
            (self.project,decision)).fetchone()
        origin = row[0] if row else None
        # New output, independent visual review and (for prompt changes) semantic check.
        extra = {"candidate":1, "candidate_review":1}
        if new_semantic:
            extra["prompt_semantic_review"]=1
        if origin in {"clip","export"}:
            extra.update(clip=1,clip_review=1)
            if stage=="video" and settings.upscale.enabled:
                extra.update(upscale=1,upscale_review=1)
        if origin == "export":
            extra.update(export=1,delivery_audit=1,segment_reviews=len(plan.shots))
            if (not options.get("simulated") and not options.get("no_voice") and plan.dialogue
                    and settings.quality.asr_model and settings.quality.asr_max_calls):
                extra["speech_audit"]=1
        # Parallel shots can reserve before either worker registers the jobs.
        # Use the high-water mark, never add registered slots a second time.
        scope = digest([estimate["revision"], options])
        prior = self.store.db.execute(
            "SELECT max(json_extract(evidence,'$.forecast.estimated_jobs')) FROM director_reservations "
            "WHERE project=? AND json_extract(evidence,'$.forecast.scope')=?",(self.project,scope)).fetchone()[0]
        projected = max(estimate["estimated_jobs"],prior or 0) + sum(extra.values())
        limit = estimate["max_jobs"]
        forecast = {"scope":scope,"shot_id":shot,"revision":estimate["revision"],"repair_jobs":extra,
                    "estimated_jobs":projected,"max_jobs":limit,"shortfall":max(0,projected-limit)}
        if projected > limit:
            fail("director_job_budget",f"本次返工和复审后预计需要 {projected} 个任务，上限 {limit}，缺少 {projected-limit} 个名额。已保留原审核依据。",
                 objects=[shot],actions=["inspect_budget"],evidence=forecast)
        self.store.db.execute("UPDATE director_reservations SET evidence=? WHERE project=? AND key=?",
                              (canonical({"forecast":forecast}),self.project,bundle))

    def claim_candidate(self,shot,stage,problems,payload,decision,rationale,*,random_retry=None,
                        casting_shot=None,problem_stage=None,semantic_hash=None):
        from .director_memory import claim
        repair=casting_shot is None
        problem=digest([self.origin(shot),problem_stage or stage,sorted(problems)]) if repair else ""
        with self.store.lock:
            elapsed=self.runtime()

            def reserve_candidate():
                bundle = payload["director_bundle"]
                previous = self.store.db.execute("SELECT 1 FROM director_reservations WHERE project=? AND key=?",
                                                 (self.project,bundle)).fetchone()
                try:
                    self._reserve_locked(bundle,self.bundle_costs(repair),elapsed,
                                         shot=casting_shot or shot,problem=problem)
                except AgentError as exc:
                    if repair:exc.problem["evidence"]["reservation_phase"]="repair_bundle"
                    raise
                if repair and not previous:
                    # An additional prompt check runs before GPU dispatch. If it
                    # cannot be funded, roll back both the claim and the bundle.
                    new_semantic=semantic_hash and not self.store.db.execute(
                        "SELECT 1 FROM jobs WHERE project_id=? AND logical_id=? "
                        "AND kind='prompt_semantic_review' AND input_hash=?",
                        (self.project,shot,semantic_hash)).fetchone()
                    if new_semantic:
                        self._reserve_locked(self.semantic_key(shot,semantic_hash),{"model":1},elapsed,shot=shot)
                    if self.episode and problem_stage != "outfit":
                        self._forecast_repair(shot,stage,decision,bundle,new_semantic)

            return claim(self.store,self.project,shot,stage,problems,payload,decision,rationale,
                         random_retry=random_retry,reserve=reserve_candidate)

    @staticmethod
    def origin(shot):
        return re.sub(r"(?:_p\d+)+$","",shot)
