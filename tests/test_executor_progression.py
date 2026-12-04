"""Verify provider receipts and accepted Git progression across the CPU executor boundary."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from arc_lab import launcher, patch_executor, token_usage, worker_environment
from arc_lab.accepted_tip import AcceptedTip
from arc_lab.role_profiles import selection
from campaigns.jev import accepted_arity, commission, product_worker, worker_task


class Progression(unittest.TestCase):
    def test_structured_edits_independent_grade_before_promotion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subprocess.run(["git","init","-q",repo],check=True)
            def git(*args):
                return subprocess.check_output(["git","-C",repo,*args]).decode().strip()
            (repo/"src").mkdir()
            source = product_worker.ANCHOR + "Ok(())\n}\n"
            (repo/product_worker.PATH).write_text(source)
            git("add",".")
            git("-c","user.name=Fixture","-c","user.email=fixture@invalid","commit","-qm","base")
            origin=git("rev-parse","HEAD")
            db=sqlite3.connect(root/"meter")
            campaign,_ = token_usage.campaign_scope(db,100)
            accepted=root/"accepted"
            store=AcceptedTip(accepted/campaign,repo,origin)
            revision,_=accepted_arity.profiles()
            worker_environment.initialize(store.db,revision)
            registry=root/"executors.json"
            registry.write_text(json.dumps(dict(version=1,environments={revision:"k3s"})))
            profile=dict(selection("worker"),backend="codex-snapshot")
            guard='if std::env::args().count() != 2 { return Err("usage".into()); }'
            expected=source.replace("Ok(())",guard+"\nOk(())")
            edits=dict(path=product_worker.PATH,edits=[dict(old="Ok(())",new=guard+"\nOk(())")])
            def provider(argv,packet,record,**kwargs):
                self.assertIn("--source-edits-v1",argv)
                self.assertNotIn("--snapshot-v1",argv)
                events=[dict(type="thread.started",thread_id="synthetic-provider"),dict(type="turn.started"),
                        dict(type="item.completed",item=dict(type="agent_message",text=json.dumps(edits))),
                        dict(type="turn.completed",usage=dict(input_tokens=7,output_tokens=3))]
                return subprocess.CompletedProcess(argv,0,stdout="\n".join(map(json.dumps,events)).encode())
            def dispatch(op,payload,path):
                container=patch_executor.objects(op,payload)["spec"]["template"]["spec"]["containers"][0]
                return json.loads(subprocess.check_output(container["command"]+container["args"],timeout=5))
            def independent(files,vendor):
                self.assertEqual(files[product_worker.PATH].decode(),expected)
                return "surplus_rejected_before_open"
            state=root/"worker"
            state.mkdir()
            from arc_lab import limit_policy
            limit_policy.configure(db,"soft",100)
            limit_policy.begin(db,"fixture","jev-cli-arity","offline fixture",100)
            with patch.dict(os.environ,ARC_JEV_PRODUCT_REPO=str(repo),ARC_WORKER_EXECUTORS_FILE=str(registry),
                            ARC_WORKER_EXECUTORS_SHA256=patch_executor.digest(registry.read_bytes())), \
                 patch.object(product_worker,"REV",origin),patch.object(product_worker,"vendor_files",return_value={}), \
                 patch.object(product_worker,"check",side_effect=independent) as grade, \
                 patch.object(launcher,"execute",side_effect=provider) as model,patch.object(patch_executor,"preflight"), \
                 patch.object(patch_executor,"kubernetes",side_effect=dispatch) as transport:
                result=worker_task.run_task(state,db,100,profile,commission.plan,task="jev-cli-arity",
                                            task_id="fixture",launch_check=lambda *_:None,accepted_directory=accepted)
                self.assertEqual(result["artifact"]["candidate"],store.tip())
                self.assertNotEqual(store.tip(),origin)
                self.assertEqual(result["artifact"]["parent"],origin)
                self.assertEqual((grade.call_count,model.call_count,transport.call_count),(1,1,1))
                self.assertEqual(token_usage.summary(db)["known_tokens"],10)
                with self.assertRaises(FileExistsError):
                    worker_task.run_task(state,db,100,profile,commission.plan,task="jev-cli-arity",
                                         task_id="fixture",launch_check=lambda *_:None,accepted_directory=accepted)
                self.assertEqual(model.call_count,1)
            store.db.close()
            db.close()
