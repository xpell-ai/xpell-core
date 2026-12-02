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
from urllib.parse import urlencode, urlparse

from release import APPROVER, NODE, NPM, REGISTRY, WORKFLOW, StopRelease, digest, packument, prewrite_deadline, readback, require, verify_archive

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR
ACTOR_ID = 37808788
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
        require(all(entry[k]==row[k] for k in ("version","filename","bytes","sha256","sha512","integrity")),
                "index digests differ from the manifest")
        expected_tags = next(x["distTags"] for x in manifest["registryBaseline"] if x["name"]==row["package"])
        require(row["distTags"] == expected_tags, "index dist-tags differ from the manifest")
        path = ROOT/"vault/archives"/row["filename"]
        require(path.read_bytes() == Path(entry["absolutePath"]).read_bytes(), "vault staged bytes differ from original seal")
        actual = verify_archive(path,row)
        binding.append({"package":row["package"],"packedRepository":actual,"workflowRepository":entry["repo"],
                        "matches":actual==entry["repo"]})
        seen.add(row["package"])
    return config, manifest, index, binding


def gh(route, payload=None):
    command = ["gh","api",route,"-H","X-GitHub-Api-Version: 2026-03-10"]
    if payload is not None:
        command.extend(("-X","POST","--input","-"))
    response = subprocess.run(command,text=True,input=json.dumps(payload) if payload is not None else None,
                              capture_output=True,timeout=40)
    require(response.returncode == 0 and response.stdout, "GitHub response unavailable; do not repeat a dispatch")
    result = json.loads(response.stdout)
    require(isinstance(result, dict), "unexpected GitHub response shape")
    return result


def verify_run(attempt, run):
    repository = attempt["repo"]
    trusted_actor = (APPROVER, ACTOR_ID)
    require(run["id"] > 0 and run["workflow_id"] == attempt["workflowId"] and
            run["head_sha"] == attempt["head"] and run["head_branch"] == "main" and
            run["event"] == "workflow_dispatch" and run["run_attempt"] == 1 and
            all((run[key]["login"],run[key]["id"]) == trusted_actor for key in ("actor","triggering_actor")) and
            run["path"].split("@")[0] == WORKFLOW and run["display_title"] == attempt["runTitle"] and
            all(run[key]["id"] == attempt["repositoryId"] and run[key]["full_name"] == repository
                for key in ("repository","head_repository")),
            f"{repository} run identity differs from the approved dispatch")
    created = datetime.fromisoformat(run["created_at"].replace("Z","+00:00")).timestamp()
    require(int(attempt["inputs"]["dispatch_epoch"])-5 <= created <= int(attempt["inputs"]["deadline_epoch"]),
            "correlated run was created outside the dispatch window")


def await_run(attempt, run_id, deadline):
    route = f"repos/{attempt['repo']}/actions/runs/{run_id}"
    while time.time() < deadline:
        run = gh(route)
        require(run["id"] == run_id, "GitHub returned a different run ID")
        verify_run(attempt, run)
        if run["status"] == "completed":
            return run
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


def activate(config, manifest, index, binding, approval):
    require(all(row["matches"] for row in binding), "canonical GitHub repository mismatch; dispatch forbidden")
    require(approval["manifestSHA256"] == config["manifestSHA256"] and approval["owner"] == APPROVER and
            re.fullmatch(r"[0-9a-f]{40}", approval["vaultCommit"]) and
            re.fullmatch(r"[0-9a-f]{32}", approval["activationId"]) and
            0 < approval["deadlineEpoch"]-time.time() <= 3600, "bounded owner activation is missing or stale")
    account = gh("user")
    require((account["login"], account["id"]) == (APPROVER, ACTOR_ID), "GitHub CLI identity does not match the approved owner")
    require(subprocess.check_output(["node","--version"],text=True).strip() == NODE and
            subprocess.check_output(["npm","--version"],text=True).strip() == NPM, "wrong Node or npm toolchain")
    journal = ROOT/"journals"/config["manifestSHA256"]
    require(not journal.exists(), "release journal already exists; no redispatch is permitted")
    identities = {}
    for worker,row in zip(config["workers"],index["archives"],strict=True):
        repo = worker["repository"]
        repository = gh(f"repos/{repo}")
        workflow = gh(f"repos/{repo}/actions/workflows/{Path(WORKFLOW).name}")
        require(repository["full_name"] == repo and repository["default_branch"] == "main" and
                workflow["path"] == WORKFLOW and workflow["state"] == "active" and
                all(type(item["id"]) is int and item["id"] > 0 for item in (repository,workflow)),
                f"{repo} does not have the approved active owning workflow")
        identities[repo] = (repository["id"],workflow["id"])
        main = gh(f"repos/{repo}/branches/main")
        require(main["protected"] and main["commit"]["sha"] == approval["workflowHeads"][repo],
                f"{repo} main is not protected at its approved workflow commit")
        packument(row,index["auditTag"],"vacant")
    journal.mkdir(mode=0o700,parents=True,exist_ok=False)
    sync_directory(journal.parent.parent)
    sync_directory(journal.parent)
    with journal_lock(journal):
        publish_cohort(config,manifest,index,approval,journal,identities)


def publish_cohort(config, manifest, index, approval, journal, identities):
    observed = {}
    for position,(worker,row) in enumerate(zip(config["workers"],index["archives"],strict=True)):
        require(time.time() < approval["deadlineEpoch"], "activation expired with a documented prefix")
        item = journal/f"{position+1:02d}-{row['package'].split('/')[-1]}"
        item.mkdir(mode=0o700)
        sync_directory(journal)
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


def reconcile(config, manifest, index, package):
    journal = ROOT/"journals"/config["manifestSHA256"]
    require(journal.is_dir(), "no existing release journal to reconcile")
    with journal_lock(journal):
        return reconcile_attempt(config,manifest,index,package,journal)


def reconcile_attempt(config, manifest, index, package, journal):
    matches = [i for i,row in enumerate(index["archives"]) if row["package"] == package]
    require(len(matches) == 1, "reconciliation package is outside the approved cohort")
    position = matches[0]
    row = index["archives"][position]
    item = journal/f"{position+1:02d}-{package.split('/')[-1]}"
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
        observed = {package:checked_receipt(item,row,index["auditTag"])}
        for i,previous in enumerate(index["archives"][:position]):
            previous_name = previous["package"]
            earlier = journal/f"{i+1:02d}-{previous_name.split('/')[-1]}"
            require((earlier/"prefix.json").is_file(), f"{previous_name} prior prefix is unresolved")
            observed[previous_name] = checked_receipt(earlier,previous,index["auditTag"])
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
    mode.add_argument("--reconcile",metavar="PACKAGE")
    args = parser.parse_args()
    ROOT = args.work_dir.resolve()
    config,manifest,index,binding = invariant(args.manifest)
    if args.activate:
        activate(config,manifest,index,binding,json.loads(args.activate.read_text()))
    elif args.reconcile:
        result = reconcile(config,manifest,index,args.reconcile)
        print(json.dumps(result,indent=2))
        require(result["status"] != "unresolved", "reconciliation requires owner disposition")
    else:
        print(json.dumps({"mode":"dry-run","dispatches":0,"manifestSHA256":config["manifestSHA256"],
                          "binding":binding,"ready":all(x["matches"] for x in binding)},indent=2))


if __name__ == "__main__":
    try:
        main()
    except RECOVERY_ERRORS as error:
        print(f"Coordination stopped: {error}",file=sys.stderr)
        sys.exit(1)
