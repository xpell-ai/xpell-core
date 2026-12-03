"""Owner-operated coordinator for GitHub-hosted npm release workers."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import quote, urlencode, urlparse

from release import APPROVER, NODE, NPM, REGISTRY, WORKFLOW, StopRelease, digest, packument, prewrite_deadline, read, readback, require, verify_archive

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR
ACTOR_ID = 37808788
OWNER_PACKAGE = "@xpell/vibe"
OWNER_POSITION = 5
CORE_PACKAGE = "@xpell/core"
CORE_REPOSITORY = "xpell-ai/xpell-core"
ACTIVE_RUN_STATES = {"requested", "queued", "waiting", "pending", "in_progress"}
IDENTITY_GRACE_SECONDS = 45
WORKFLOW_DISPLAY_NAME = "Publish a sealed Xpell package"
ARCHIVE_FIELDS = ("package", "version", "filename", "bytes", "sha256", "sha512", "integrity")
RECOVERY_ERRORS = (StopRelease, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError)


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2)+"\n")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_record(path, data):
    # The caller must not send a dispatch until the exclusive intent is durable.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


@contextmanager
def journal_lock(journal):
    fd = os.open(journal/".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StopRelease("another process is using this release journal") from None
        yield
    finally:
        os.close(fd)


def invariant(manifest_path):
    config = json.loads((ROOT/"coordination.json").read_text())
    require(digest(manifest_path.read_bytes()) == config["manifestSHA256"], "release manifest is outside the reviewed plan")
    manifest = json.loads(manifest_path.read_text())
    index_bytes = (ROOT/"vault/index.json").read_bytes()
    require(digest(index_bytes) == config["indexSHA256"], "vault index differs from the reviewed plan")
    index = json.loads(index_bytes)
    require(index["manifestSHA256"] == config["manifestSHA256"] and index["auditTag"] == manifest["auditTag"],
            "index approval does not match the manifest")
    original = manifest["archivesInDependencyOrder"]
    require(len(original) == len(index["archives"]) == len(config["workers"]), "cohort length changed")
    seen = set()
    binding = []
    for entry, row, worker in zip(original, index["archives"], config["workers"], strict=True):
        require(entry["package"] == row["package"] == worker["package"] and
                entry["repo"] == worker["repository"] and set(entry["runtimeSDKDependencies"]) <= seen,
                "package order or dependency closure differs from approval")
        require(all(entry[k]==row[k] for k in ARCHIVE_FIELDS),
                "index digests differ from the manifest")
        expected_tags = next(x["distTags"] for x in manifest["registryBaseline"] if x["name"]==row["package"])
        require(row["distTags"] == expected_tags, "index dist-tags differ from the manifest")
        path = ROOT/"vault/archives"/row["filename"]
        require(path.read_bytes() == Path(entry["absolutePath"]).read_bytes(), "vault staged bytes differ from original seal")
        actual = verify_archive(path,row)
        binding.append({"package":row["package"],"packedRepository":actual,"workflowRepository":entry["repo"],
                        "matches":actual==entry["repo"]})
        seen.add(row["package"])
    owner_position(config, index)
    return config, manifest, index, binding


class GitHubReadUnavailable(StopRelease):
    pass


def gh(route, payload=None):
    command = ["gh","api",route,"-H","X-GitHub-Api-Version: 2026-03-10"]
    if payload is not None:
        command.extend(("-X","POST","--input","-"))
    try:
        response = subprocess.run(command,text=True,input=json.dumps(payload) if payload is not None else None,
                                  capture_output=True,timeout=40)
    except subprocess.TimeoutExpired as error:
        if payload is None:
            raise GitHubReadUnavailable("GitHub run status read unavailable") from error
        raise
    if payload is None and response.returncode and re.search(r"\bHTTP (408|429|500|502|503|504)\b",response.stderr):
        raise GitHubReadUnavailable("GitHub run status read unavailable")
    require(response.returncode == 0 and response.stdout, "GitHub response unavailable; do not repeat a dispatch")
    result = json.loads(response.stdout)
    require(isinstance(result, dict), "unexpected GitHub response shape")
    return result


class PendingRunIdentity(StopRelease):
    pass


def identity_field(run, name):
    value = run
    for key in name.split("."):
        if value is None:
            return None
        require(isinstance(value,dict), f"malformed workflow run identity field: {name}")
        value = value.get(key)
    return value


def verify_run(attempt, run, *, allow_pending=False):
    checks = {
        "workflow_id":attempt["workflowId"], "head_sha":attempt["head"], "head_branch":"main",
        "event":"workflow_dispatch", "run_attempt":1, "path":WORKFLOW, "display_title":attempt["runTitle"],
        "actor.login":APPROVER, "actor.id":ACTOR_ID,
        "triggering_actor.login":APPROVER, "triggering_actor.id":ACTOR_ID,
        "repository.id":attempt["repositoryId"], "repository.full_name":attempt["repo"],
        "head_repository.id":attempt["repositoryId"], "head_repository.full_name":attempt["repo"],
    }
    missing, different = [], []
    status = run.get("status")
    pending = allow_pending and isinstance(status,str) and status in ACTIVE_RUN_STATES
    require(type(run.get("id")) is int and run["id"] > 0, "malformed workflow run ID")
    for field, expected in checks.items():
        value = identity_field(run,field)
        if value is None:
            missing.append(field)
            continue
        if field == "display_title" and pending and value == run.get("name") == WORKFLOW_DISPLAY_NAME:
            missing.append(field)
            continue
        if field == "path" and isinstance(value,str):
            value = value.split("@",1)[0]
        if type(value) is not type(expected) or value != expected:
            different.append(field)
    created_at = run.get("created_at")
    if created_at is None:
        missing.append("created_at")
    else:
        try:
            created = datetime.fromisoformat(created_at.replace("Z","+00:00"))
            if created.utcoffset() is None:
                raise ValueError
        except (AttributeError, ValueError):
            raise StopRelease("malformed workflow run identity field: created_at") from None
        if not int(attempt["inputs"]["dispatch_epoch"])-5 <= created.timestamp() <= int(attempt["inputs"]["deadline_epoch"]):
            different.append("created_at")
    require(not different, "workflow run identity differs in: "+", ".join(different))
    if missing:
        message = "incomplete workflow run identity: "+", ".join(missing)
        if pending:
            raise PendingRunIdentity(message)
        raise StopRelease(message)


def await_run(attempt, run_id, deadline):
    route = f"repos/{attempt['repo']}/actions/runs/{run_id}"
    identity_deadline = None
    read_failures = 0
    while time.time() < deadline:
        try:
            run = gh(route)
        except GitHubReadUnavailable:
            read_failures += 1
            if read_failures > 3:
                raise
            time.sleep(max(0,min(2,deadline-time.time())))
            continue
        read_failures = 0
        require(run.get("id") == run_id, "GitHub returned a different run ID")
        try:
            verify_run(attempt, run, allow_pending=True)
        except PendingRunIdentity as error:
            if identity_deadline is None:
                identity_deadline = min(deadline,time.time()+IDENTITY_GRACE_SECONDS)
            require(time.time() < identity_deadline, str(error))
            time.sleep(max(0,min(2,identity_deadline-time.time())))
            continue
        status = run.get("status")
        if status == "completed":
            return run
        require(isinstance(status,str) and status in ACTIVE_RUN_STATES, "malformed workflow run status")
        time.sleep(max(0,min(15,deadline-time.time())))
    raise StopRelease(f"{attempt['repo']} wait expired; reconcile the recorded run and registry before continuing")


def correlation_run(attempt, item):
    repository = attempt["repo"]
    recorded = item/"dispatch.json"
    if recorded.exists():
        run_id = json.loads(recorded.read_text())["workflow_run_id"]
        require(type(run_id) is int and run_id > 0, "recorded dispatch did not contain a run ID")
        run = gh(f"repos/{repository}/actions/runs/{run_id}")
        require(run["id"] == run_id, "GitHub returned a different run ID")
    else:
        sent = datetime.fromtimestamp(int(attempt["inputs"]["dispatch_epoch"]),timezone.utc)
        until = datetime.fromtimestamp(int(attempt["inputs"]["deadline_epoch"]),timezone.utc)
        query = urlencode({"event":"workflow_dispatch","branch":"main","actor":APPROVER,"head_sha":attempt["head"],
                           "created":f"{(sent-timedelta(seconds=5)).isoformat()}..{until.isoformat()}", "per_page":100})
        listing = gh(f"repos/{repository}/actions/workflows/{attempt['workflowId']}/runs?{query}")
        runs = listing["workflow_runs"]
        require(listing["total_count"] == len(runs), "cannot prove uniqueness across paginated runs")
        matching = [candidate for candidate in runs if candidate["display_title"] == attempt["runTitle"]]
        require(len(matching) == 1, "the activation has no unique matching workflow run")
        run = matching[0]
    verify_run(attempt, run)
    return {key:run[key] for key in ("id","status","conclusion","head_sha","html_url","created_at")}


def journal_readback(item, row, audit_tag):
    samples = item/"registry-window"
    require(not samples.exists(), "registry readback window already opened; retain its evidence for owner disposition")
    samples.mkdir(mode=0o700)
    sync_directory(item)
    sequence = 0

    def record(observation):
        nonlocal sequence
        sequence += 1
        create_record(samples/f"{sequence:02d}.json", observation)

    return readback(row,audit_tag,ROOT/"vault/archives"/row["filename"],record=record)


def prefix_check(index, manifest, evidence, through, observed):
    consumer = evidence/"consumer"
    consumer.mkdir()
    home = consumer/"home"
    home.mkdir()
    user_conf, global_conf = (home/x for x in ("user.npmrc","global.npmrc"))
    user_conf.touch()
    global_conf.touch()
    installed = index["archives"][:through+1]
    deps = {row["package"]:row["version"] for row in installed}
    if "@xpell/node" in deps:
        deps["better-sqlite3"] = "12.11.1"
    write_json(consumer/"package.json", {"name":"xpell-registry-release-check","version":"0.0.0",
              "private":True,"type":"module","dependencies":deps})
    env = {"PATH":os.environ["PATH"],"HOME":str(home),"NPM_CONFIG_CACHE":str(consumer/"npm-cache"),
           "NPM_CONFIG_USERCONFIG":str(user_conf),"NPM_CONFIG_GLOBALCONFIG":str(global_conf),
           "NPM_CONFIG_UPDATE_NOTIFIER":"false"}
    with (evidence/"prefix-install.log").open("w") as logfile:
        subprocess.run(["npm","install","--ignore-scripts","--no-audit","--no-fund","--registry",REGISTRY],
                       env=env,cwd=consumer,stdout=logfile,stderr=subprocess.STDOUT,check=True,timeout=180)
    lock = json.loads((consumer/"package-lock.json").read_text())
    expected = {"node_modules/"+row["package"]:row for row in installed}
    found = set()
    for loc,pkg in lock["packages"].items():
        if not loc:
            continue
        uri = urlparse(pkg["resolved"])
        require(not pkg.get("link") and uri.scheme == "https" and uri.netloc == "registry.npmjs.org" and
                pkg["integrity"].startswith(("sha512-","sha1-")), "non-registry dependency in clean prefix")
        if "node_modules/@xpell/" in loc:
            require(loc in expected, "unexpected Xpell dependency in clean prefix")
            row = expected[loc]
            require(pkg["version"] == row["version"] and pkg["integrity"] == row["integrity"] and
                    pkg["resolved"] == observed[row["package"]]["dist"]["tarball"],
                    "incorrect published SDK resolution")
            found.add(loc)
    require(found == set(expected), "Xpell registry prefix is incomplete")
    originals = {row["package"]:row["files"] for row in manifest["archivesInDependencyOrder"]}
    count = 0
    for loc,row in expected.items():
        installed_dir = consumer/loc
        require(installed_dir.is_dir() and not installed_dir.is_symlink(), "installed SDK is not a regular directory")
        paths = list(installed_dir.rglob("*"))
        require(not any(p.is_symlink() for p in paths), "installed SDK contains a symlink")
        files = {p.relative_to(installed_dir).as_posix():digest(p.read_bytes()) for p in paths if p.is_file()}
        require(files == {name:v["sha256"] for name,v in originals[row["package"]].items()},
                "installed SDK files differ from the approved archive")
        count += len(files)
    shutil.copyfile(SCRIPT_DIR/"prefix-smoke.mjs",consumer/"prefix-smoke.mjs")
    with (evidence/"prefix-smoke.log").open("w") as logfile:
        subprocess.run(["node","prefix-smoke.mjs",json.dumps(list(expected[k]["package"] for k in expected))],
                       env=env,cwd=consumer,stdout=logfile,stderr=subprocess.STDOUT,check=True,timeout=45)
    return {"packages":len(expected),"verifiedFiles":count,"lockSHA256":digest((consumer/"package-lock.json").read_bytes())}


def owner_position(config, index):
    methods = [worker.get("method", "github_actions") for worker in config["workers"]]
    require(all(method in ("github_actions", "owner_attended") for method in methods),
            "unknown release method")
    owner_steps = [position for position, method in enumerate(methods) if method == "owner_attended"]
    if not owner_steps:
        return None
    require(owner_steps == [OWNER_POSITION] and len(methods) == 12 and
            index["archives"][OWNER_POSITION]["package"] == OWNER_PACKAGE,
            "the owner-attended method belongs only to XVibe at position six of the twelve-package cohort")
    return OWNER_POSITION


def verify_owner_runtime():
    account = gh("user")
    require((account["login"], account["id"]) == (APPROVER, ACTOR_ID), "GitHub CLI identity does not match the approved owner")
    require(subprocess.check_output(["node","--version"],text=True).strip() == NODE and
            subprocess.check_output(["npm","--version"],text=True).strip() == NPM, "wrong Node or npm toolchain")


def bounded_approval(config, approval):
    require(approval["manifestSHA256"] == config["manifestSHA256"] and approval["owner"] == APPROVER and
            type(approval["deadlineEpoch"]) is int and
            0 < approval["deadlineEpoch"]-time.time() <= 3600, "bounded owner activation is missing or stale")


def activation_approval(config, index, approval):
    bounded_approval(config, approval)
    require(re.fullmatch(r"[0-9a-f]{40}", approval["vaultCommit"]) and
            re.fullmatch(r"[0-9a-f]{32}", approval["activationId"]), "invalid vault commit or activation ID")
    manual = owner_position(config, index)
    require(approval.get("ownerStep") == (OWNER_PACKAGE if manual is not None else None),
            "owner approval does not match the reviewed release methods")
    if manual is not None:
        require(approval["indexSHA256"] == config["indexSHA256"], "owner approval does not match the custody index")


def preflight_workers(config, index, approval, start=0, *, hosted_xvibe=False):
    manual = owner_position(config, index)
    identities = {}
    for position in range(start, len(config["workers"])):
        worker, row = config["workers"][position], index["archives"][position]
        packument(row,index["auditTag"],"vacant")
        if position == manual and not hosted_xvibe:
            continue
        repo = worker["repository"]
        head = approval["workflowHeads"][repo]
        require(re.fullmatch(r"[0-9a-f]{40}", head), "invalid approved workflow head")
        repository = gh(f"repos/{repo}")
        if hosted_xvibe and position == OWNER_POSITION:
            require(repository.get("visibility") == "public" and repository.get("private") is False,
                    "hosted XVibe transition requires the public owning repository")
        workflow = gh(f"repos/{repo}/actions/workflows/{Path(WORKFLOW).name}")
        require(repository["full_name"] == repo and repository["default_branch"] == "main" and
                workflow["path"] == WORKFLOW and workflow["state"] == "active" and
                all(type(item["id"]) is int and item["id"] > 0 for item in (repository,workflow)),
                f"{repo} does not have the approved active owning workflow")
        identities[repo] = (repository["id"],workflow["id"])
        main = gh(f"repos/{repo}/branches/main")
        require(main["protected"] and main["commit"]["sha"] == head,
                f"{repo} main is not protected at its approved workflow commit")
    return identities


def release_journal(config):
    recovery = ROOT/"recoveries"/config["manifestSHA256"]
    if recovery.exists():
        require((recovery/"recovery.json").is_file(), "Core recovery intent is incomplete; preserve both journals")
        return recovery
    return ROOT/"journals"/config["manifestSHA256"]


def core_prepublish_failure(attempt, item, expected_id):
    require((item/"dispatch.json").is_file(), "Core recovery requires the recorded failed dispatch ID")
    run = correlation_run(attempt,item)
    require(run["id"] == expected_id and run["status"] == "completed" and run["conclusion"] == "failure",
            "Core recovery requires the correlated completed failed run")

    step = "Verify custody, identity, and registry state, then publish once"
    jobs = gh(f"repos/{CORE_REPOSITORY}/actions/runs/{expected_id}/jobs")
    publish_jobs = [job for job in jobs["jobs"] if job["name"] == "publish"]
    require(jobs["total_count"] == len(jobs["jobs"]) and len(publish_jobs) == 1 and
            publish_jobs[0]["status"] == "completed" and publish_jobs[0]["conclusion"] == "failure" and
            any(s["name"] == step and s["conclusion"] == "failure" for s in publish_jobs[0]["steps"]),
            "Core recovery requires the failed custody validation step")

    command = ["gh","run","view",str(expected_id),"--repo",CORE_REPOSITORY,"--log-failed"]
    log = subprocess.run(command,capture_output=True,text=True,timeout=40)
    require(log.returncode == 0, "failed Core workflow log is unavailable")
    lines = [line.split("\t",2)[-1] for line in log.stdout.splitlines() if line.startswith(f"publish\t{step}\t")]
    require(any(line.endswith(" Release stopped (StopRelease): api.github.com returned HTTP 401") for line in lines) and
            not any("Checking the final time reserve" in line for line in lines),
            "failed Core log does not establish the custody error before npm invocation")
    return run


def recover_core(config, manifest, index, binding, approval):
    require(all(row["matches"] for row in binding), "canonical GitHub repository mismatch; dispatch forbidden")
    activation_approval(config,index,approval)
    verify_owner_runtime()
    worker, row = config["workers"][0], index["archives"][0]
    require(owner_position(config,index) == OWNER_POSITION and row["package"] == CORE_PACKAGE and
            worker["repository"] == CORE_REPOSITORY, "Core recovery belongs to the interleaved release only")
    require(type(approval.get("failedRunId")) is int and approval["failedRunId"] > 0 and
            isinstance(approval.get("approvalRef"),str) and bool(approval["approvalRef"].strip()),
            "Core recovery needs an explicit owner disposition and failed run ID")
    original = ROOT/"journals"/config["manifestSHA256"]
    recovery = ROOT/"recoveries"/config["manifestSHA256"]
    require(original.is_dir(), "Core recovery needs the original journal")
    with journal_lock(original):
        require(not recovery.exists(), "Core recovery journal already exists; no redispatch is permitted")
        item = attempt_dir(original,0,row)
        require(sorted(path.name for path in original.iterdir()) == [".lock", item.name] and
                sorted(path.name for path in item.iterdir()) == ["attempt.json", "dispatch.json", "unresolved.json"],
                "Core recovery requires only the original failed Core attempt")
        original_bytes = (item/"attempt.json").read_bytes()
        require(digest(original_bytes) == approval["originalAttemptSHA256"], "Core recovery original attempt has changed")
        attempt = json.loads(original_bytes)
        require(attempt["version"] == 1 and attempt["manifestSHA256"] == config["manifestSHA256"] and
                (attempt["package"],attempt["repo"]) == (CORE_PACKAGE,CORE_REPOSITORY) and
                attempt["inputs"]["mode"] == "publish" and attempt["inputs"]["vault_commit"] == approval["vaultCommit"] and
                attempt["inputs"]["activation_id"] != approval["activationId"], "Core recovery does not match the original activation")
        failed_run = core_prepublish_failure(attempt,item,approval["failedRunId"])
        identities = preflight_workers(config,index,approval)
        exact = REGISTRY+"/"+quote(CORE_PACKAGE,safe="@")+"/"+row["version"]
        require(read(exact,"registry.npmjs.org",2_000_000,allow_missing=True) is None,
                "Core exact version is already visible")
        bounded_approval(config,approval)
        recovery.mkdir(mode=0o700,parents=True,exist_ok=False)
        sync_directory(recovery.parent.parent)
        sync_directory(recovery.parent)
        with journal_lock(recovery):
            create_record(recovery/"recovery.json",{
                "approval":approval, "failedRun":failed_run,
                "originalActivationId":attempt["inputs"]["activation_id"],
                "originalAttemptSHA256":digest(original_bytes),
            })
            return publish_cohort(config,manifest,index,approval,recovery,identities)


def activate(config, manifest, index, binding, approval):
    require(all(row["matches"] for row in binding), "canonical GitHub repository mismatch; dispatch forbidden")
    activation_approval(config, index, approval)
    verify_owner_runtime()
    journal = ROOT/"journals"/config["manifestSHA256"]
    require(not journal.exists() and not (ROOT/"recoveries"/config["manifestSHA256"]).exists(),
            "release journal already exists; no redispatch is permitted")
    identities = preflight_workers(config, index, approval)
    journal.mkdir(mode=0o700,parents=True,exist_ok=False)
    sync_directory(journal.parent.parent)
    sync_directory(journal.parent)
    with journal_lock(journal):
        return publish_cohort(config,manifest,index,approval,journal,identities)


def attempt_dir(journal, position, row):
    return journal/f"{position+1:02d}-{row['package'].split('/')[-1]}"


def publish_cohort(config, manifest, index, approval, journal, identities, *, start=0, observed=None):
    if observed is None:
        observed = {}
    manual = owner_position(config, index)
    for position in range(start, len(config["workers"])):
        row = index["archives"][position]
        require(time.time() < approval["deadlineEpoch"], "activation expired with a documented prefix")
        if position == manual:
            return pause_for_owner(config, index, approval, journal)
        item = attempt_dir(journal, position, row)
        item.mkdir(mode=0o700)
        sync_directory(journal)
        publish_worker(config,manifest,index,approval,item,identities,position,observed)


def publish_worker(config, manifest, index, approval, item, identities, position, observed):
    worker, row = config["workers"][position], index["archives"][position]
    require(time.time() < approval["deadlineEpoch"], "activation expired with a documented prefix")
    repo = worker["repository"]
    head = approval["workflowHeads"][repo]
    packument(row,index["auditTag"],"vacant")
    sent = int(time.time())
    inputs = {"mode":"publish","vault_commit":approval["vaultCommit"],"workflow_commit":head,
              "activation_id":approval["activationId"],"dispatch_epoch":str(sent),
              "deadline_epoch":str(approval["deadlineEpoch"])}
    prewrite_deadline(inputs)
    repo_id,workflow_id = identities[repo]
    attempt = {"version":1,"manifestSHA256":config["manifestSHA256"],"package":row["package"],
               "repo":repo,"repositoryId":repo_id,"workflowId":workflow_id,"head":head,"inputs":inputs,
               "runTitle":"Sealed npm activation "+approval["activationId"]}
    create_record(item/"attempt.json",attempt)
    try:
        result = gh(f"repos/{repo}/actions/workflows/{workflow_id}/dispatches", {"ref":"main","inputs":inputs})
        run_id = result.get("workflow_run_id")
        require(type(run_id) is int and run_id > 0, "unconfirmed dispatch; reconcile before continuing")
        create_record(item/"dispatch.json",result)
        run = await_run(attempt,run_id,approval["deadlineEpoch"])
        create_record(item/"run.json", {key:run[key] for key in ("id","status","conclusion","head_sha","html_url")})
        require(run["conclusion"] == "success", f"{repo} outcome requires owner reconciliation")
        receipt = journal_readback(item,row,index["auditTag"])
        create_record(item/"registry-readback.json",receipt)
        observed[row["package"]]=receipt
        prefix = prefix_check(index,manifest,item,position,observed)
        create_record(item/"prefix.json",prefix)
    except RECOVERY_ERRORS as error:
        create_record(item/"unresolved.json",{"status":"unresolved","reason":str(error)})
        raise StopRelease(f"{row['package']} stopped; reconcile the existing journal without redispatch") from error
    print(f"{row['package']} done; {prefix['verifiedFiles']} installed SDK files verified.",flush=True)

def checked_receipt(item, row, tag):
    result = json.loads((item/"registry-readback.json").read_text())
    require((result["package"],result["version"],result["sha256"],result["sha512"]) ==
            (row["package"],row["version"],row["sha256"],row["sha512"]) and
            result["dist"]["integrity"] == row["integrity"] and
            result["distTags"] == {**row["distTags"],tag:row["version"]},
            f"{row['package']} recorded registry receipt differs from approval")
    return result


def checked_prefix(index, journal, through):
    observed = {}
    for position, row in enumerate(index["archives"][:through]):
        item = attempt_dir(journal, position, row)
        require((item/"prefix.json").is_file(), f"{row['package']} prior prefix is unresolved")
        observed[row["package"]] = checked_receipt(item, row, index["auditTag"])
    return observed


def check_vacant_suffix(index, journal, start):
    for position in range(start, len(index["archives"])):
        row = index["archives"][position]
        require(not attempt_dir(journal, position, row).exists(), "a later release attempt already exists")
        packument(row, index["auditTag"], "vacant")


def owner_binding(config, index, position):
    row = index["archives"][position]
    return {"position":position+1, "owner":APPROVER, "manifestSHA256":config["manifestSHA256"],
            "indexSHA256":config["indexSHA256"], "auditTag":index["auditTag"],
            "archive":{key:row[key] for key in ARCHIVE_FIELDS}}


def pause_for_owner(config, index, approval, journal):
    checked_prefix(index, journal, OWNER_POSITION)
    check_vacant_suffix(index, journal, OWNER_POSITION)
    item = attempt_dir(journal, OWNER_POSITION, index["archives"][OWNER_POSITION])
    item.mkdir(mode=0o700)
    sync_directory(journal)
    checkpoint = {**owner_binding(config,index,OWNER_POSITION), "vaultCommit":approval["vaultCommit"],
                  "activationId":approval["activationId"], "createdEpoch":int(time.time())}
    path = item/"owner-checkpoint.json"
    create_record(path, checkpoint)
    return {"status":"awaiting-owner-step", "checkpointSHA256":digest(path.read_bytes()), **checkpoint}


def owner_checkpoint(config, index, journal):
    position = owner_position(config, index)
    require(position is not None, "the reviewed plan has no owner-attended step")
    item = attempt_dir(journal, position, index["archives"][position])
    data = (item/"owner-checkpoint.json").read_bytes()
    checkpoint = json.loads(data)
    require(all(checkpoint[key] == value for key,value in owner_binding(config,index,position).items()),
            "journal checkpoint differs from the sealed owner step")
    return item, digest(data), checkpoint


def checkpoint_approval(config, approval, checkpoint_sha, checkpoint):
    bounded_approval(config, approval)
    require(approval["checkpointSHA256"] == checkpoint_sha and
            approval["indexSHA256"] == checkpoint["indexSHA256"] and
            approval["vaultCommit"] == checkpoint["vaultCommit"] and
            isinstance(approval["approvalRef"],str) and bool(approval["approvalRef"].strip()),
            "owner approval is not bound to the paused checkpoint")


def live_prefix(index, observed):
    for row in index["archives"][:len(observed)]:
        local = ROOT/"vault/archives"/row["filename"]
        actual = packument(row, index["auditTag"], "published", local)
        require(actual is not None and actual == observed[row["package"]], "verified registry prefix changed")


def authorize_owner_step(config, index, journal, approval):
    item, checkpoint_sha, checkpoint = owner_checkpoint(config, index, journal)
    attempt_path = item/"owner-attempt.json"
    require(not attempt_path.exists() and not (item/"hosted-transition.json").exists(),
            "XVibe attempt already recorded; do not repeat the write")
    checkpoint_approval(config, approval, checkpoint_sha, checkpoint)
    login = approval["freshLoginVerifiedEpoch"]
    require(type(login) is int and checkpoint["createdEpoch"] <= login <= time.time(),
            "a fresh owner npm login must be confirmed after the checkpoint")
    live_prefix(index, checked_prefix(index,journal,OWNER_POSITION))
    row = index["archives"][OWNER_POSITION]
    packument(row, index["auditTag"], "vacant")
    check_vacant_suffix(index, journal, OWNER_POSITION+1)
    bounded_approval(config, approval)
    attempt = {"checkpointSHA256":checkpoint_sha, "owner":APPROVER, "approvalRef":approval["approvalRef"],
               "freshLoginVerifiedEpoch":login, "deadlineEpoch":approval["deadlineEpoch"],
               "startedEpoch":int(time.time())}
    create_record(attempt_path, attempt)
    return {"status":"owner-attempt-recorded", "deadlineEpoch":attempt["deadlineEpoch"],
            "auditTag":index["auditTag"], "archive":checkpoint["archive"]}


def owner_attempt(item, checkpoint_sha, checkpoint):
    raw = (item/"owner-attempt.json").read_bytes()
    attempt = json.loads(raw)
    require(attempt["checkpointSHA256"] == checkpoint_sha and attempt["owner"] == APPROVER and
            checkpoint["createdEpoch"] <= attempt["freshLoginVerifiedEpoch"] <=
            attempt["startedEpoch"] < attempt["deadlineEpoch"], "owner attempt does not match the paused checkpoint")
    return digest(raw), attempt


def verify_owner_step(config, manifest, index, journal):
    item, checkpoint_sha, checkpoint = owner_checkpoint(config, index, journal)
    attempt_sha, _ = owner_attempt(item, checkpoint_sha, checkpoint)
    review = item/"owner-verification"
    require(not review.exists(), "owner verification already opened; preserve it for owner disposition")
    review.mkdir(mode=0o700)
    sync_directory(item)
    row = index["archives"][OWNER_POSITION]
    result = {"checkpointSHA256":checkpoint_sha,"attemptSHA256":attempt_sha}
    try:
        observed = checked_prefix(index,journal,OWNER_POSITION)
        live_prefix(index, observed)
        check_vacant_suffix(index,journal,OWNER_POSITION+1)
        receipt = journal_readback(item,row,index["auditTag"])
        create_record(review/"registry-readback.json",receipt)
        observed[OWNER_PACKAGE] = checked_receipt(review,row,index["auditTag"])
        prefix = prefix_check(index,manifest,review,OWNER_POSITION,observed)
        create_record(review/"prefix.json",prefix)
        result.update(status="verified-awaiting-owner",
                      receiptSHA256=digest((review/"registry-readback.json").read_bytes()),
                      prefixSHA256=digest((review/"prefix.json").read_bytes()))
    except RECOVERY_ERRORS as error:
        result.update(status="unresolved", reason=str(error))
    path = review/"result.json"
    create_record(path,result)
    return {**result, "resultSHA256":digest(path.read_bytes())}


def continue_after_owner_step(config, manifest, index, journal, approval):
    item, checkpoint_sha, checkpoint = owner_checkpoint(config, index, journal)
    continuation = item/"owner-continuation.json"
    require(not continuation.exists(), "continuation already recorded; no redispatch is permitted")
    attempt_sha, attempt = owner_attempt(item, checkpoint_sha, checkpoint)
    activation_approval(config,index,approval)
    checkpoint_approval(config,approval,checkpoint_sha,checkpoint)
    require(approval["activationId"] != checkpoint["activationId"] and
            approval["approvalRef"] != attempt["approvalRef"], "a separate owner continuation approval is required")
    review = item/"owner-verification"
    raw = (review/"result.json").read_bytes()
    result = json.loads(raw)
    require(approval["resultSHA256"] == digest(raw) and result["status"] == "verified-awaiting-owner" and
            result["checkpointSHA256"] == checkpoint_sha and result["attemptSHA256"] == attempt_sha and
            result["receiptSHA256"] == digest((review/"registry-readback.json").read_bytes()) and
            result["prefixSHA256"] == digest((review/"prefix.json").read_bytes()), "owner verification evidence changed or is unresolved")
    observed = checked_prefix(index,journal,OWNER_POSITION)
    observed[OWNER_PACKAGE] = checked_receipt(review,index["archives"][OWNER_POSITION],index["auditTag"])
    live_prefix(index, observed)
    start = OWNER_POSITION+1
    check_vacant_suffix(index,journal,start)
    identities = preflight_workers(config,index,approval,start)
    bounded_approval(config, approval)
    create_record(continuation,approval)
    create_record(item/"registry-readback.json",observed[OWNER_PACKAGE])
    create_record(item/"prefix.json",json.loads((review/"prefix.json").read_text()))
    return publish_cohort(config,manifest,index,approval,journal,identities,start=start,observed=observed)


def resume_hosted_xvibe(config, manifest, index, journal, approval):
    item, checkpoint_sha, checkpoint = owner_checkpoint(config,index,journal)
    activation_approval(config,index,approval)
    checkpoint_approval(config,approval,checkpoint_sha,checkpoint)
    owners = [worker["repository"] for worker in config["workers"][OWNER_POSITION:]]
    require(owners[0] == "xpell-ai/xvibe" and set(approval["workflowHeads"]) == set(owners) and
            approval["activationId"] != checkpoint["activationId"] and approval.get("continueOnVerifiedXVibe") is True,
            "hosted XVibe approval must bind a new activation and the exact conditional suffix")
    require(sorted(file.name for file in item.iterdir()) == ["owner-checkpoint.json"],
            "XVibe attempt or transition already recorded; no redispatch is permitted")
    observed = checked_prefix(index,journal,OWNER_POSITION)
    live_prefix(index,observed)
    check_vacant_suffix(index,journal,OWNER_POSITION+1)
    identities = preflight_workers(config,index,approval,OWNER_POSITION,hosted_xvibe=True)
    bounded_approval(config,approval)

    transition = item/"hosted-transition.json"
    create_record(transition,approval)
    publish_worker(config,manifest,index,approval,item,identities,OWNER_POSITION,observed)
    observed = checked_prefix(index,journal,OWNER_POSITION+1)
    result = item/"hosted-result.json"
    create_record(result,{
        "status":"verified-six-package-prefix", "checkpointSHA256":checkpoint_sha,
        "transitionSHA256":digest(transition.read_bytes()),
        "attemptSHA256":digest((item/"attempt.json").read_bytes()),
        "runSHA256":digest((item/"run.json").read_bytes()),
        "receiptSHA256":digest((item/"registry-readback.json").read_bytes()),
        "prefixSHA256":digest((item/"prefix.json").read_bytes()),
    })
    live_prefix(index,observed)
    check_vacant_suffix(index,journal,OWNER_POSITION+1)
    bounded_approval(config,approval)
    result_sha = digest(result.read_bytes())
    create_record(item/"hosted-continuation.json",{
        "approvalRef":approval["approvalRef"], "activationId":approval["activationId"],
        "checkpointSHA256":checkpoint_sha, "resultSHA256":result_sha,
        "condition":"verified-six-package-prefix",
    })
    publish_cohort(config,manifest,index,approval,journal,identities,start=OWNER_POSITION+1,observed=observed)
    return {"status":"verified-hosted-cohort", "checkpointSHA256":checkpoint_sha, "resultSHA256":result_sha}


def continue_hosted_after_read_failure(config, manifest, index, journal, approval):
    checkpoint_item, checkpoint_sha, checkpoint = owner_checkpoint(config,index,journal)
    activation_approval(config,index,approval)
    checkpoint_approval(config,approval,checkpoint_sha,checkpoint)
    transition = checkpoint_item/"hosted-transition.json"
    hosted_result = checkpoint_item/"hosted-result.json"
    continuation = json.loads((checkpoint_item/"hosted-continuation.json").read_text())
    six = json.loads(hosted_result.read_bytes())
    require(approval == json.loads(transition.read_bytes()) and approval.get("continueOnVerifiedXVibe") is True and
            continuation["approvalRef"] == approval["approvalRef"] and continuation["activationId"] == approval["activationId"] and
            continuation["checkpointSHA256"] == six["checkpointSHA256"] == checkpoint_sha and
            continuation["resultSHA256"] == digest(hosted_result.read_bytes()) and
            continuation["condition"] == six["status"] == "verified-six-package-prefix" and
            six["transitionSHA256"] == digest(transition.read_bytes()) and
            all(six[key] == digest((checkpoint_item/name).read_bytes()) for key,name in (
                ("attemptSHA256","attempt.json"),("runSHA256","run.json"),
                ("receiptSHA256","registry-readback.json"),("prefixSHA256","prefix.json"))),
            "original conditional hosted approval or verified XVibe result changed")

    for position in range(OWNER_POSITION+1,len(index["archives"])):
        row = index["archives"][position]
        item = attempt_dir(journal,position,row)
        if not (item/"prefix.json").is_file():
            break
    else:
        raise StopRelease("hosted batch already has a complete verified prefix")
    require((item/"dispatch.json").is_file() and not (item/"run.json").exists(),
            "continuation requires the recorded dispatch and an interrupted status read")
    unresolved = json.loads((item/"unresolved.json").read_text())
    require(unresolved["status"] == "unresolved" and unresolved["reason"] in (
        "GitHub response unavailable; do not repeat a dispatch","GitHub run status read unavailable"),
        "the hosted batch did not stop at a recoverable status read")
    attempt = json.loads((item/"attempt.json").read_text())
    worker = config["workers"][position]
    repo = worker["repository"]
    require(attempt["package"] == row["package"] and attempt["repo"] == repo and
            attempt["manifestSHA256"] == config["manifestSHA256"] and attempt["head"] == approval["workflowHeads"][repo] and
            attempt["inputs"]["activation_id"] == approval["activationId"] and attempt["inputs"]["vault_commit"] == approval["vaultCommit"],
            "the stopped hosted attempt differs from the approved batch")

    review = item/"reconciliation"
    review_result = json.loads((review/"result.json").read_text())
    run = json.loads((review/"run.json").read_text())
    prefix = json.loads((review/"prefix.json").read_text())
    require(review_result == {"package":row["package"],"status":"verified-awaiting-owner","errors":[]} and
            run["status"] == "completed" and run["conclusion"] == "success" and run == correlation_run(attempt,item) and
            prefix["packages"] == position+1 and prefix["verifiedFiles"] > 0 and
            prefix["lockSHA256"] == digest((review/"consumer/package-lock.json").read_bytes()),
            "the correlated hosted attempt has no verified successful reconciliation")
    observed = checked_prefix(index,journal,position)
    observed[row["package"]] = checked_receipt(item,row,index["auditTag"])
    live_prefix(index,observed)
    start = position+1
    check_vacant_suffix(index,journal,start)
    identities = preflight_workers(config,index,approval,start)
    bounded_approval(config,approval)
    create_record(review/"batch-continuation.json",{
        "approvalRef":approval["approvalRef"], "activationId":approval["activationId"],
        "checkpointSHA256":checkpoint_sha, "xvibeResultSHA256":continuation["resultSHA256"],
        "runId":run["id"], "reconciliationSHA256":digest((review/"result.json").read_bytes()),
        "runSHA256":digest((review/"run.json").read_bytes()),
        "prefixSHA256":digest((review/"prefix.json").read_bytes()),
        "receiptSHA256":digest((item/"registry-readback.json").read_bytes()),
    })
    create_record(item/"run.json",run)
    create_record(item/"prefix.json",prefix)
    publish_cohort(config,manifest,index,approval,journal,identities,start=start,observed=observed)
    return {"status":"verified-hosted-cohort","checkpointSHA256":checkpoint_sha,
            "resultSHA256":continuation["resultSHA256"]}


def reconcile(config, manifest, index, package):
    journal = release_journal(config)
    require(journal.is_dir(), "no existing release journal to reconcile")
    with journal_lock(journal):
        return reconcile_attempt(config,manifest,index,package,journal)


def reconcile_attempt(config, manifest, index, package, journal):
    matches = [i for i,row in enumerate(index["archives"]) if row["package"] == package]
    require(len(matches) == 1, "reconciliation package is outside the approved cohort")
    position = matches[0]
    row = index["archives"][position]
    item = attempt_dir(journal,position,row)
    require(position != owner_position(config,index) or (item/"hosted-transition.json").is_file(),
            "use the owner-step verification path for XVibe")
    require(not (item/"prefix.json").exists(), "the journal already contains a verified prefix for this attempt")
    attempt = json.loads((item/"attempt.json").read_text())
    require(attempt["version"] == 1 and attempt["package"] == package and
            attempt["manifestSHA256"] == config["manifestSHA256"] and
            attempt["repo"] == config["workers"][position]["repository"], "attempt differs from the reviewed package")
    recovery = item/"reconciliation"
    require(not recovery.exists(), "read-only reconciliation already opened; retain its evidence for owner disposition")
    recovery.mkdir(mode=0o700)
    sync_directory(item)
    create_record(recovery/"started.json",{"package":package,"status":"pending-owner-disposition"})
    errors = []
    try:
        run = correlation_run(attempt,item)
        create_record(recovery/"run.json",run)
        if run["status"] != "completed":
            errors.append({"stage":"run-identity","detail":"correlated workflow run is still active"})
    except RECOVERY_ERRORS as error:
        errors.append({"stage":"run-identity","detail":str(error)})
    try:
        if not (item/"registry-readback.json").exists():
            receipt = journal_readback(item,row,index["auditTag"])
            create_record(item/"registry-readback.json",receipt)
        observed = checked_prefix(index,journal,position)
        observed[package] = checked_receipt(item,row,index["auditTag"])
        prefix = prefix_check(index,manifest,recovery,position,observed)
        create_record(recovery/"prefix.json",prefix)
    except RECOVERY_ERRORS as error:
        errors.append({"stage":"registry-and-prefix","detail":str(error)})
    result = {"package":package,"status":"unresolved" if errors else "verified-awaiting-owner",
              "errors":errors}
    create_record(recovery/"result.json",result)
    return result


def main():
    global ROOT
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest",type=Path,required=True)
    parser.add_argument("--work-dir",type=Path,default=SCRIPT_DIR,help="existing private release working directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--activate",type=Path,metavar="OWNER_APPROVAL_JSON")
    mode.add_argument("--recover-core",type=Path,metavar="OWNER_RECOVERY_APPROVAL_JSON")
    mode.add_argument("--reconcile",metavar="PACKAGE")
    mode.add_argument("--authorize-owner-step",type=Path,metavar="OWNER_APPROVAL_JSON")
    mode.add_argument("--verify-owner-step",action="store_true")
    mode.add_argument("--continue-after-owner-step",type=Path,metavar="OWNER_APPROVAL_JSON")
    mode.add_argument("--resume-hosted-xvibe",type=Path,metavar="OWNER_TRANSITION_APPROVAL_JSON")
    mode.add_argument("--continue-hosted-batch",type=Path,metavar="ORIGINAL_TRANSITION_APPROVAL_JSON")
    args = parser.parse_args()
    ROOT = args.work_dir.resolve()
    config,manifest,index,binding = invariant(args.manifest)
    if args.activate:
        result = activate(config,manifest,index,binding,json.loads(args.activate.read_text()))
        if result is not None:
            print(json.dumps(result,indent=2))
    elif args.recover_core:
        result = recover_core(config,manifest,index,binding,json.loads(args.recover_core.read_text()))
        if result is not None:
            print(json.dumps(result,indent=2))
    elif args.reconcile:
        result = reconcile(config,manifest,index,args.reconcile)
        print(json.dumps(result,indent=2))
        require(result["status"] != "unresolved", "reconciliation requires owner disposition")
    elif args.authorize_owner_step or args.verify_owner_step or args.continue_after_owner_step or args.resume_hosted_xvibe or args.continue_hosted_batch:
        require(all(row["matches"] for row in binding), "canonical GitHub repository mismatch; owner step forbidden")
        verify_owner_runtime()
        journal = release_journal(config)
        require(journal.is_dir(), "no existing owner checkpoint journal")
        with journal_lock(journal):
            if args.authorize_owner_step:
                result = authorize_owner_step(config,index,journal,json.loads(args.authorize_owner_step.read_text()))
            elif args.verify_owner_step:
                result = verify_owner_step(config,manifest,index,journal)
            elif args.continue_after_owner_step:
                approval = json.loads(args.continue_after_owner_step.read_text())
                result = continue_after_owner_step(config,manifest,index,journal,approval)
            elif args.resume_hosted_xvibe:
                approval = json.loads(args.resume_hosted_xvibe.read_text())
                result = resume_hosted_xvibe(config,manifest,index,journal,approval)
            else:
                approval = json.loads(args.continue_hosted_batch.read_text())
                result = continue_hosted_after_read_failure(config,manifest,index,journal,approval)
        if result is not None:
            print(json.dumps(result,indent=2))
            require(result["status"] != "unresolved", "owner verification requires owner disposition")
    else:
        result = {"mode":"dry-run","dispatches":0,"manifestSHA256":config["manifestSHA256"],
                  "binding":binding,"ready":all(x["matches"] for x in binding)}
        if owner_position(config,index) is not None:
            result["ownerStep"] = {"package":OWNER_PACKAGE,"position":OWNER_POSITION+1}
        print(json.dumps(result,indent=2))


if __name__ == "__main__":
    try:
        main()
    except RECOVERY_ERRORS as error:
        print(f"Coordination stopped: {error}",file=sys.stderr)
        sys.exit(1)
