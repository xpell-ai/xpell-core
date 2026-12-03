import base64
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

import coordinate
import release

NOW = 1700000000
HEAD = "a"*40
ACTIVATION = "b"*32
REPOSITORY = "xpell-ai/example"
ACTOR = {"login":release.APPROVER,"id":coordinate.ACTOR_ID}
REPO = {"id":71,"full_name":REPOSITORY,"default_branch":"main"}
WORKFLOW = {"id":72,"path":release.WORKFLOW,"state":"active"}
PACKAGE = "@xpell/example"
TAG = "xpell-2.1.0"
APPROVED = "d"*64


def utc(epoch):
    return datetime.fromtimestamp(epoch,timezone.utc).isoformat()


def package_fixture():
    data = json.dumps({"name":PACKAGE,"version":"2.1.0","license":"MIT",
                       "repository":{"url":"https://github.com/"+REPOSITORY+".git"}}).encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo("package/package.json")
        info.size = len(data)
        tar.addfile(info,io.BytesIO(data))
    archive = buffer.getvalue()
    return archive, {"package":PACKAGE,"version":"2.1.0","filename":"xpell-example-2.1.0.tgz",
                     "bytes":len(archive),"sha256":release.digest(archive),"sha512":release.digest(archive,"sha512"),
                     "integrity":"sha512-"+base64.b64encode(bytes.fromhex(release.digest(archive,"sha512"))).decode(),
                     "distTags":{"latest":"2.0.8","alpha":"2.0.0-alpha.1"}}, data


