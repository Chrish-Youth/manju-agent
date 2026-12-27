"""Project-wide, transactional reservations; revisions and restarts do not reset caps."""
import json
import time
import re
from collections import Counter
from .util import AgentError, canonical, digest, read_json
from .diagnostics import fail
from .episode_limits import resource_estimate, enforce_resources


def check_episode_jobs(store, settings, plan, *, static_only=False, keyframes_only=False,
                       no_voice=False, simulated=False, funding=None, voice_used=0, max_jobs=None,
                       enforce=True, cloud=False, native=False):
    """Estimate this revision's base job slots, not paid calls or review outcomes.

    A retry of an existing job doesn't need a second slot. A changed input
    may still create a new job at dispatch, where the live check remains in
    force. Casting locks create separate revisions before the shot workers.
    """
    revision = digest(plan.model_dump())[:20]
    needed = set()
    align_left = settings.quality.asr_max_calls if native and settings.quality.asr_model and not simulated else 0
    for shot in plan.shots:
        sid = shot.shot_id
        needed.update({("image",sid), ("director_review",sid+"_image")})
        if keyframes_only:
            continue
        needed.add(("clip",sid))
        if not no_voice and not native:
            needed.update(("tts",line) for line in shot.dialogue_ids)
        if static_only or shot.workflow_kind=="text_to_image":
            continue
        if shot.dialogue_ids and align_left:
            needed.add(("subtitle_align",sid))
            align_left -= 1
        if not cloud:
            needed.add(("video_prompt",sid))
        needed.update({("video",sid), ("director_review",sid+"_video")})
        if shot.video_mode=="first_last":
            needed.update({("end_frame_asset" if shot.end_frame else "end_frame",sid),
                           ("director_review",sid+"_tail")})
    if not keyframes_only:
        needed.update({("export","film"), ("delivery_audit","film")})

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
    limit = settings.limits.max_jobs if max_jobs is None else max_jobs
    kinds = Counter(kind for kind,_ in missing)
    estimate = {"revision":revision, "shots":len(plan.shots), "base_jobs":len(needed),
                "registered":len(rows), "possible_review_reuse":len(possible), "additional_jobs":len(missing),
                "additional_by_kind":dict(sorted(kinds.items())),
                "generation_tasks":sum(kinds[k] for k in ("image","end_frame","video","upscale")),
                "visual_reviews":kinds["director_review"],
                "estimated_jobs":total, "max_jobs":limit, "shortfall":max(0,total-limit)}
    if funding is not None:
        estimate.update(resource_estimate(store, settings, plan, needed - possible, funding,
                        simulated=simulated, native=native, with_voice=not (no_voice or keyframes_only or native), voice_used=voice_used,
                        static_only=static_only, keyframes_only=keyframes_only, cloud=cloud))
    if enforce and missing and total>limit:
        fail("director_job_budget",
             f"本版 {len(plan.shots)} 镜预计需要 {total} 个任务（已登记 {len(rows)}，"
             f"预计新增 {len(missing)}），超过 limits.max_jobs 上限 {limit}，缺少 {total-limit} 个名额。"
             "请调整任务预算或分镜；额外补查和返工另计。",
             actions=["inspect_budget","edit_plan"], objects=[plan.project_id], evidence=estimate)
    if enforce and funding is not None:
        enforce_resources(estimate)
    return estimate


