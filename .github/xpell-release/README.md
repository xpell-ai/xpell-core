# Trusted Publishing coordinator recovery

The owner-side coordinator and hosted publisher share the existing release verification code. Keep the approved manifest, coordination plan, custody files, and release journal in the owner's private work directory.

Run review and recovery from the same work directory that holds the saved release intent.

```sh
python3 .github/xpell-release/coordinate.py --work-dir "$RELEASE_WORK_DIR" --manifest "$APPROVED_MANIFEST"
python3 .github/xpell-release/coordinate.py --work-dir "$RELEASE_WORK_DIR" --manifest "$APPROVED_MANIFEST" --reconcile @xpell/example
```

The first command validates the local plan and sealed files. The second command is read-only for GitHub and npm, including a registry-only prefix install with lifecycle scripts disabled. It needs an existing attempt journal and never calls the dispatch path. It writes recovery evidence locally, separate from the coordinator's successful-prefix markers. Run the coordinator and recovery tools on macOS or Linux.

The coordinator records the owning repository and workflow IDs, activation ID, attempt time, exact workflow head, and dispatch payload before sending one request. If the response has a run ID, recovery verifies that run. Otherwise it queries the exact owning workflow within the journaled time window and requires a unique title and matching main ref, actor, triggering actor, commit, and first attempt. Missing, ambiguous, rerun, or active matches leave an unresolved result.

Registry readback has one journaled window per attempt, bounded to 15 minutes with at least one minute between samples. The review verifies the exact version, existing tags, audit tag, SHA-256, SHA-512, SRI, and registry archive bytes. A durable receipt from that window can be used for a fresh prefix consumer check after a consumer failure. A process interruption or exhausted window preserves the observations for owner disposition. A journal lock prevents a recovery process from sampling while activation owns the same attempt.

`verified-awaiting-owner` records a completed run correlation and verified registry and prefix evidence. The queue remains stopped. Review the journal and obtain an owner decision for any continuation. `unresolved` retains the failed stage and any evidence collected. The coordinator refuses to redispatch a manifest with an existing journal.

The publisher computes the final pre-write deadline from the earlier of the eight-minute window measured from the journaled dispatch time and the owner activation expiry. It reserves 180 seconds for a single npm process plus a 30-second shutdown margin. Queueing and runner setup consume that time. A process deadline also covers live custody reads, earlier package checks, OIDC claims, and toolchain verification. The worker checks the reserve again before it starts npm.

The owning workflows need the `mode` and `dispatch_epoch` inputs and the updated worker before a future production approval. The Core review leaves publication disabled and preserves identity-probe mode.