def git_run(**overrides):
    return {"id":170,"workflow_id":WORKFLOW["id"],"path":release.WORKFLOW+"@refs/heads/main",
            "head_sha":HEAD,"head_branch":"main","event":"workflow_dispatch","run_attempt":1,
            "actor":ACTOR,"triggering_actor":ACTOR,"repository":REPO,"head_repository":REPO,
            "display_title":"Sealed npm activation "+ACTIVATION,"created_at":utc(NOW+4),
            "status":"completed","conclusion":"timed_out","html_url":"https://example.invalid/run",
            **overrides}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        archive,self.row,self.package_json = package_fixture()
        archives = self.root/"vault/archives"
        archives.mkdir(parents=True)
        (archives/self.row["filename"]).write_bytes(archive)
        self.archive = archive
        self.posts = []
        self.gets = []
        self.run_candidates = [git_run()]
        self.dispatch_error = subprocess.TimeoutExpired(["gh","api"],40)
        self.dispatch_reply = {"workflow_run_id":170}
        self.workers = [{"package":PACKAGE,"repository":REPOSITORY}]
        self.config = {"workers":self.workers,"manifestSHA256":APPROVED}
        self.index = {"auditTag":TAG,"archives":[self.row]}
        self.manifest = {"archivesInDependencyOrder":[{
            **self.row,"files":{"package.json":{"sha256":release.digest(self.package_json)}}}]}
        self.approval = {"manifestSHA256":APPROVED,"owner":release.APPROVER,"vaultCommit":"e"*40,
                         "activationId":ACTIVATION,"deadlineEpoch":NOW+600,"workflowHeads":{REPOSITORY:HEAD}}
        self.journal = self.root/"journals"/APPROVED
        self.item = self.journal/"01-example"
        self.recovery = self.item/"reconciliation"

    def gh(self, route, payload=None):
        if payload is not None:
            self.posts.append((route,payload))
            record = json.loads((self.item/"attempt.json").read_text())
            self.assertEqual(record["inputs"],payload["inputs"])
            self.assertEqual(record["head"],HEAD)
            self.assertEqual(record["inputs"]["dispatch_epoch"],str(NOW))
            if self.dispatch_error:
                raise self.dispatch_error
            return self.dispatch_reply
        self.gets.append(route)
        if route=="user":
            return ACTOR
        if "/runs?" in route:
            return {"total_count":len(self.run_candidates),"workflow_runs":self.run_candidates}
        if route.endswith("/runs/170"):
            return git_run()
        if "/actions/workflows/" in route:
            return WORKFLOW
        if route.endswith("/branches/main"):
            return {"protected":True,"commit":{"sha":HEAD}}
        if route=="repos/"+REPOSITORY:
            return REPO
        self.fail(f"unexpected GitHub route {route}")

    def activate(self):
        with patch("coordinate.ROOT",self.root), patch("coordinate.gh",side_effect=self.gh), \
             patch("coordinate.subprocess.check_output",side_effect=[release.NODE,release.NPM]), \
             patch("coordinate.time.time",return_value=NOW), patch("coordinate.packument",return_value=None):
            coordinate.activate(self.config,self.manifest,self.index,[{"matches":True}],self.approval)

    def pending(self):
        with self.assertRaisesRegex(release.StopRelease,"without redispatch"):
            self.activate()
        self.assertEqual(len(self.posts),1)

    def registry(self,url,host,limit,headers=None,*,allow_missing=False):
        dist = {"integrity":self.row["integrity"],"tarball":release.REGISTRY+"/@xpell/example/-/example-2.1.0.tgz"}
        exact = {"name":PACKAGE,"version":"2.1.0","dist":dist}
        tags = {**self.row["distTags"],TAG:"2.1.0"}
        if url.endswith("/-/example-2.1.0.tgz"):
            return self.archive
        if url.endswith("/2.1.0"):
            return json.dumps(exact).encode()
        return json.dumps({"name":PACKAGE,"dist-tags":tags,"versions":{"2.1.0":exact}}).encode()

    def consumer(self,command,**kwargs):
        dest = kwargs["cwd"]
        if command[:2] == ["npm","install"]:
            self.assertIn("--ignore-scripts",command)
            npm_home = Path(kwargs["env"]["HOME"])
            self.assertTrue(npm_home.is_dir())
            pkg = dest/"node_modules"/PACKAGE/"package.json"
            pkg.parent.mkdir(parents=True)
            pkg.write_bytes(self.package_json)
            dist = release.REGISTRY+"/@xpell/example/-/example-2.1.0.tgz"
            (dest/"package-lock.json").write_text(json.dumps({"packages":{"":{},"node_modules/"+PACKAGE:
                {"version":"2.1.0","resolved":dist,"integrity":self.row["integrity"]}}}))
        else:
            self.assertEqual(command[:2],["node", "prefix-smoke.mjs"])

    def recover(self, registry=None):
        with patch("coordinate.ROOT",self.root), patch("coordinate.gh",side_effect=self.gh), \
             patch("release.read",side_effect=registry or self.registry), \
             patch("coordinate.subprocess.run",side_effect=self.consumer):
            return coordinate.reconcile(self.config,self.manifest,self.index,PACKAGE)

    def test_lost_response_recovers_accepted_write_without_dispatching_again(self):
        self.pending()
        self.assertFalse((self.item/"dispatch.json").exists())
        self.assertTrue((self.item/"unresolved.json").is_file())
        result = self.recover()
        self.assertEqual(result["status"],"verified-awaiting-owner")
        self.assertEqual(json.loads((self.recovery/"run.json").read_text())["id"],170)
        self.assertEqual(json.loads((self.recovery/"prefix.json").read_text())["verifiedFiles"],1)
        self.assertFalse((self.item/"prefix.json").exists())
        self.assertTrue(any("head_sha="+HEAD in route and "workflows/72" in route for route in self.gets))
        self.assertEqual(len(self.posts),1)
        with self.assertRaisesRegex(release.StopRelease,"no redispatch"):
            self.activate()
        with self.assertRaisesRegex(release.StopRelease,"already opened"):
            self.recover()
        self.assertEqual(len(self.posts),1)

    def test_missing_or_ambiguous_run_cannot_clear_attempt_even_if_registry_matches(self):
        for candidates in ([], [git_run(),git_run(id=171)]):
            with self.subTest(candidates=len(candidates)), tempfile.TemporaryDirectory() as isolated:
                old_root = self.root
                try:
                    self.root = Path(isolated)
                    self.journal = self.root/"journals"/APPROVED
                    self.item = self.journal/"01-example"
                    self.recovery = self.item/"reconciliation"
                    archives = self.root/"vault/archives"
                    archives.mkdir(parents=True)
                    (archives/self.row["filename"]).write_bytes(self.archive)
                    self.posts.clear()
                    self.run_candidates = candidates
                    self.pending()
                    result = self.recover()
                    self.assertEqual(result["status"],"unresolved")
                    self.assertEqual(result["errors"][0]["stage"],"run-identity")
                    self.assertTrue((self.recovery/"prefix.json").is_file())
                    self.assertEqual(len(self.posts),1)
                finally:
                    self.root = old_root
                    self.journal = self.root/"journals"/APPROVED
                    self.item = self.journal/"01-example"
                    self.recovery = self.item/"reconciliation"

    def test_known_failed_run_uses_exact_returned_id_and_requires_owner(self):
        self.dispatch_error = None
        self.pending()
        result = self.recover()
        self.assertEqual(result["status"],"verified-awaiting-owner")
        run = json.loads((self.recovery/"run.json").read_text())
        self.assertEqual(run["conclusion"],"timed_out")
        self.assertEqual(len(self.posts),1)

    def test_missing_dispatch_id_recovers_through_the_workflow_run_list(self):
        self.dispatch_error = None
        self.dispatch_reply = {}
        self.pending()
        self.assertFalse((self.item/"dispatch.json").exists())
        self.assertEqual(self.recover()["status"],"verified-awaiting-owner")
        self.assertEqual(len(self.posts),1)

    def test_rerun_and_wrong_triggering_actor_fail_run_identity(self):
        self.pending()
        attempt = json.loads((self.item/"attempt.json").read_text())
        for changed in (git_run(run_attempt=2),git_run(triggering_actor={"login":"other","id":2})):
            with self.subTest(changed=changed), self.assertRaises(release.StopRelease):
                coordinate.verify_run(attempt,changed)

    def test_initial_incomplete_identity_is_rechecked_without_dispatching(self):
        self.pending()
        attempt = json.loads((self.item/"attempt.json").read_text())
        partial = git_run(status="queued",triggering_actor=None,head_repository=None)
        with patch("coordinate.gh",side_effect=[partial,git_run()]) as api, \
             patch("coordinate.time.time",return_value=NOW), patch("coordinate.time.sleep") as sleep:
            observed = coordinate.await_run(attempt,170,NOW+600)
        self.assertEqual(observed["id"],170)
        self.assertEqual(api.call_count,2)
        sleep.assert_called_once_with(2)
        self.assertEqual(len(self.posts),1)

    def test_active_workflow_name_placeholder_waits_for_exact_activation_title(self):
        self.pending()
        attempt = json.loads((self.item/"attempt.json").read_text())
        name = coordinate.WORKFLOW_DISPLAY_NAME
        queued = git_run(status="queued",display_title=name,name=name)
        with patch("coordinate.gh",side_effect=[queued,git_run()]) as api, \
             patch("coordinate.time.time",return_value=NOW), patch("coordinate.time.sleep"):
            self.assertEqual(coordinate.await_run(attempt,170,NOW+600)["id"],170)
        self.assertEqual(api.call_count,2)
        for status,title in (("completed",name),("queued","Sealed npm activation other")):
            with self.subTest(status=status,title=title), \
                 self.assertRaisesRegex(release.StopRelease,"differs in: display_title"):
                coordinate.verify_run(attempt,git_run(status=status,display_title=title,name=title),allow_pending=True)

    def test_transient_status_read_retries_only_the_already_dispatched_run(self):
        self.pending()
        attempt = json.loads((self.item/"attempt.json").read_text())
        with patch("coordinate.gh",side_effect=[coordinate.GitHubReadUnavailable(),git_run()]) as api, \
             patch("coordinate.time.time",return_value=NOW), patch("coordinate.time.sleep"):
            self.assertEqual(coordinate.await_run(attempt,170,NOW+600)["id"],170)
        self.assertTrue(all(call.args[0].endswith("/runs/170") and len(call.args)==1 for call in api.call_args_list))
        self.assertEqual(len(self.posts),1)

    def test_unavailable_status_reads_stop_after_three_retries(self):
        self.pending()
        attempt = json.loads((self.item/"attempt.json").read_text())
        with patch("coordinate.gh",side_effect=coordinate.GitHubReadUnavailable) as api, \
             patch("coordinate.time.time",return_value=NOW), patch("coordinate.time.sleep"), \
             self.assertRaises(coordinate.GitHubReadUnavailable):
            coordinate.await_run(attempt,170,NOW+600)
        self.assertEqual(api.call_count,4)
        self.assertEqual(len(self.posts),1)

    def test_missing_fields_in_a_completed_run_fail_with_safe_diagnostics(self):
        self.pending()
        attempt = json.loads((self.item/"attempt.json").read_text())
        with self.assertRaisesRegex(release.StopRelease,r"triggering_actor\.login, triggering_actor\.id"):
            coordinate.verify_run(attempt,git_run(triggering_actor=None),allow_pending=True)

    def test_present_identity_drift_is_rejected_even_if_other_fields_are_pending(self):
        self.pending()
        attempt = json.loads((self.item/"attempt.json").read_text())
        wrong = git_run(status="queued",triggering_actor=None,head_sha="untrusted_value")
        with self.assertRaisesRegex(release.StopRelease,r"differs in: head_sha$"):
            coordinate.verify_run(attempt,wrong,allow_pending=True)

    def test_incomplete_run_identity_retry_is_bounded(self):
        self.pending()
        attempt = json.loads((self.item/"attempt.json").read_text())
        partial = git_run(status="in_progress",head_repository=None)
        with patch("coordinate.gh",return_value=partial), \
             patch("coordinate.time.time",side_effect=[NOW,NOW,NOW,NOW,NOW+46,NOW+46]), \
             patch("coordinate.time.sleep"), \
             self.assertRaisesRegex(release.StopRelease,"incomplete workflow run identity"):
            coordinate.await_run(attempt,170,NOW+600)

    def test_active_candidate_stays_unresolved_after_registry_verification(self):
        self.pending()
        self.run_candidates = [git_run(status="in_progress",conclusion=None)]
        result = self.recover()
        self.assertEqual(result["status"],"unresolved")
        self.assertEqual(result["errors"][0]["detail"],"correlated workflow run is still active")
        self.assertTrue((self.recovery/"prefix.json").is_file())
        self.assertEqual(len(self.posts),1)

    def test_tag_drift_keeps_attempt_unresolved_before_prefix(self):
        self.pending()

        def changed(url,*args,**kwargs):
            data = json.loads(self.registry(url,*args,**kwargs))
            data["dist-tags"]["latest"] = "2.1.0"
            return json.dumps(data).encode()

        result = self.recover(changed)
        self.assertEqual(result["status"],"unresolved")
        self.assertIn("existing dist-tags changed",result["errors"][0]["detail"])
        self.assertFalse((self.recovery/"prefix.json").exists())
        self.assertEqual(len(self.posts),1)

    def test_recovery_cannot_race_active_coordinator(self):
        self.pending()
        with coordinate.journal_lock(self.journal):
            with self.assertRaisesRegex(release.StopRelease,"another process"):
                self.recover()
        self.assertFalse(self.recovery.exists())
        self.assertEqual(len(self.posts),1)