class Budget:
    GRANT_SCHEMA = """CREATE TABLE IF NOT EXISTS director_budget_grants(
        project TEXT, grant_id TEXT, record TEXT, at REAL, PRIMARY KEY(project,grant_id))"""

    def __init__(self, store, project, policy, *, preview=False):
        self.store,self.project=store,project
        self.episode = None
        self.preview = preview
        if preview:
            self.tables={r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            row=(store.db.execute("SELECT * FROM director_budgets WHERE project=?", (project,)).fetchone()
                 if "director_budgets" in self.tables else None)
            self.policy=json.loads(row["policy"]) if row else policy.model_dump()
            self.started=row["started"] if row else None
            return
        with store.lock,store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS director_budgets(project TEXT PRIMARY KEY, policy TEXT, started REAL);
                CREATE TABLE IF NOT EXISTS director_reservations(
                    project TEXT, key TEXT, parent TEXT, costs TEXT, shot TEXT, problem TEXT,
                    state TEXT, evidence TEXT, PRIMARY KEY(project,key));
                CREATE TABLE IF NOT EXISTS director_runs(project TEXT PRIMARY KEY, report TEXT);
                CREATE TABLE IF NOT EXISTS director_runtime(project TEXT PRIMARY KEY, elapsed REAL);
                CREATE TABLE IF NOT EXISTS director_settlements(
                    project TEXT, parent TEXT, decision TEXT, evidence TEXT, at REAL,
                    PRIMARY KEY(project,parent), UNIQUE(project,decision));
                CREATE TABLE IF NOT EXISTS director_decisions(
                    decision_id TEXT PRIMARY KEY, project TEXT, observation TEXT, proposal TEXT,
                    state TEXT, result TEXT, updated REAL);
            """)
            store.db.execute(self.GRANT_SCHEMA)
            store.db.execute("INSERT OR IGNORE INTO director_budgets VALUES(?,?,?)",(project,canonical(policy.model_dump()),time.time()))
            store.db.execute("INSERT OR IGNORE INTO director_runtime VALUES(?,0)",(project,))
        row=store.db.execute("SELECT * FROM director_budgets WHERE project=?",(project,)).fetchone()
        self.policy=json.loads(row["policy"]);self.started=row["started"]
        self.tick=time.monotonic()

    def runtime(self):
        if self.preview:
            row=(self.store.db.execute("SELECT elapsed FROM director_runtime WHERE project=?",(self.project,)).fetchone()
                 if "director_runtime" in self.tables else None)
            return row[0] if row else 0
        with self.store.lock,self.store.db:
            now=time.monotonic();delta=max(0,now-self.tick);self.tick=now
            self.store.db.execute("UPDATE director_runtime SET elapsed=elapsed+? WHERE project=?",(delta,self.project))
            return self.store.db.execute("SELECT elapsed FROM director_runtime WHERE project=?",(self.project,)).fetchone()[0]

    def rows(self):
        if self.preview and "director_reservations" not in self.tables:return []
        with self.store.lock:
            return [dict(r) for r in self.store.db.execute("SELECT * FROM director_reservations WHERE project=?",(self.project,))]

    def grants(self):
        if self.preview and "director_budget_grants" not in self.tables:return []
        with self.store.lock:
            rows=self.store.db.execute("SELECT record FROM director_budget_grants WHERE project=? ORDER BY rowid",
                                       (self.project,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def effective_caps(self):
        # Preserve the original policy used to identify decisions and their receipts.
        caps=dict(self.policy)
        for grant in self.grants():
            caps.update(grant["approved"])
        caps.pop("max_runtime_seconds",None)
        caps["max_repairs_per_shot"]=min(2,caps["max_repairs_per_shot"])
        return caps

    def job_limit(self, settings):
        return self.effective_caps().get("max_jobs",settings.limits.max_jobs)

    def settled(self):
        if self.preview and "director_settlements" not in self.tables:return set()
        with self.store.lock:
            return {r[0] for r in self.store.db.execute(
                """SELECT s.parent FROM director_settlements s
                   JOIN director_reservations b ON b.project=s.project AND b.key=s.parent
                   JOIN director_reservations c ON c.project=s.project AND c.parent=s.parent
                      AND c.key=json_extract(s.evidence,'$.submitted')
                   JOIN director_decisions d ON d.project=s.project AND d.decision_id=s.decision
                   WHERE s.project=? AND b.parent IS NULL AND json_extract(b.costs,'$.model')=2
                     AND c.state='submitted' AND json_extract(c.costs,'$.model')=1
                     AND d.state='done' AND json_extract(d.proposal,'$.action')='adopt'
                     AND json_extract(d.result,'$.assessment.token')=json_extract(s.evidence,'$.assessment')
                     AND json_extract(s.evidence,'$.released_model')=1""", (self.project,))}

    def settle_adoption(self, parent, decision, adopted, folder):
        """Release only the unused decision of a completed two-call bundle."""
        if not parent or self.preview:return
        proof=folder/"program-decision.json"
        if not proof.is_file():return
        fixed=read_json(proof)
        if (fixed.get("policy")!="validated-adoption-v1" or fixed.get("new_model_calls")!=0
                or fixed.get("assessment")!=adopted["token"] or adopted["status"]!="accepted_agent"):
            return
        rid=adopted["evidence"]["review_job"]
        with self.store.lock,self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            if parent in self.settled():return
            row=self.store.db.execute("SELECT state,proposal,result FROM director_decisions WHERE project=? AND decision_id=?",
                                      (self.project,decision)).fetchone()
            if (not row or row["state"]!="done" or json.loads(row["proposal"])!=fixed["proposal"]
                    or fixed["proposal"]["action"]!="adopt" or json.loads(row["result"]).get("assessment")!=adopted):
                return
            review=self.store.get(rid)
            if (review["project_id"]!=self.project or review["kind"]!="director_review"
                    or review["state"]!="succeeded" or review["payload"]["source_job"]!=adopted["binding"]["job_id"]
                    or review["result"]["verdict"]["decision"]!="pass"):
                return
            rows=self.rows()
            owner=next((r for r in rows if r["key"]==parent and r["parent"] is None),None)
            children=[r for r in rows if r["parent"]==parent]
            if (not owner or not parent.startswith("bundle:") or
                    any(r["state"]!="submitted" for r in children)):return
            model=[r for r in children if json.loads(r["costs"]).get("model")]
            gpu=[r for r in children if json.loads(r["costs"]).get("gpu")]
            if (json.loads(owner["costs"]) not in (self.bundle_costs(False),self.bundle_costs(True))
                    or len(gpu)!=1 or not gpu[0]["key"].startswith("job:"+adopted["binding"]["job_id"]+":")
                    or len(model)!=1
                    or json.loads(model[0]["costs"])!={"model":1}
                    or not model[0]["key"].startswith(f"job:{rid}:{review['attempts']}:")):
                return
            evidence={"review":rid,"submitted":model[0]["key"],"assessment":adopted["token"],
                      "policy":fixed["policy"],"released_model":1,"operation_hash":digest(fixed)}
            self.store.db.execute("INSERT INTO director_settlements VALUES(?,?,?,?,?)",
                                  (self.project,parent,decision,canonical(evidence),time.time()))

    def snapshot(self):
        with self.store.lock:
            return self._snapshot(self.rows(), self.runtime())

    def _snapshot(self, rows, elapsed):
        roots=[r for r in rows if r["parent"] is None]
        used={k:sum(json.loads(r["costs"]).get(k,0) for r in roots) for k in ("model","gpu","repair")}
        gross=used.copy()
        released=len(self.settled())
        used["model"]-=released
        limits=self.effective_caps()
        parents={r["parent"] for r in rows if r["parent"] is not None}
        submitted={k:sum(json.loads(r["costs"]).get(k,0) for r in rows if r["state"]=="submitted" and r["key"] not in parents) for k in ("model","gpu")}
        rate=self.policy.get("estimated_model_call_cost")
        return {"reserved":used,"submitted":submitted,"limits":limits,
                "gross_reserved":gross,"released_model":released,
                "held":{k:used[k]-submitted[k] for k in submitted},
                "remaining":{k:max(0,limits[cap]-used[k]) for k,cap in
                             (("model","max_model_calls"),("gpu","max_gpu_tasks"),("repair","max_episode_repairs"))},
                "elapsed_seconds":round(elapsed,2),
                "estimated_cost":None if rate is None else round(used["model"]*rate,4),
                "actual_supplier_cost":None,"billing":"supplier billing is not inferred from reservations"}

    def reserve(self,key,costs,*,parent=None,shot="",problem=""):
        if self.preview:raise AgentError("预算预览不能派发请求")
        with self.store.lock,self.store.db:
            elapsed = self.runtime()
            self.store.db.execute("BEGIN IMMEDIATE")
            return self._reserve_locked(key,costs,elapsed,parent=parent,shot=shot,problem=problem)

    def _reserve_locked(self,key,costs,elapsed,*,parent=None,shot="",problem=""):
        """Called inside the reservation or strategy claim transaction. Never commit here."""
        shot=self.origin(shot)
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
            if parent in self.settled():allocated["model"]-=1
            consumed={k:sum(json.loads(r["costs"]).get(k,0) for r in rows if r["parent"]==parent) for k in costs}
            if any(consumed[k]+v>allocated.get(k,0) for k,v in costs.items()):
                fail("budget_bundle_exhausted","预留的候选复查预算已用尽",objects=[shot],evidence={"key":key,"parent":parent,"allocated":allocated,"consumed":consumed})
        else:
            snapshot=self._snapshot(rows,elapsed)
            used=snapshot["reserved"]
            caps={"model":snapshot["limits"]["max_model_calls"],"gpu":snapshot["limits"]["max_gpu_tasks"],"repair":self.policy["max_episode_repairs"]}
            if any(used[k]+v>caps[k] for k,v in costs.items()):
                fail("director_budget_exhausted","整集累计调用或返工预算不足",objects=[self.project,shot],actions=["inspect_budget"],evidence=snapshot)
            if costs.get("repair"):
                roots=[r for r in rows if r["parent"] is None]
                for field,value,cap in (("shot",shot,"max_repairs_per_shot"),("problem",problem,"max_repairs_per_problem")):
                    limit = min(2, self.policy[cap]) if field=="shot" else self.policy[cap]
                    if value and sum(json.loads(r["costs"]).get("repair",0) for r in roots if r[field]==value)+costs["repair"]>limit:
                        fail("director_repair_budget","该问题或镜头的累计返工达到上限",objects=[shot,problem])
        self.store.db.execute("INSERT INTO director_reservations VALUES(?,?,?,?,?,?,?,?)",(self.project,key,parent,canonical(costs),shot,problem,"reserved","{}"))
        return key

    def submitted(self,key,evidence=None):
        with self.store.lock,self.store.db:
            self.store.db.execute("UPDATE director_reservations SET state='submitted',evidence=? WHERE project=? AND key=?",(canonical(evidence or {}),self.project,key))

    def release_unsubmitted(self, key):
        """Release a root reservation whose job never passed Store.begin()."""
        if self.preview or not key:
            return
        with self.store.lock, self.store.db:
            self.store.db.execute(
                "DELETE FROM director_reservations WHERE project=? AND key=? AND state='reserved' AND parent IS NULL",
                (self.project, key))

    def release_orphaned_unsubmitted(self):
        """Clean up root job reservations left behind if a prior process died before Store.begin()."""
        if self.preview:
            return
        with self.store.lock, self.store.db:
            rows = self.store.db.execute(
                "SELECT key FROM director_reservations WHERE project=? AND state='reserved' AND parent IS NULL",
                (self.project,)).fetchall()
            for row in rows:
                parts = row["key"].split(":")
                if len(parts) != 3 or parts[0] not in {"job", "asr"}:
                    continue
                job = self.store.db.execute(
                    "SELECT state, attempts, prompt_id, result FROM jobs WHERE job_id=? AND project_id=?",
                    (parts[1], self.project)).fetchone()
                if job and job["state"] == "planned" and job["attempts"] == 0 and job["prompt_id"] is None and job["result"] is None:
                    self.store.db.execute(
                        "DELETE FROM director_reservations WHERE project=? AND key=? AND state='reserved' AND parent IS NULL",
                        (self.project, row["key"]))

    @staticmethod
    def bundle_key(operation):
        return "bundle:"+operation

    @staticmethod
    def bundle_costs(repair):
        return {"model":1, "gpu":1, "repair":int(repair)}

    def bundle(self,operation,*,repair=False,shot="",problem=""):
        return self.reserve(self.bundle_key(operation),self.bundle_costs(repair),shot=shot,problem=problem)

    def check_episode(self, settings, plan, *, voice_used=0, **options):
        options["max_jobs"]=self.job_limit(settings)
        estimate = check_episode_jobs(self.store,settings,plan,**options, funding=self.snapshot(),
                                      voice_used=voice_used)
        self.episode = (settings,plan,options)
        return estimate

    def redraw_blocker(self, voice_used, shot, *, replace_video=False):
        settings, plan, options = self.episode
        extra=2 if replace_video else 1
        spent=sum(json.loads(row["costs"]).get("repair",0) for row in self.rows()
                  if not row["parent"] and row["shot"]==self.origin(shot))
        limit=min(2,self.policy["max_repairs_per_shot"])
        if spent+extra>limit:
            return f"本镜已返工 {spent}/{limit} 次，本次还需 {extra} 次，超过单镜上限"
        left = self.snapshot()
        clean = check_episode_jobs(self.store,settings,plan,**options,funding=left,
                                   voice_used=voice_used,enforce=False)
        # A different frame needs a new grounded H3 instruction as well as the video review.
        calls = extra + int(replace_video)
        if clean["estimated_jobs"]+extra+calls > clean["max_jobs"]:
            return "保留后续制作任务后，整片任务额度不足"
        for key,name,need in (("gpu","GPU 任务",clean["gpu_tasks"]+extra),
                              ("model","模型调用",clean["model_calls"]+calls),
                              ("repair","整片返工",extra)):
            available=left["remaining"][key]
            if available < need:
                return f"{name}剩余 {available} 次，含后续制作需要 {need} 次"
        return ""

    def bind_revision(self, plan):
        """Move an admitted shot list to its cast-bound revision.

        Binding creates a new job registry, not a second production request.
        The episode estimate stays tied to its admission snapshot. All calls
        (including any extra casting decisions) consume the live ledger.
        """
        settings, _, options = self.episode
        jobs = check_episode_jobs(self.store, settings, plan, **options)
        self.episode = (settings, plan, options)
        return jobs

    @staticmethod
    def semantic_key(shot, input_hash):
        return "repair-semantic:"+digest([shot,input_hash])

    def repair_scope(self):
        _, plan, options = self.episode
        return digest([digest(plan.model_dump())[:20], {k:v for k,v in options.items() if k!="max_jobs"}])

    def export_batch(self, source, forecasts):
        """Combine rolled-back claims with the admitted work for this exact cut."""
        _, plan, _ = self.episode
        scope = self.repair_scope()
        prior = [f for row in self.rows() if (f:=json.loads(row["evidence"]).get("forecast"))
                 and f["scope"]==scope and f.get("export_source")==source]
        base = max([f["estimated_jobs"]-f["individual_jobs"] for f in forecasts]
                   + [f["estimated_jobs"] for f in prior])
        # The shared final checks occur once. A completed image's clip still
        # needs review, while its candidate and semantic calls are already held.
        jobs = Counter()
        for f in forecasts:
            jobs.update(f["repair_jobs"])
        for f in prior:
            jobs.update({k:v for k,v in f["repair_jobs"].items() if k in {"clip_review","upscale","upscale_review","speech_audit"}})
        return {"source":source, "scope":scope, "pending":[f["shot_id"] for f in forecasts],
                "estimated_jobs":base + sum(f["individual_jobs"] for f in forecasts),
                "visual":jobs["candidate_review"]+jobs["clip_review"]+jobs["upscale_review"]+len(plan.shots),
                "writing":jobs["prompt_semantic_review"], "asr":int(bool(jobs["speech_audit"])),
                "gpu":jobs["candidate"]+jobs["upscale"]}

    def _forecast_repair(self, shot, stage, decision, bundle, new_semantic, clip_origin=None):
        """Inside the strategy transaction, account for both the repair and its rechecks."""
        settings,plan,options = self.episode
        estimate = check_episode_jobs(self.store,settings,plan,**options)
        row = self.store.db.execute(
            "SELECT json_extract(observation,'$.origin_stage'), json_extract(observation,'$.evidence_ids[0]') "
            "FROM director_decisions WHERE project=? AND decision_id=?",
            (self.project,decision)).fetchone()
        origin = clip_origin["stage"] if clip_origin else row[0] if row else None
        # New output, independent visual review and (for prompt changes) semantic check.
        extra = {} if clip_origin else {"candidate":1, "candidate_review":1}
        if new_semantic:
            extra["prompt_semantic_review"]=1
        if origin in {"clip","export"}:
            extra.update(clip=1,clip_review=1)
            if stage=="video" and settings.upscale.enabled:
                extra.update(upscale=1,upscale_review=1)
        scope = self.repair_scope()
        individual = sum(extra.values())
        export_source = None
        if clip_origin and origin == "export":
            export_source = clip_origin["job"]
        elif origin == "export" and row[1]:
            checked = self.store.assessment(row[1])
            if checked and checked["binding"]["scope"] == "export_visual":
                export_source = checked["binding"]["job_id"]
        # All independent replacements on one immutable export share just
        # the next assembly, technical audit, audio and full segment checks.
        shared = export_source and self.store.db.execute(
            "SELECT 1 FROM director_reservations WHERE project=? AND json_extract(evidence,'$.forecast.scope')=? "
            "AND json_extract(evidence,'$.forecast.export_source')=? AND json_extract(evidence,'$.forecast.repair_jobs.export')=1",
            (self.project, scope, export_source)).fetchone()
        if origin == "export" and not shared:
            extra.update(export=1,delivery_audit=1,segment_reviews=len(plan.shots))
            if (not options.get("simulated") and not options.get("no_voice") and plan.dialogue
                    and settings.quality.asr_model):
                extra["speech_audit"]=1
        # Parallel shots can reserve before either worker registers the jobs.
        # Use the high-water mark, never add registered slots a second time.
        # An allowance change cannot reset the revision's high-water mark.
        prior = self.store.db.execute(
            "SELECT max(json_extract(evidence,'$.forecast.estimated_jobs')) FROM director_reservations "
            "WHERE project=? AND json_extract(evidence,'$.forecast.scope')=?",(self.project,scope)).fetchone()[0]
        projected = max(estimate["estimated_jobs"],prior or 0) + sum(extra.values())
        limit = estimate["max_jobs"]
        forecast = {"scope":scope,"export_source":export_source,"shot_id":shot,"revision":estimate["revision"],"repair_jobs":extra,"individual_jobs":individual,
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
                    costs = {"model":2, "repair":1} if stage == "clip" else self.bundle_costs(repair)
                    self._reserve_locked(bundle,costs,elapsed,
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
                        self._forecast_repair(shot,stage,decision,bundle,new_semantic,payload.get("clip_origin") if stage=="clip" else None)

            return claim(self.store,self.project,shot,stage,problems,payload,decision,rationale,
                         random_retry=random_retry,reserve=reserve_candidate)

    @staticmethod
    def origin(shot):
        return re.sub(r"(?:_p\d+)+$","",shot)
