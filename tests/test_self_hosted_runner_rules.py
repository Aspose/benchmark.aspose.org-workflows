"""The jobs that run on a self-hosted runner, the owner's PC, in the workflows of the public workflows repository
(L072). Anybody can see that repository, so only a dispatch may reach such a job, and its public log must not
show the folders of that PC. The same file runs in the benchmark repository (tools/workflows/, the source) and
in the workflows repository (.github/workflows/).

GitHub prints the runner name, the runner group name and the machine name in "Set up job", before the first step:
no workflow file can hide those lines."""
from __future__ import annotations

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
