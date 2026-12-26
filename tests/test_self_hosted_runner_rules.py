"""The jobs that run on a self-hosted runner, the owner's PC, in the workflows of the public workflows repository
(L072). Anybody can see that repository, so only a dispatch may reach such a job, and its public log must not
show the folders of that PC. The same file runs in the benchmark repository (tools/workflows/, the source) and
in the workflows repository (.github/workflows/).

GitHub prints the runner name, the runner group name and the machine name in "Set up job", before the first step:
no workflow file can hide those lines."""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

SOURCE = next(folder for parent in Path(__file__).resolve().parents
              for folder in (parent / "tools" / "workflows", parent / ".github" / "workflows") if folder.is_dir())
# From PowerShell, "bash" on Windows is WSL: name Git Bash there.
BASH = shutil.which("bash") if os.name != "nt" else r"C:\Program Files\Git\bin\bash.exe"
WF = {p.name: yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(SOURCE.glob("*.y*ml"))}
NAME = "Keep the runner's local folders out of the log"
# A GitHub-hosted label; ${{ matrix.* }} is not one, so such a job counts as self-hosted here.
HOSTED = re.compile(r"(ubuntu|windows|macos)-[\w.]+(-[\w.]+)*")


def may_be_self_hosted(job: dict) -> bool:
    labels = job.get("runs-on")
    labels = labels if isinstance(labels, list) else [labels]  # none: a called workflow, which chooses its own
    return not all(isinstance(label, str) and HOSTED.fullmatch(label) for label in labels)


def triggers(workflow: dict) -> set:
    on = workflow.get("on", workflow.get(True))  # YAML 1.1 reads the key `on` as True
    return {on} if isinstance(on, str) else set(on)


def trigger_problems(name: str, workflow: dict) -> list:
    others = sorted(triggers(workflow) - {"workflow_dispatch"})
    return [f"{name}: job {job} can run on a self-hosted runner and is started by {', '.join(others)}"
            for job, body in workflow["jobs"].items() if others and may_be_self_hosted(body)]


SELF_HOSTED = [(name, job) for name, workflow in WF.items() for job, body in workflow["jobs"].items()
               if "self-hosted" in str(body.get("runs-on"))]


def test_the_self_hosted_jobs_are_the_four_deploy_jobs():
    assert SELF_HOSTED == [("deploy-prod.yml", "deploy-prod"), ("deploy-qa.yml", "deploy-qa"),
                           ("rollback.yml", "rollback-qa"), ("rollback.yml", "rollback-production")]


def test_only_a_dispatch_reaches_a_job_that_can_run_on_a_self_hosted_runner():
    # benchmark-matrix.yml takes its hosted label from the matrix, so it is held to the same rule.
    assert [p for name, workflow in WF.items() for p in trigger_problems(name, workflow)] == []


PLANTED = ["pull_request", "pull_request_target", "issue_comment", "workflow_run", "push", "schedule",
           "repository_dispatch", "workflow_call"]


@pytest.mark.parametrize("trigger", PLANTED)
@pytest.mark.parametrize("runs_on", [["self-hosted", "ceph-deploy"], "self-hosted", "ceph-deploy",
                                     {"group": "Default"}, "${{ matrix.runner }}", None])
def test_a_planted_trigger_is_found(trigger, runs_on):
    job = {"uses": "o/r/.github/workflows/x.yml@main"} if runs_on is None else {"runs-on": runs_on}
    for on in (trigger, [trigger], ["workflow_dispatch", trigger], {"workflow_dispatch": None, trigger: {}}):
        found = trigger_problems("planted.yml", {True: on, "jobs": {"planted": job}})
        assert found and trigger in found[0], on


def test_a_hosted_job_may_have_other_triggers():
    workflow = {True: "pull_request", "jobs": {"j": {"runs-on": "ubuntu-24.04"}, "k": {"runs-on": "windows-latest"}}}
    assert trigger_problems("planted.yml", workflow) == []


def steps(workflow: str, job: str) -> list:
    return WF[workflow]["jobs"][job]["steps"]


@pytest.mark.parametrize("workflow,job", SELF_HOSTED)
def test_the_checkout_keeps_no_token_and_does_not_read_the_accounts_git_settings(workflow, job):
    checkouts = [s for s in steps(workflow, job) if s.get("uses", "").startswith("actions/checkout@")]
    assert checkouts
    for step in checkouts:
        assert step["with"]["persist-credentials"] is False and step["with"]["set-safe-directory"] is False


@pytest.mark.parametrize("workflow,job", SELF_HOSTED)
def test_a_push_brings_its_own_token_and_masks_it(workflow, job):
    pushes = [s for s in steps(workflow, job) if "git push" in s.get("run", "")]
    assert pushes
    for step in pushes:
        assert step["env"]["PUSH_TOKEN"] == "${{ github.token }}"
        run = step["run"]
        assert run.index('echo "::add-mask::$auth"') < run.index("GIT_CONFIG_VALUE_0") < run.index("git push")


