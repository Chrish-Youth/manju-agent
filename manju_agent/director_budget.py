"""Project-wide, transactional reservations; revisions and restarts do not reset caps."""
import json
import time
import re
from .util import canonical, digest
from .diagnostics import fail


class Budget:
    def __init__(self, store, project, policy):
        self.store,self.project=store,project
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
            rows=self.rows();roots=[r for r in rows if r["parent"] is None]
            used={k:sum(json.loads(r["costs"]).get(k,0) for r in roots) for k in ("model","gpu","repair")}
            submitted={k:sum(json.loads(r["costs"]).get(k,0) for r in rows if r["state"]=="submitted" and (r["parent"] is not None or not any(c["parent"]==r["key"] for c in rows))) for k in ("model","gpu")}
            rate=self.policy.get("estimated_model_call_cost")
            return {"reserved":used,"submitted":submitted,"limits":self.policy,
                    "elapsed_seconds":round(self.runtime(),2),
                    "estimated_cost":None if rate is None else round(used["model"]*rate,4),
                    "actual_supplier_cost":None,"billing":"supplier billing is not inferred from reservations"}

    def reserve(self,key,costs,*,parent=None,shot="",problem=""):
        shot=self.origin(shot)
        with self.store.lock,self.store.db:
            if self.runtime()>self.policy["max_runtime_seconds"]:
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
                used=self.snapshot()["reserved"]
                caps={"model":self.policy["max_model_calls"],"gpu":self.policy["max_gpu_tasks"],"repair":self.policy["max_episode_repairs"]}
                if any(used[k]+v>caps[k] for k,v in costs.items()):
                    fail("director_budget_exhausted","整集累计调用或返工预算不足",objects=[self.project,shot],actions=["inspect_budget"],evidence=self.snapshot())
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

    def bundle(self,operation,*,repair=False,shot="",problem=""):
        # Generation, its visual review and the next director decision are held
        # together. Failed reviews cannot consume the reserved follow-up elsewhere.
        return self.reserve("bundle:"+operation,{"model":2,"gpu":1,"repair":int(repair)},shot=shot,problem=problem)

    @staticmethod
    def origin(shot):
        return re.sub(r"(?:_p\d+)+$","",shot)
