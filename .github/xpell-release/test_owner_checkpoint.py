import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlparse

import coordinate
import release

NOW = 1700000000
HEAD = "a" * 40
NAMES = ["@xpell/" + name for name in (
    "first", "second", "third", "fourth", "fifth", "vibe", "seventh", "eighth", "ninth",
    "tenth", "eleventh", "twelfth"
)]


class OwnerCheckpointTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.journal = self.root / "journals" / ("a" * 64)
        self.tag = "xpell-2.1.0"
        self.index = {"auditTag":self.tag, "archives":[]}
        self.manifest = {"archivesInDependencyOrder":[]}
        self.config = {"manifestSHA256":"a"*64, "indexSHA256":"b"*64, "workers":[]}
        self.archives = {}
        self.metadata = {}
        self.published = set()
        self.posts = []
        self.queries = []
        self.bad_tarball = None
        self.hosted_xvibe = False
        self.xvibe_public = True
        self.interrupt_hosted_read = False
        vault = self.root / "vault/archives"
        vault.mkdir(parents=True)
        for name in NAMES:
            slug = name.split("/")[-1]
            repo = "example/" + slug
            data = json.dumps({"name":name, "version":"2.1.0", "license":"MIT",
                               "repository":{"url":"https://github.com/"+repo}}).encode()
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                entry = tarfile.TarInfo("package/package.json")
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
            archive = buf.getvalue()
            sha512 = release.digest(archive, "sha512")
            row = {"package":name, "version":"2.1.0", "filename":f"xpell-{slug}-2.1.0.tgz",
                   "bytes":len(archive), "sha256":release.digest(archive), "sha512":sha512,
                   "integrity":"sha512-"+base64.b64encode(bytes.fromhex(sha512)).decode(),
                   "distTags":{"latest":"2.0.0"}}
            (vault / row["filename"]).write_bytes(archive)
            self.archives[name] = archive
            self.metadata[name] = data
            self.index["archives"].append(row)
            self.manifest["archivesInDependencyOrder"].append({
                **row, "files":{"package.json":{"sha256":release.digest(data)}}})
            self.config["workers"].append({"package":name, "repository":repo})
        self.config["workers"][5]["method"] = "owner_attended"
        self.approval = {"manifestSHA256":self.config["manifestSHA256"], "indexSHA256":self.config["indexSHA256"],
                         "owner":release.APPROVER, "ownerStep":"@xpell/vibe", "vaultCommit":"e"*40,
                         "activationId":"b"*32, "deadlineEpoch":NOW+600, "workflowHeads":{
                             worker["repository"]:HEAD for worker in self.config["workers"] if worker["package"]!="@xpell/vibe"
                         }}
        self.manual = coordinate.attempt_dir(self.journal,5,self.index["archives"][5])
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("coordinate.ROOT",self.root))
        stack.enter_context(patch("coordinate.time.time",return_value=NOW))
        stack.enter_context(patch("coordinate.gh",side_effect=self.github))
        stack.enter_context(patch("coordinate.subprocess.check_output",side_effect=lambda command, **kwargs:
                                  {"node":release.NODE,"npm":release.NPM}[command[0]]))
        stack.enter_context(patch("coordinate.subprocess.run",side_effect=self.consumer))
        stack.enter_context(patch("release.read",side_effect=self.registry))

    def row(self, name):
        return self.index["archives"][NAMES.index(name)]

    def github(self, route, payload=None):
        self.queries.append(route)
        actor = {"login":release.APPROVER,"id":coordinate.ACTOR_ID}
        if route == "user":
            return actor
        _, owner, slug, *suffix = route.split("/")
        name = "@xpell/vibe" if slug == "xvibe" else "@xpell/" + slug
        if not self.hosted_xvibe:
            self.assertNotEqual(name,"@xpell/vibe")
        position = NAMES.index(name)
        repo = {"id":100+position, "full_name":owner+"/"+slug, "default_branch":"main"}
        if position == 5:
            repo.update(visibility="public" if self.xvibe_public else "private",private=not self.xvibe_public)
        workflow_id = 200+position
        run_id = 300+position
        if payload is not None:
            item = coordinate.attempt_dir(self.journal,position,self.row(name))
            attempt = json.loads((item/"attempt.json").read_text())
            self.assertEqual(attempt["inputs"],payload["inputs"])
            self.assertEqual(suffix,["actions","workflows",str(workflow_id),"dispatches"])
            if position > 5:
                if self.hosted_xvibe:
                    result = (self.manual/"hosted-result.json").read_bytes()
                    continuation = json.loads((self.manual/"hosted-continuation.json").read_text())
                    self.assertEqual(continuation["resultSHA256"],release.digest(result))
                    self.assertEqual(continuation["approvalRef"],"one conditional batch")
                else:
                    self.assertTrue((self.manual/"owner-continuation.json").exists())
                self.assertTrue((self.manual/"prefix.json").exists())
            self.posts.append(name)
            self.published.add(name)
            return {"workflow_run_id":run_id}
        if not suffix:
            return repo
        if suffix == ["branches","main"]:
            return {"protected":True,"commit":{"sha":HEAD}}
        if suffix[:2] == ["actions","workflows"]:
            return {"id":workflow_id,"state":"active","path":release.WORKFLOW}
        if suffix == ["actions","runs",str(run_id)]:
            if position == 6 and self.interrupt_hosted_read:
                self.interrupt_hosted_read = False
                raise release.StopRelease("GitHub response unavailable; do not repeat a dispatch")
            item = coordinate.attempt_dir(self.journal,position,self.row(name))
            attempt = json.loads((item/"attempt.json").read_text())
            return {"id":run_id,"workflow_id":workflow_id,"path":release.WORKFLOW,"head_sha":HEAD,"head_branch":"main",
                    "event":"workflow_dispatch","run_attempt":1,"actor":actor,"triggering_actor":actor,
                    "repository":repo,"head_repository":repo,"display_title":attempt["runTitle"],
                    "created_at":datetime.fromtimestamp(NOW,timezone.utc).isoformat(),"status":"completed",
                    "conclusion":"success","html_url":"https://example.invalid/run"}
        self.fail(f"Unexpected GitHub read: {route}")

    def distribution(self, name):
        row = self.row(name)
        slug = name.split("/")[-1]
        return {"integrity":row["integrity"],"tarball":f"{release.REGISTRY}/{name}/-/{slug}-2.1.0.tgz"}

    def registry(self, url, host, limit, headers=None, *, allow_missing=False):
        scope, slug, *rest = unquote(urlparse(url).path).strip("/").split("/")
        name = f"{scope}/{slug}"
        row = self.row(name)
        if rest and rest[0] == "-":
            archive = self.archives[name]
            return b"!" + archive[1:] if self.bad_tarball == name else archive
        exact = {"name":name,"version":row["version"],"dist":self.distribution(name)}
        if rest:
            return json.dumps(exact).encode() if name in self.published else None
        tags = dict(row["distTags"])
        versions = {}
        if name in self.published:
            tags[self.tag] = row["version"]
            versions[row["version"]] = exact
        return json.dumps({"name":name,"dist-tags":tags,"versions":versions}).encode()

    def consumer(self, command, *, cwd, **kwargs):
        if command[0] == "npm":
            self.assertEqual(command[:2],["npm","install"])
            self.assertIn("--ignore-scripts",command)
            deps = json.loads((cwd/"package.json").read_text())["dependencies"]
            lock = {"packages":{"":{}}}
            for name, version in deps.items():
                self.assertIn(name,self.published)
                location = "node_modules/" + name
                pkg = cwd / location / "package.json"
                pkg.parent.mkdir(parents=True)
                pkg.write_bytes(self.metadata[name])
                dist = self.distribution(name)
                lock["packages"][location] = {"version":version,"integrity":dist["integrity"],
                                              "resolved":dist["tarball"]}
            (cwd/"package-lock.json").write_text(json.dumps(lock))
        else:
            self.assertEqual(command[:2],["node","prefix-smoke.mjs"])

    def activate(self, **changes):
        approval = {**self.approval, **changes}
        return coordinate.activate(self.config,self.manifest,self.index,[{"matches":True}],approval)

    def pause(self):
        result = self.activate()
        self.assertEqual(result["status"],"awaiting-owner-step")
        self.assertEqual(result["position"],6)
        self.assertEqual(self.posts,NAMES[:5])
        self.assertTrue((self.manual/"owner-checkpoint.json").is_file())
        self.assertFalse((self.manual/"attempt.json").exists())
        self.checkpoint = result["checkpointSHA256"]
        return result

    def authorize(self, **changes):
        approval = {**self.approval, "checkpointSHA256":self.checkpoint,"approvalRef":"owner-attempt",
                    "freshLoginVerifiedEpoch":NOW, **changes}
        return coordinate.authorize_owner_step(self.config,self.index,self.journal,approval)

    def verify(self):
        return coordinate.verify_owner_step(self.config,self.manifest,self.index,self.journal)

    def continue_release(self, result, **changes):
        approval = {**self.approval, "checkpointSHA256":self.checkpoint, "resultSHA256":result["resultSHA256"],
                    "approvalRef":"owner-continuation","activationId":"c"*32, **changes}
        return coordinate.continue_after_owner_step(self.config,self.manifest,self.index,self.journal,approval)

    def host_batch(self, **changes):
        self.hosted_xvibe = True
        self.config["workers"][5]["repository"] = "xpell-ai/xvibe"
        approval = {**self.approval, "checkpointSHA256":self.checkpoint,"approvalRef":"one conditional batch",
                    "activationId":"c"*32,"continueOnVerifiedXVibe":True,
                    "workflowHeads":{worker["repository"]:HEAD for worker in self.config["workers"][5:]},**changes}
        return coordinate.resume_hosted_xvibe(self.config,self.manifest,self.index,self.journal,approval)

    def test_hosted_transition_preserves_checkpoint_and_binds_suffix_to_verified_result(self):
        self.pause()
        checkpoint = (self.manual/"owner-checkpoint.json").read_bytes()
        result = self.host_batch()
        self.assertEqual(result["status"],"verified-hosted-cohort")
        self.assertEqual(self.posts,NAMES)
        self.assertEqual((self.manual/"owner-checkpoint.json").read_bytes(),checkpoint)
        verification = json.loads((self.manual/"hosted-result.json").read_text())
        self.assertEqual(verification["checkpointSHA256"],self.checkpoint)
        self.assertEqual(verification["receiptSHA256"],release.digest((self.manual/"registry-readback.json").read_bytes()))
        self.assertEqual(verification["prefixSHA256"],release.digest((self.manual/"prefix.json").read_bytes()))
        self.assertEqual(result["resultSHA256"],release.digest((self.manual/"hosted-result.json").read_bytes()))
        self.assertFalse((self.manual/"owner-attempt.json").exists())
        with self.assertRaisesRegex(release.StopRelease,"no redispatch"):
            self.host_batch()
        with self.assertRaisesRegex(release.StopRelease,"already recorded"):
            self.authorize()

    def test_hosted_transition_requires_checkpoint_and_explicit_conditional_approval(self):
        self.pause()
        for changes in ({"checkpointSHA256":"c"*64},{"continueOnVerifiedXVibe":False},
                        {"activationId":self.approval["activationId"]},{"workflowHeads":{}}):
            with self.subTest(**changes),self.assertRaises(release.StopRelease):
                self.host_batch(**changes)
        self.assertEqual(self.posts,NAMES[:5])
        self.assertFalse((self.manual/"hosted-transition.json").exists())

    def test_hosted_transition_refuses_private_repository_and_existing_owner_intent(self):
        self.pause()
        self.xvibe_public = False
        with self.assertRaisesRegex(release.StopRelease,"public owning repository"):
            self.host_batch()
        self.xvibe_public = True
        self.authorize()
        with self.assertRaisesRegex(release.StopRelease,"no redispatch"):
            self.host_batch()
        self.assertEqual(self.posts,NAMES[:5])

    def test_hosted_transition_stops_before_suffix_on_xvibe_archive_mismatch(self):
        self.pause()
        self.bad_tarball = "@xpell/vibe"
        with self.assertRaisesRegex(release.StopRelease,"without redispatch"):
            self.host_batch()
        self.assertEqual(self.posts,NAMES[:6])
        self.assertFalse((self.manual/"hosted-result.json").exists())
        self.assertFalse((self.manual/"hosted-continuation.json").exists())
        with self.assertRaisesRegex(release.StopRelease,"no redispatch"):
            self.host_batch()

    def interrupted_hosted_batch(self):
        self.pause()
        self.interrupt_hosted_read = True
        with self.assertRaisesRegex(release.StopRelease,"without redispatch"):
            self.host_batch()
        self.assertEqual(self.posts,NAMES[:7])
        item = coordinate.attempt_dir(self.journal,6,self.index["archives"][6])
        self.assertTrue((item/"dispatch.json").is_file())
        self.assertFalse((item/"run.json").exists())
        approval = json.loads((self.manual/"hosted-transition.json").read_text())
        return item,approval

    def test_reconciled_hosted_status_read_can_continue_only_with_same_batch(self):
        item,approval = self.interrupted_hosted_batch()
        self.assertEqual(coordinate.reconcile(self.config,self.manifest,self.index,NAMES[6])["status"],
                         "verified-awaiting-owner")
        original_failure = (item/"unresolved.json").read_bytes()
        changed = {**approval,"activationId":"d"*32}
        with self.assertRaisesRegex(release.StopRelease,"approval or verified XVibe result changed"):
            coordinate.continue_hosted_after_read_failure(self.config,self.manifest,self.index,self.journal,changed)
        result = coordinate.continue_hosted_after_read_failure(self.config,self.manifest,self.index,self.journal,approval)
        self.assertEqual(result["status"],"verified-hosted-cohort")
        self.assertEqual(self.posts,NAMES)
        self.assertEqual((item/"unresolved.json").read_bytes(),original_failure)
        recorded = json.loads((item/"reconciliation/batch-continuation.json").read_text())
        self.assertEqual(recorded["runId"],306)
        self.assertEqual(recorded["xvibeResultSHA256"],result["resultSHA256"])
        with self.assertRaisesRegex(release.StopRelease,"complete verified prefix"):
            coordinate.continue_hosted_after_read_failure(self.config,self.manifest,self.index,self.journal,approval)
        self.assertEqual(self.posts,NAMES)

    def test_hosted_batch_refuses_tampered_reconciliation_and_does_not_redispatch(self):
        item,approval = self.interrupted_hosted_batch()
        coordinate.reconcile(self.config,self.manifest,self.index,NAMES[6])
        (item/"reconciliation/consumer/package-lock.json").write_text("{}")
        with self.assertRaisesRegex(release.StopRelease,"no verified successful reconciliation"):
            coordinate.continue_hosted_after_read_failure(self.config,self.manifest,self.index,self.journal,approval)
        self.assertEqual(self.posts,NAMES[:7])
        self.assertFalse((item/"reconciliation/batch-continuation.json").exists())

    def positive_verification(self):
        self.pause()
        self.assertEqual(self.authorize()["status"],"owner-attempt-recorded")
        self.published.add("@xpell/vibe")
        result = self.verify()
        self.assertEqual(result["status"],"verified-awaiting-owner")
        self.assertEqual(self.posts,NAMES[:5])
        self.assertFalse((self.manual/"prefix.json").exists())
        return result

    def test_pauses_for_one_owner_attempt_and_dispatches_suffix_after_separate_approval(self):
        result = self.positive_verification()
        with self.assertRaisesRegex(release.StopRelease,"already recorded"):
            self.authorize()
        with self.assertRaisesRegex(release.StopRelease,"already opened"):
            self.verify()
        with self.assertRaisesRegex(release.StopRelease,"no redispatch"):
            self.activate()
        self.continue_release(result)
        self.assertEqual(self.posts,NAMES[:5]+NAMES[6:])
        self.assertFalse(any("/vibe/" in route for route in self.queries))
        self.assertTrue((self.manual/"prefix.json").exists())
        with self.assertRaisesRegex(release.StopRelease,"no redispatch"):
            self.continue_release(result)
        self.assertEqual(len(self.posts),11)

    def test_rejects_wrong_method_position_and_mismatched_initial_approval(self):
        self.config["workers"][4]["method"] = "owner_attended"
        with self.assertRaisesRegex(release.StopRelease,"position six"):
            self.activate()
        self.config["workers"][4].pop("method")
        with self.assertRaisesRegex(release.StopRelease,"reviewed release methods"):
            self.activate(ownerStep=None)
        with self.assertRaisesRegex(release.StopRelease,"custody index"):
            self.activate(indexSHA256="z"*64)
        self.assertEqual(self.posts,[])

    def test_checkpoint_requires_matching_fresh_owner_approval(self):
        self.pause()
        for change in ({"freshLoginVerifiedEpoch":NOW-1}, {"checkpointSHA256":"x"*64},
                       {"vaultCommit":"f"*40}, {"deadlineEpoch":NOW}):
            with self.subTest(change=change), self.assertRaises(release.StopRelease):
                self.authorize(**change)
        self.assertFalse((self.manual/"owner-attempt.json").exists())
        with self.assertRaises(FileNotFoundError):
            self.verify()
        self.assertEqual(self.posts,NAMES[:5])

    def test_ambiguous_owner_attempt_cannot_be_repeated_or_resumed(self):
        self.pause()
        self.authorize()
        with patch("coordinate.readback",side_effect=release.StopRelease("registry did not converge")):
            result = self.verify()
        self.assertEqual(result["status"],"unresolved")
        with self.assertRaisesRegex(release.StopRelease,"already recorded"):
            self.authorize()
        with self.assertRaisesRegex(release.StopRelease,"already opened"):
            self.verify()
        with self.assertRaisesRegex(release.StopRelease,"is unresolved"):
            self.continue_release(result)
        self.assertEqual(self.posts,NAMES[:5])

    def test_owner_receipt_rejects_wrong_registry_bytes(self):
        self.pause()
        self.authorize()
        self.published.add("@xpell/vibe")
        self.bad_tarball = "@xpell/vibe"
        result = self.verify()
        self.assertEqual(result["status"],"unresolved")
        self.assertIn("checksum mismatch",result["reason"])
        self.assertFalse((self.manual/"owner-verification/prefix.json").exists())
        self.assertEqual(self.posts,NAMES[:5])

    def test_continuation_checks_fresh_approval_live_prefix_and_empty_suffix(self):
        result = self.positive_verification()
        for change in ({"activationId":self.approval["activationId"]},{"approvalRef":"owner-attempt"},
                       {"deadlineEpoch":NOW},{"resultSHA256":"x"*64}):
            with self.subTest(change=change), self.assertRaises(release.StopRelease):
                self.continue_release(result,**change)
        self.bad_tarball = "@xpell/first"
        with self.assertRaisesRegex(release.StopRelease,"checksum mismatch"):
            self.continue_release(result)
        self.bad_tarball = None
        later = coordinate.attempt_dir(self.journal,7,self.index["archives"][7])
        later.mkdir()
        with self.assertRaisesRegex(release.StopRelease,"later release attempt already exists"):
            self.continue_release(result)
        later.rmdir()
        self.published.add(NAMES[6])
        with self.assertRaisesRegex(release.StopRelease,"already visible"):
            self.continue_release(result)
        self.assertFalse((self.manual/"owner-continuation.json").exists())
        self.assertEqual(self.posts,NAMES[:5])

    def test_edited_prefix_evidence_cannot_clear_the_checkpoint(self):
        result = self.positive_verification()
        (self.manual/"owner-verification/prefix.json").write_text("{}")
        with self.assertRaisesRegex(release.StopRelease,"evidence changed"):
            self.continue_release(result)
        self.assertEqual(self.posts,NAMES[:5])

    def test_interrupted_continuation_remains_consumed_before_any_suffix_dispatch(self):
        result = self.positive_verification()
        with patch("coordinate.publish_cohort",side_effect=InterruptedError("process interrupted")):
            with self.assertRaises(InterruptedError):
                self.continue_release(result)
        self.assertTrue((self.manual/"owner-continuation.json").is_file())
        self.assertFalse(coordinate.attempt_dir(self.journal,6,self.index["archives"][6]).exists())
        with self.assertRaisesRegex(release.StopRelease,"no redispatch"):
            self.continue_release(result)
        self.assertEqual(self.posts,NAMES[:5])


if __name__ == "__main__":
    unittest.main()