@pytest.mark.parametrize("workflow,job", SELF_HOSTED)
def test_the_folders_are_masked_before_a_step_can_print_one(workflow, job):
    found = steps(workflow, job)
    mask = next(i for i, s in enumerate(found) if s.get("name") == NAME)
    assert "if" not in found[mask] and found[mask]["shell"] == "bash" and "env" not in found[mask]
    for step in found[:mask]:  # only the digest guard comes first: no action, no folder
        assert "uses" not in step
        assert not re.search(r"RUNNER_|GITHUB_WORKSPACE|HOME|USERPROFILE|SITE_DIR|pwd", step.get("run", ""))


@pytest.mark.parametrize("workflow,job", SELF_HOSTED)
def test_no_step_prints_a_local_folder_or_the_environment(workflow, job):
    for step in steps(workflow, job):
        for line in step.get("run", "").splitlines():
            if step.get("name") == NAME or line.lstrip().startswith("#"):
                continue
            assert not re.match(r"\s*(env|printenv|set|export -p|pwd)\s*($|\|)", line), line
            assert not re.search(r"set -[a-wyz]*x", line), line
            if re.search(r"\b(echo|printf)\b.*::(error|warning|notice)", line) or line.strip().startswith("echo \""):
                if "GITHUB_ENV" not in line:
                    line = re.sub(r'\$\{f#"\$SITE_DIR"/\}|< "\$\w+"', "", line)  # a name cut to inside the site, a file read
                    assert not re.search(
                        r"\$\{?(RUNNER_|GITHUB_WORKSPACE|HOME|USERPROFILE|SITE_DIR|PWD|QA_HITS|DISALLOW_HITS)", line), line