class BudgetTests(unittest.TestCase):
    def deadline(self,sent,ends):
        with patch("release.time.time",return_value=NOW),patch("release.time.monotonic",return_value=100.0):
            return release.prewrite_deadline({"dispatch_epoch":str(sent),"deadline_epoch":str(ends)})

    def test_queue_and_shorter_activation_expiry_reduce_reserve(self):
        self.assertEqual(self.deadline(NOW-200,NOW+800),170.0)
        self.assertEqual(self.deadline(NOW-20,NOW+240),130.0)
        for sent,ends in ((NOW-270,NOW+800),(NOW-2,NOW+210),(NOW+5,NOW+400)):
            with self.subTest(sent=sent,ends=ends), self.assertRaises(release.StopRelease):
                self.deadline(sent,ends)

    def worker_inputs(self,sent):
        return {"mode":"publish","dispatch_epoch":str(sent),"deadline_epoch":str(NOW+800),
                "vault_commit":"e"*40,"workflow_commit":HEAD,"activation_id":ACTIVATION}

    def worker_fixture(self,root):
        raw,row,_ = package_fixture()
        index = json.dumps({"manifestSHA256":APPROVED,"archives":[row],"auditTag":TAG}).encode()
        config = root/"approval.json"
        config.write_text(json.dumps({"releaseEnabled":True,"repository":REPOSITORY,"privateRepository":False,
                          "package":PACKAGE,"indexSHA256":release.digest(index),"manifestSHA256":APPROVED,
                          "vaultBindingSHA256":"a"*64}))
        event = root/"event.json"
        event.write_text(json.dumps({"sender":ACTOR,"repository":{"private":False}}))
        env = {"GITHUB_EVENT_PATH":str(event),"GITHUB_REPOSITORY":REPOSITORY,"GITHUB_REF":"refs/heads/main",
               "GITHUB_REF_PROTECTED":"true",
               "GITHUB_WORKFLOW_REF":f"{REPOSITORY}/{release.WORKFLOW}@refs/heads/main","GITHUB_SHA":HEAD,
               "GITHUB_EVENT_NAME":"workflow_dispatch","GITHUB_RUN_ATTEMPT":"1","GITHUB_ACTOR":release.APPROVER,
               "GITHUB_TRIGGERING_ACTOR":release.APPROVER,"XPELL_VAULT_BINDING":"fixture-binding",
               "XPELL_VAULT_TOKEN":"fixture"}
        return config,env,index,raw

    def test_queue_exhaustion_stops_before_any_custody_read(self):
        with tempfile.TemporaryDirectory() as work:
            config,env,_,_ = self.worker_fixture(Path(work))
            with patch("release.time.time",return_value=NOW),patch("release.verify_vault_binding") as binding, \
                 patch("release.subprocess.run") as publish:
                with self.assertRaisesRegex(release.StopRelease,"insufficient time"):
                    release.worker(config,self.worker_inputs(NOW-271),env)
                binding.assert_not_called()
                publish.assert_not_called()

    def test_unprotected_worker_stops_before_custody(self):
        with tempfile.TemporaryDirectory() as work:
            config,env,_,_ = self.worker_fixture(Path(work))
            env["GITHUB_REF_PROTECTED"] = "false"
            with patch("release.verify_vault_binding") as binding:
                with self.assertRaisesRegex(release.StopRelease,"outside the approved"):
                    release.worker(config,self.worker_inputs(NOW),env)
                binding.assert_not_called()

    def test_running_prewrite_work_is_interrupted_and_never_publishes(self):
        with tempfile.TemporaryDirectory() as work:
            config,env,_,_ = self.worker_fixture(Path(work))
            with patch("release.time.time",return_value=NOW), \
                 patch("release.prewrite_deadline",side_effect=lambda *_:time.monotonic()+0.025), \
                 patch("release.verify_vault_binding",return_value="example/vault"), \
                 patch("release.vault_file",side_effect=lambda *args:time.sleep(0.15)), \
                 patch("release.subprocess.run") as publish:
                with self.assertRaisesRegex(release.StopRelease,"pre-write budget expired"):
                    release.worker(config,self.worker_inputs(NOW),env)
                publish.assert_not_called()

    def test_worker_with_reserve_uses_one_bounded_publish(self):
        with tempfile.TemporaryDirectory() as work:
            config,env,custody,archive = self.worker_fixture(Path(work))
            with patch("release.time.time",return_value=NOW),patch("release.vault_file",side_effect=[custody,archive]), \
                 patch("release.verify_vault_binding",return_value="example/vault") as binding, \
                 patch("release.packument"),patch("release.read_claims"), \
                 patch("release.subprocess.check_output",side_effect=[release.NODE,release.NPM]), \
                 patch("release.subprocess.run") as publish:
                release.worker(config,self.worker_inputs(NOW),env)
                binding.assert_called_once_with("fixture-binding","fixture","a"*64)
                publish.assert_called_once()
                self.assertEqual(publish.call_args.kwargs["timeout"],180)
                self.assertIn("--fetch-retries=0",publish.call_args.args[0])
                self.assertNotIn("XPELL_VAULT_BINDING",publish.call_args.kwargs["env"])
                self.assertNotIn("XPELL_VAULT_TOKEN",publish.call_args.kwargs["env"])

    def test_readback_polls_at_most_once_per_minute_for_fifteen_minutes(self):
        clock=[0.0]
        samples=[]
        def sample(*args):
            samples.append(clock[0])
            if len(samples)==2:
                raise release.ReadUnavailable("fixture HTTP 503")
            return None
        def advance(seconds):
            clock[0]+=seconds
        with patch("release.time.monotonic",side_effect=lambda:clock[0]),patch("release.time.sleep",side_effect=advance), \
             patch("release.packument",side_effect=sample):
            with self.assertRaisesRegex(release.StopRelease,"did not converge"):
                release.readback({"package":PACKAGE},TAG,Path("fixture"))
        self.assertEqual(samples,list(range(0,900,60)))
        self.assertEqual(clock[0],900)
