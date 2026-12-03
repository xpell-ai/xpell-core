import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import coordinate
from release import APPROVER, StopRelease, digest
from test_release_recovery import NOW

CORE = "@xpell/core"
REPO = "xpell-ai/xpell-core"
TAG = "xpell-2.1.0"
MANIFEST = "d"*64
INDEX = "c"*64
VAULT = "e"*40
FAILED_RUN = 170
CUSTODY_STEP = "Verify custody, identity, and registry state, then publish once"
CUSTODY_ERROR = "Release stopped (StopRelease): api.github.com returned HTTP 401"


class CoreReleaseActivationTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        original = self.root/"journals"/MANIFEST
        self.item = original/"01-core"
        self.item.mkdir(parents=True)
        (original/".lock").touch()
        self.recovery = self.root/"recoveries"/MANIFEST
        attempt = {"version":1,"manifestSHA256":MANIFEST,"package":CORE,"repo":REPO,
                   "inputs":{"mode":"publish","vault_commit":VAULT,"activation_id":"b"*32}}
        attempt_path = self.item/"attempt.json"
        attempt_path.write_text(json.dumps(attempt))
        (self.item/"dispatch.json").write_text(json.dumps({"workflow_run_id":FAILED_RUN}))
        (self.item/"unresolved.json").write_text(json.dumps({"status":"unresolved"}))
        self.original = {p:p.read_bytes() for p in original.rglob("*") if p.is_file()}
        self.workers = [{"method":"github_actions","repository":REPO} for _ in range(12)]
        self.workers[5]["method"] = "owner_attended"
        archives = [{"package":f"@xpell/{i}","version":"2.1.0"} for i in range(12)]
        archives[0]["package"] = CORE
        archives[5]["package"] = "@xpell/vibe"
        self.config = {"workers":self.workers,"manifestSHA256":MANIFEST,"indexSHA256":INDEX}
        self.index = {"archives":archives,"auditTag":TAG}
        self.approval = {"owner":APPROVER,"manifestSHA256":MANIFEST,"indexSHA256":INDEX,"vaultCommit":VAULT,
                         "deadlineEpoch":NOW+600,"activationId":"a"*32,"approvalRef":"explicit recovery",
                         "originalAttemptSHA256":digest(attempt_path.read_bytes()),"failedRunId":FAILED_RUN,
                         "ownerStep":"@xpell/vibe"}
        self.run = {"id":FAILED_RUN,"status":"completed","conclusion":"failure"}

    def recovery_call(self, *, readback=None, approval=None):
        with patch("coordinate.ROOT",self.root), patch("coordinate.time.time",return_value=NOW), \
             patch("coordinate.verify_owner_runtime"), patch("coordinate.core_prepublish_failure",return_value=self.run), \
             patch("coordinate.preflight_workers",return_value={REPO:(71,72)}), patch("coordinate.read",return_value=readback), \
             patch("coordinate.publish_cohort",return_value={"status":"awaiting-owner-step"}) as publish:
            result = coordinate.recover_core(self.config,{},self.index,[{"matches":True}],approval or self.approval)
        return result, publish

    def test_one_recovery_records_its_origin_and_preserves_the_failed_journal(self):
        result,publish = self.recovery_call()
        self.assertEqual(result["status"],"awaiting-owner-step")
        self.assertEqual(publish.call_args.args[4],self.recovery)
        evidence=json.loads((self.recovery/"recovery.json").read_text())
        self.assertEqual(evidence["failedRun"],self.run)
        self.assertEqual(evidence["originalActivationId"],"b"*32)
        self.assertEqual(evidence["approval"]["activationId"],"a"*32)
        self.assertEqual({p:p.read_bytes() for p in self.original},self.original)
        with patch("coordinate.ROOT",self.root):
            self.assertEqual(coordinate.release_journal(self.config),self.recovery)
        with self.assertRaisesRegex(StopRelease,"no redispatch"):
            self.recovery_call()

    def test_recovery_refuses_a_visible_exact_version_before_creating_a_journal(self):
        with self.assertRaisesRegex(StopRelease,"already visible"):
            self.recovery_call(readback=b"{}")
        self.assertFalse(self.recovery.exists())

    def test_recovery_rejects_reused_activation_or_changed_original_attempt(self):
        for extra in ({"activationId":"b"*32},{"originalAttemptSHA256":"f"*64}):
            with self.subTest(**extra),self.assertRaises(StopRelease):
                self.recovery_call(approval={**self.approval,**extra})
            self.assertFalse(self.recovery.exists())

    def test_failed_custody_step_requires_the_pre_npm_log_evidence(self):
        jobs = {"total_count":1,"jobs":[{"name":"publish","status":"completed","conclusion":"failure",
                 "steps":[{"name":CUSTODY_STEP,"conclusion":"failure"}]}]}
        prefix = f"publish\t{CUSTODY_STEP}\t2026-12-03T11:47:26Z "
        logs = (prefix+CUSTODY_ERROR,prefix+CUSTODY_ERROR+"\n"+prefix+"Checking the final time reserve")
        with patch("coordinate.correlation_run",return_value=self.run),patch("coordinate.gh",return_value=jobs):
            for number,log in enumerate(logs):
                completed = subprocess.CompletedProcess([],0,log,"")
                with patch("coordinate.subprocess.run",return_value=completed):
                    if number == 0:
                        self.assertEqual(coordinate.core_prepublish_failure({},self.item,FAILED_RUN),self.run)
                    else:
                        with self.assertRaisesRegex(StopRelease,"before npm invocation"):
                            coordinate.core_prepublish_failure({},self.item,FAILED_RUN)
