# Trusted Publishing coordinator recovery

The owner-side coordinator and hosted publisher share the existing release verification code. Keep the approved manifest, coordination plan, custody files, and release journal in the owner's private work directory.

Run review and recovery from the same work directory that holds the saved release intent.

```sh
python3 .github/xpell-release/coordinate.py --work-dir "$RELEASE_WORK_DIR" --manifest "$APPROVED_MANIFEST"
python3 .github/xpell-release/coordinate.py --work-dir "$RELEASE_WORK_DIR" --manifest "$APPROVED_MANIFEST" --reconcile @xpell/example
```

The first command validates the local plan and sealed files. The second command is read-only for GitHub and npm, including a registry-only prefix install with lifecycle scripts disabled. It needs an existing attempt journal and never calls the dispatch path. It writes recovery evidence locally, separate from the coordinator's successful-prefix markers. Run the coordinator and recovery tools on macOS or Linux.

The coordinator records the owning repository and workflow IDs, activation ID, attempt time, exact workflow head, and dispatch payload before sending one request. If the response has a run ID, recovery verifies that run. Otherwise it queries the exact owning workflow within the journaled time window and requires a unique title and matching main ref, actor, triggering actor, commit, and first attempt. Missing, ambiguous, rerun, or active matches leave an unresolved result.

An ID returned by dispatch can briefly report an incomplete identity or the workflow name while GitHub prepares its exact activation title. The coordinator waits up to 45 seconds for those provisional observations and requires the full identity before accepting the run. Identity mismatches identify the fields involved. A concrete conflict or incomplete terminal response stops the coordinator.

Registry readback has one journaled window per attempt, bounded to 15 minutes with at least one minute between samples. The review verifies the exact version, existing tags, audit tag, SHA-256, SHA-512, SRI, and registry archive bytes. A durable receipt from that window can be used for a fresh prefix consumer check after a consumer failure. A process interruption or exhausted window preserves the observations for owner disposition. A journal lock prevents a recovery process from sampling while activation owns the same attempt.

`verified-awaiting-owner` records a completed run correlation and verified registry and prefix evidence. The queue remains stopped. Review the journal and obtain an owner decision for any continuation. `unresolved` retains the failed stage and any evidence collected. The coordinator refuses to redispatch a manifest with an existing journal.

The publisher computes the final pre-write deadline from the earlier of the eight-minute window measured from the journaled dispatch time and the owner activation expiry. It reserves 180 seconds for a single npm process plus a 30-second shutdown margin. Queueing and runner setup consume that time. A process deadline also covers live custody reads, earlier package checks, OIDC claims, and toolchain verification. The worker checks the reserve again before it starts npm.

The owning workflows need the `mode` and `dispatch_epoch` inputs and the updated worker before a future production approval. The Core review leaves publication disabled and preserves identity-probe mode.

## Bounded Core recovery

An explicit owner recovery approval can authorize one fresh Core attempt after a recorded failed custody check before npm. With the original private working directory, use `--recover-core APPROVAL_JSON`. Supply the usual interleaved activation fields plus a new activation ID and deadline, `approvalRef`, `failedRunId`, and `originalAttemptSHA256`. The coordinator checks the completed failed run and its pre-publish log, rechecks registry vacancy and protected workflow heads, and writes its recovery intent under `recoveries/<manifestSHA256>`. It preserves the original attempted run under `journals/<manifestSHA256>`. An existing recovery intent blocks another attempt. Later reconciliation and owner checkpoint commands use the recovery journal.

The operator should retain the scoped vault lease until every dispatched worker is terminal or its bounded write window has closed. Then revoke the lease and verify removal of temporary environment secrets.

## Owner-attended XVibe checkpoint

The reviewed coordination plan can set `method: owner_attended` on the `@xpell/vibe` worker entry at position six of a twelve-package cohort. Other entries use `github_actions` (the default). Validate the plan in the usual dry run. An interleaved activation approval also supplies `ownerStep: @xpell/vibe` and the exact `indexSHA256` alongside the existing activation fields. Activation verifies all archive bindings and registry vacancy, then runs the first five hosted workers and exits at a durable `awaiting-owner-step` checkpoint.

Use the same private working directory and manifest for each subsequent invocation. These options require separate owner approval before live use.

| Coordinator option | Required approval and result |
| --- | --- |
| `--authorize-owner-step APPROVAL_JSON` | Provide `owner`, `manifestSHA256`, `indexSHA256`, `vaultCommit`, `checkpointSHA256`, `approvalRef`, `deadlineEpoch` and `freshLoginVerifiedEpoch` as integer UTC seconds. Confirm the actual fresh npm owner login after the pause before providing the attestation. The coordinator rechecks the prefix and vacancy, then records the one-attempt intent. The owner performs the separately authorized action within the recorded deadline using the exact archive and audit tag. |
| `--verify-owner-step` | After the owner action, open a single bounded readback window for the exact version, tags, bytes and SRI. Install and verify the six-package prefix in a fresh registry-only consumer. A successful review returns `verified-awaiting-owner` and a `resultSHA256`. |
| `--continue-after-owner-step APPROVAL_JSON` | Bind a distinct `approvalRef`, the `checkpointSHA256` and the exact `resultSHA256` to a fresh activation approval. Use a new activation ID, deadline, and the precise protected workflow heads for positions seven through twelve. The coordinator verifies the live prefix, suffix vacancy and untouched suffix journal, then consumes this approval once before dispatching the suffix. |

There is no hosted XVibe dispatch. Keep the same journal after an interrupted or ambiguous attempt. An existing owner attempt or continuation intent blocks a repeat, and unresolved readback or prefix evidence blocks continuation. The regular hosted `--reconcile` path remains available for hosted attempts in either prefix or suffix.


## Public XVibe transition

A separate owner decision can authorize `--resume-hosted-xvibe APPROVAL_JSON` against the existing position-six checkpoint. The approval binds the checkpoint and original seal, a fresh bounded activation, the seven protected workflow heads, its approval reference, and `continueOnVerifiedXVibe: true`. The coordinator validates the existing published prefix, requires an unused checkpoint and a public XVibe repository, then records the transition and dispatches XVibe once. After matching the registry archive and testing the six-package prefix, it records a result digest and consumes the conditional approval against that digest before dispatching position seven. Keep the original checkpoint, hosted attempt, result and continuation records. A recorded transition blocks another dispatch or manual attempt at that checkpoint.


If a temporary GitHub status-read failure stops the hosted batch after a run ID was recorded, use `--reconcile` for that completed run. After successful readback, `--continue-hosted-batch ORIGINAL_TRANSITION_APPROVAL_JSON` can consume the verified reconciliation within the same activation. It retains the stop record and resumes with the first untouched package. The original activation and verified six-package result are required, and the command never repeats the recorded dispatch.