@pytest.mark.parametrize("workflow,job", SELF_HOSTED)
def test_every_spelling_of_every_folder_is_masked_and_nothing_else_is_printed(tmp_path, workflow, job):
    step = next(s for s in steps(workflow, job) if s.get("name") == NAME)
    (tmp_path / "mask.sh").write_bytes(step["run"].encode())
    env = dict(os.environ, USERPROFILE="C:\\Users\\someone", HOME="/c/Users/someone",
               RUNNER_TEMP="D:\\run\\_work\\_temp", RUNNER_TOOL_CACHE="D:\\run\\_work\\_tool",
               GITHUB_WORKSPACE="D:\\run\\_work\\repo\\repo", RUNNER_WORKSPACE="D:\\run\\_work\\repo")
    done = subprocess.run([BASH, "-eo", "pipefail", "mask.sh"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert done.returncode == 0 and not done.stderr, done.stderr
    lines = done.stdout.splitlines()
    assert all(line.startswith("::add-mask::") for line in lines)
    masked = {line.removeprefix("::add-mask::") for line in lines}
    assert {"C:\\Users\\someone", "C:/Users/someone", "C:\\\\Users\\\\someone", "/c/Users/someone",
            "D:\\run\\_work\\_temp", "D:/run/_work/_temp", "D:\\\\run\\\\_work\\\\_temp", "/d/run/_work/_temp",
            "D:\\run\\_work", "D:/run/_work", "D:/run/_work/repo/repo", "D:/run/_work/_tool"} <= masked
    assert all(len(value) > 3 for value in masked)


def test_the_production_guard_names_files_inside_the_site_only(tmp_path):
    step = next(s for s in steps("deploy-prod.yml", "deploy-prod") if s.get("name", "").startswith("Guard - build"))
    (tmp_path / "site" / "a").mkdir(parents=True)
    (tmp_path / "site" / "a" / "p.html").write_text("see qa.example")
    (tmp_path / "guard.sh").write_bytes(step["run"].encode())
    env = dict(os.environ, RUNNER_TEMP=tmp_path.as_posix(), SITE_DIR=(tmp_path / "site").as_posix(),
               QA_HOSTNAME="qa.example")
    done = subprocess.run([BASH, "guard.sh"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert done.returncode == 1 and "Files: a/p.html" in done.stdout and tmp_path.as_posix() not in done.stdout


# ---- what no step of any workflow may do, and the guards of the deploy jobs

ALL_STEPS = [(name, job, body, step) for name, workflow in WF.items() for job, body in workflow["jobs"].items()
             for step in body["steps"]]
PRIVATE = re.compile(r"secrets\.|github\.token")


def printed_secrets(workflow: dict) -> list:
    """The script lines that print a value that came from a secret or a token. Allowed: the mask line, and the
    pipe into base64 that makes the header of a fetch or push."""
    found = []
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            run = step.get("run", "")
            env = {**workflow.get("env", {}), **job.get("env", {}), **step.get("env", {})}
            names = {key for key, value in env.items() if PRIVATE.search(str(value))}
            names |= set(re.findall(r"\b(\w+)=\"\$\{\{ (?:secrets\.|github\.token)", run))
            names |= set(re.findall(r"\b(\w+)=\"\$\(printf [^\n]*\| base64", run))  # the header value
            expands = re.compile(r"\$\{\{[^}]*(secrets\.|github\.token)|\$\{?(%s)\b" % "|".join(sorted(names) or ["(?!)"]))
            for line in run.splitlines():
                for match in re.finditer(r"\b(echo|printf)\b((?:\$\{\{.*?\}\}|\"[^\"]*\"|'[^']*'|[^;|&\"'])*)", line):
                    text, rest = match.group(2), line[match.end():]
                    if not expands.search(text) or text.strip().startswith('"::add-mask::'):
                        continue
                    if re.match(r"\| base64 -w0\)", rest):
                        continue
                    found.append(line.strip())
    return found


def test_no_script_prints_a_secret_or_a_token():
    assert [line for workflow in WF.values() for line in printed_secrets(workflow)] == []


@pytest.mark.parametrize("line", [
    'echo "$BENCHMARK_REPO_TOKEN"', 'echo "token is ${BENCHMARK_REPO_TOKEN}"', "printf '%s' \"$BENCHMARK_REPO_TOKEN\"",
    'echo "${{ secrets.BENCHMARK_REPO_TOKEN }}"', 'echo "$auth"', 'echo "$BENCHMARK_REPO_TOKEN" | cat'])
def test_a_planted_print_of_a_secret_is_found(line):
    run = 'auth="$(printf \'x:%s\' "$BENCHMARK_REPO_TOKEN" | base64 -w0)"\necho "::add-mask::$auth"\n' + line
    step = {"env": {"BENCHMARK_REPO_TOKEN": "${{ secrets.BENCHMARK_REPO_TOKEN }}"}, "run": run}
    assert printed_secrets({"jobs": {"j": {"steps": [step]}}}) == [line]


@pytest.mark.parametrize("workflow,job", SELF_HOSTED)
def test_the_header_of_a_push_applies_to_github_and_carries_the_token(tmp_path, workflow, job):
    pushes = [s for s in steps(workflow, job) if "git push" in s.get("run", "")]
    for number, step in enumerate(pushes):
        tail = step["run"][step["run"].index("git config user.name"):]
        seen = tmp_path / ("seen%d" % number)
        # git config reads the same environment as git push would, for the address the checkout set as origin.
        stub = ('git() { if [ "$1" = push ]; then command git config --get-urlmatch http.extraheader '
                'https://github.com/Aspose/benchmark.aspose.org-workflows > "%s"; fi; }\n' % seen.as_posix())
        (tmp_path / "push.sh").write_bytes((stub + tail).encode())
        env = dict(os.environ, PUSH_TOKEN="made-up-token", DIGEST_INPUT="d", PREVIOUS_DIGEST="p", TARGET_ENV="qa")
        done = subprocess.run([BASH, "-eo", "pipefail", "push.sh"], cwd=tmp_path, env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        header = base64.b64encode(b"x-access-token:made-up-token").decode()
        assert seen.read_text().strip() == "AUTHORIZATION: basic " + header
        assert done.stdout.splitlines() == ["::add-mask::" + header]


STORAGE_JOBS = [(name, job) for name, job in SELF_HOSTED if "secrets.CEPH_" in yaml.safe_dump(WF[name]["jobs"][job])]


def test_every_self_hosted_job_reads_the_storage_secrets():
    assert STORAGE_JOBS == SELF_HOSTED


@pytest.mark.parametrize("workflow,job", STORAGE_JOBS)
@pytest.mark.parametrize("endpoint,bucket,passes", [("e", "b", True), ("", "b", False), ("e", "", False)])
def test_the_first_step_refuses_an_empty_endpoint_or_bucket(tmp_path, workflow, job, endpoint, bucket, passes):
    (tmp_path / "first.sh").write_bytes(steps(workflow, job)[0]["run"].encode())
    env = dict(os.environ, DIGEST_INPUT="0" * 64, STORAGE_ENDPOINT=endpoint, STORAGE_BUCKET=bucket)
    done = subprocess.run([BASH, "-eo", "pipefail", "first.sh"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert (done.returncode == 0) is passes


# ---- at most 8 hosted jobs at once across these workflows (L072)

SLOTS = {"ubuntu-latest": ["linux-0", "linux-1", "linux-2"], "windows-latest": ["windows-0", "windows-1"],
         "macos-latest": ["macos-0"]}
SLOT_GROUP = "hosted-${{ matrix.slot }}"
# One job at a time each, beside the 6 slots.
SINGLE = ["file-judges-exam", "repository-tests"]


def test_every_hosted_job_holds_one_of_the_8_places():
    assert sum(len(v) for v in SLOTS.values()) + len(SINGLE) == 8
    for name, workflow in WF.items():
        for job, body in workflow["jobs"].items():
            if (name, job) in SELF_HOSTED:
                continue
            concurrency = body.get("concurrency") or workflow["concurrency"]
            group = concurrency["group"]
            if group in SINGLE:
                assert name == group + ".yml" and len(workflow["jobs"]) == 1, name
                continue
            assert group in (SLOT_GROUP, "hosted-linux-0"), (name, job, group)
            assert concurrency["queue"] == "max" and concurrency["cancel-in-progress"] is False
            if group == SLOT_GROUP and body["runs-on"] != "${{ matrix.runner }}":
                assert {e["slot"] for e in body["strategy"]["matrix"]["include"]} <= set(SLOTS[body["runs-on"]])
