"""Single-operation reuse must never survive an edit, approval, or a new run."""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from manju_agent import store as registry
from manju_agent.acceptance import output_sha
from manju_agent.media import artifact
from manju_agent.store import Store
from manju_agent.util import AgentError, file_hash
from test_pipeline import temporary_workspace


class ReuseTests(unittest.TestCase):
    def test_shared_input_is_read_once_per_walk_and_both_edges_are_enforced(self):
        root=Path(self.enterContext(temporary_workspace()))
        store=Store(root/"data/state.db")
        self.addCleanup(store.close)
        def job(name, *parents):
            source=root/name
            source.write_bytes(name.encode())
            jid=store.ensure("project","revision","image",name,{},parents)
            store.update(jid,"succeeded",result={"files":[artifact(source)]})
            return jid
        original=job("source")
        a,b=job("left",original),job("right",original)
        end=job("export",a,b)
        expected=file_hash(root/"export")
        with patch.object(registry,"file_hash",wraps=file_hash) as reads:
            self.assertEqual(output_sha(store,end),expected)
            self.assertCountEqual([call.args[0].name for call in reads.call_args_list],
                                  ["source","left","right","export"])
        source=root/"source"
        store.gate(b,original,"bad-hash")
        self.assertFalse(store.reusable(end,invalidate=False))
        self.assertEqual(store.get(end)["state"],"succeeded")
        store.gate(b,original,file_hash(source))
        self.assertTrue(store.reusable(end))
        info=source.stat()
        source.write_bytes(b"edited")
        os.utime(source,ns=(info.st_atime_ns,info.st_mtime_ns))
        with self.assertRaises(AgentError):
            output_sha(store,end)
        self.assertEqual(store.get(end)["state"],"planned")

    def test_cycle_is_not_considered_a_shared_valid_input(self):
        root=Path(self.enterContext(temporary_workspace()))
        store=Store(root/"data/state.db")
        self.addCleanup(store.close)
        jid=store.ensure("p","v","image","s",{})
        source=root/"source"
        source.write_bytes(b"image")
        store.update(jid,"succeeded",result={"files":[artifact(source)]})
        store.ensure("p","v","image","s",{},[jid])
        with self.assertRaises(AgentError) as err:
            store.reusable(jid,invalidate=False)
        self.assertEqual(err.exception.problem["code"],"dependency_cycle")

    def harness(self):
        from test_director import Harness
        from manju_agent.offline_guard import forbid_inference
        self.enterContext(forbid_inference())
        h=Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(h.close)
        return h

    def test_temporary_evidence_damage_blocks_delivery_without_resetting_jobs(self):
        from manju_agent.workbench import Workbench
        from manju_agent import review_scope
        h=self.harness()
        self.assertEqual(h.run()["result_state"],"delivered")
        app=Workbench(h.root)
        with patch.object(review_scope,"workflows",wraps=review_scope.workflows) as manifests:
            self.assertTrue(app.snapshot()["output"])
            manifests.assert_called_once()
        store=h.p.store
        def jobs():
            return list(map(tuple,store.db.execute("SELECT job_id,state,attempts,updated FROM jobs ORDER BY job_id")))
        before=jobs()
        token=h.d.report["stage_results"]["s1"]["image"]["assessment"]
        frame=Path(store.assessment(token)["evidence"]["frames"][0]["path"])
        raw,info=frame.read_bytes(),frame.stat()
        frame.write_bytes(raw[:-1]+bytes([raw[-1]^1]))
        os.utime(frame,ns=(info.st_atime_ns,info.st_mtime_ns))
        broken=app.snapshot()
        self.assertFalse(broken["output"])
        self.assertFalse(broken["shots"][0].get("director_assessment"))
        self.assertEqual(jobs(),before)
        frame.write_bytes(raw)
        self.assertTrue(app.snapshot()["output"])
        self.assertEqual(jobs(),before)
        identity=next(i for i in app._plan().visual_identities if i.reference_lock)
        ref=identity.reference_lock.reference
        portrait=Path(store.library_asset(ref.asset_id,ref.version)["path"])
        original=portrait.read_bytes()
        portrait.write_bytes(b"changed")
        invalid=app.snapshot()
        self.assertFalse(invalid["output"])
        self.assertIn("参考失效",invalid["error"])
        self.assertTrue(invalid["casting_errors"])
        self.assertTrue(any(s["reference_error"] for s in invalid["shots"]))
        self.assertFalse(any(s.get("director_assessment") or s["clip"]
                             for s in invalid["shots"] if s["reference_error"]))
        portrait.write_bytes(original)
        self.assertTrue(app.snapshot()["output"])
        self.assertEqual(jobs(),before)
        export=store.get(h.d.report["delivery_job"])
        Path(export["result"]["path"]).write_bytes(b"changed")
        self.assertFalse(app.snapshot()["output"])
        self.assertEqual(jobs(),before)
        self.assertFalse(store.reusable(export["job_id"]))
        self.assertEqual(store.get(export["job_id"])["state"],"planned")

    def test_unrendered_shots_share_one_workflow_only_until_next_refresh(self):
        import sqlite3
        from manju_agent import workbench
        from manju_agent.models import Plan
        h=self.harness()
        h.run(keyframes_only=True)
        app=workbench.Workbench(h.root)
        plan=app._plan()
        self.assertTrue(plan.character_lock_enabled)
        for n in range(6):
            plan.shots.append(plan.shots[0].model_copy(deep=True,update={"shot_id":f"new{n}","dialogue_ids":[]}))
        app._save_plan(Plan.model_validate(plan.model_dump()))
        with patch.object(workbench,"Workflow",wraps=workbench.Workflow) as workflow, \
                patch.object(sqlite3,"connect",wraps=sqlite3.connect) as connect:
            for count in (1,2):
                data=app.snapshot()
                self.assertEqual(len(data["shots"]),len(plan.shots))
                self.assertFalse(data["director_current"] or data["output"])
                self.assertEqual((connect.call_count,workflow.call_count),(count,count))
        manifest=app.settings.local_path(h.root,app.settings.comfyui.reference_image_workflow)
        original,info=manifest.read_bytes(),manifest.stat()
        manifest.write_bytes(b"!"*len(original))
        os.utime(manifest,ns=(info.st_atime_ns,info.st_mtime_ns))
        damaged=app.snapshot()
        self.assertFalse(damaged["output"])
        self.assertTrue(all("工作流" in s["reference_error"] for s in damaged["shots"][2:]))
        manifest.write_bytes(original)
        self.assertFalse(any(s["reference_error"] for s in app.snapshot()["shots"]))
