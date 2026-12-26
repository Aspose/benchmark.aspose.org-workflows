"""Offline tests: python3 -m unittest discover -s tests (needs bash, curl, PyYAML).

The smoke test runs against a local HTTP server. The workflow tests run the
real `run:` blocks of deploy-qa.yml and deploy-prod.yml from the sync step on,
with aws, git, jq, tar and the GitHub API replaced by shell functions.
"""
import contextlib
import functools
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import deploy_state  # noqa: E402

# From PowerShell, "bash" on Windows is WSL: name Git Bash there.
BASH = shutil.which("bash") if os.name != "nt" else r"C:\Program Files\Git\bin\bash.exe"
FULL = {
    "index.html": "home",
    "about/index.html": "about",
    "benchmarks/index.html": "benchmarks",
    "cells/index.html": "cells",
    "cells/python/index.html": "cells python",
    "sitemap.xml": "<urlset/>",
}
# Shaped like the two existing releases: no /benchmarks/, /about/ or sitemap.
NO_FIXED_PAGES = {
    "index.html": "home",
    "cells/index.html": "cells",
    "slides/index.html": "slides",
    "words/index.html": "words",
    "cells/python/index.html": "cells python",
}


def write_site(directory, files):
    for name, body in files.items():
        path = Path(directory, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    Path(directory).mkdir(parents=True, exist_ok=True)


class Server:
    def __init__(self, directory):
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        handler = functools.partial(Quiet, directory=str(directory))
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class TempCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)


class SmokeTest(TempCase):
    def run_smoke(self, release, served):
        write_site(self.tmp / "release", release)
        write_site(self.tmp / "served", served)
        out = io.StringIO()
        with Server(self.tmp / "served") as server, contextlib.redirect_stdout(out):
            code = deploy_state.smoke(str(self.tmp / "release"), server.url)
        return code, out.getvalue()

    def test_release_without_the_old_fixed_pages_passes(self):
        code, log = self.run_smoke(NO_FIXED_PAGES, NO_FIXED_PAGES)
        self.assertEqual(code, 0, log)
        self.assertEqual(log.count("GET "), 4, log)
        self.assertNotIn("/about/", log)

    def test_choice_is_deterministic(self):
        names = list(NO_FIXED_PAGES)
        self.assertEqual(deploy_state.choose_paths(names), deploy_state.choose_paths(names[::-1]))
        self.assertEqual(deploy_state.choose_paths(names)[0], ["/", "/cells/", "/slides/", "/words/"])

    def test_sitemap_is_still_checked_when_the_release_has_one(self):
        served = {k: v for k, v in FULL.items() if k != "sitemap.xml"}
        code, log = self.run_smoke(FULL, served)
        self.assertEqual(code, 1, log)

    def test_missing_page_fails(self):
        served = {k: v for k, v in NO_FIXED_PAGES.items() if k != "slides/index.html"}
        code, log = self.run_smoke(NO_FIXED_PAGES, served)
        self.assertEqual(code, 1, log)
        self.assertIn("GET /slides/ -> HTTP 404", log)

    def test_empty_page_fails(self):
        broken = dict(NO_FIXED_PAGES, **{"words/index.html": ""})
        code, log = self.run_smoke(broken, broken)
        self.assertEqual(code, 1, log)

    def test_release_without_a_home_page_fails(self):
        release = {k: v for k, v in NO_FIXED_PAGES.items() if k != "index.html"}
        code, log = self.run_smoke(release, release)
        self.assertEqual(code, 1, log)

    def test_empty_release_fails(self):
        code, log = self.run_smoke({}, NO_FIXED_PAGES | {"index.html": ""})
        self.assertEqual(code, 1, log)

    def test_fewer_than_three_pages_is_said_in_the_log(self):
        release = {"index.html": "home", "cells/index.html": "cells"}
        code, log = self.run_smoke(release, release)
        self.assertEqual(code, 0, log)
        self.assertIn("only 1 page(s)", log)

    def test_connection_error_is_a_failure_not_a_crash(self):
        write_site(self.tmp / "release", FULL)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(deploy_state.smoke(str(self.tmp / "release"), "http://127.0.0.1:1"), 1)


class RecordTest(TempCase):
    def test_first_success_writes_null_previous(self):
        path = str(self.tmp / "releases" / "live.json")
        deploy_state.record_success(path, "qa", "aaa", "", "url")
        data = json.loads(Path(path).read_text())
        self.assertEqual(data["qa"]["digest"], "aaa")
        self.assertIsNone(data["qa"]["previous"])
        self.assertIsNone(data["production"]["digest"])

    def test_first_failure_leaves_no_live_digest_and_success_clears_it(self):
        path = str(self.tmp / "live.json")
        deploy_state.record_failure(path, "qa", "bad", "url")
        data = json.loads(Path(path).read_text())
        self.assertIsNone(data["qa"]["digest"])
        self.assertEqual(data["qa"]["failed"]["digest"], "bad")
        deploy_state.record_success(path, "qa", "good", "", "url")
        self.assertNotIn("failed", json.loads(Path(path).read_text())["qa"])


class Workflow(TempCase):
    """Runs the steps of one deploy job from the sync step on."""

    def simulate(self, name, release, previous="", previous_files=None, fail=()):
        steps = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
        steps = next(iter(steps["jobs"].values()))["steps"]
        start = next(i for i, s in enumerate(steps) if s["name"].startswith("Sync to the"))
        work, bucket, site = self.tmp / "work", self.tmp / "bucket", self.tmp / "site"
        write_site(site, release)
        write_site(self.tmp / "old", previous_files or {})
        write_site(bucket, {"preexisting.html": "x"})
        shutil.copytree(ROOT / "scripts", work / "scripts")
        env = {"SITE_DIR": site.as_posix(), "RUNNER_TEMP": (self.tmp / "rt").as_posix(),
               "BENCHMARK_REPO_TOKEN": "placeholder", "PRIVATE_REPO": "placeholder", "DIGEST_INPUT": "new",
               "STORAGE_ENDPOINT": "placeholder", "STORAGE_BUCKET": "placeholder"}
        prefix = "PREVIOUS_QA_DIGEST" if "qa" in name else "PREVIOUS_PROD_DIGEST"
        env[prefix] = previous
        github_env = self.tmp / "github_env"
        github_env.write_text("")
        (self.tmp / "git.log").write_text("")
        python = Path(sys.executable).as_posix()
        copy = (
            "import shutil,sys; shutil.rmtree(sys.argv[2], ignore_errors=True); "
            "shutil.copytree(sys.argv[1], sys.argv[2])"
        )
        stubs = "\n".join([
            'python3() { "%s" "$@"; }' % python,
            'aws() { case "$3" in *rollback-site) [ -z "$FAIL_RESTORE" ] || return 1;; esac; '
            'python3 -c "%s" "$3" "%s"; }' % (copy, bucket.as_posix()),
            'git() { echo "$*" >> "%s"; }' % (self.tmp / "git.log").as_posix(),
            "curl() { :; }",
            "jq() { echo url; }",
            'tar() { python3 -c "%s" "%s" "${@: -1}"; }' % (copy, (self.tmp / "old").as_posix()),
            "",
        ])
        ran, failed = [], False
        with Server(bucket) as server:
            env["QA_BASE_URL"] = env["PROD_BASE_URL"] = server.url
            outcomes = {}
            for step in steps[start:]:
                condition = step.get("if", "success()")
                values = dict(env)
                values.update(l.split("=", 1) for l in github_env.read_text().split())
                if not self.evaluate(condition, values, outcomes, failed):
                    continue
                ran.append(step["name"])
                run = step["run"]
                run = run.replace("${{ inputs.digest }}", "new")
                run = re.sub(r"\$\{\{ (vars|secrets)\.\w+ \}\}", "placeholder", run)
                run = re.sub(r"\$\{\{ github\.\w+ \}\}", "x", run)
                values["GITHUB_ENV"] = github_env.as_posix()
                values["FAIL_RESTORE"] = "1" if "restore" in fail else ""
                if "Leak scan" in step["name"] or "leak scan" in step["name"]:
                    code = 1 if "leak" in fail else 0
                else:
                    script = self.tmp / "step.sh"
                    script.write_text(stubs + run, encoding="utf-8", newline="\n")
                    done = subprocess.run(
                        [BASH, script.as_posix()], cwd=work, env={**os.environ, **values},
                        capture_output=True, text=True,
                    )
                    code = done.returncode
                    self.log = done.stdout + done.stderr
                outcomes[step.get("id")] = "success" if code == 0 else "failure"
                failed = failed or code != 0
        live = work / "releases" / "live.json"
        data = json.loads(live.read_text()) if live.exists() else None
        served = sorted(p.relative_to(bucket).as_posix() for p in bucket.rglob("*") if p.is_file())
        return ran, data, served

    @staticmethod
    def evaluate(condition, env, outcomes, failed):
        expr = condition.replace("&&", " and ").replace("||", " or ")
        expr = expr.replace("failure()", str(failed)).replace("cancelled()", "False")
        expr = expr.replace("success()", str(not failed)).replace("inputs.digest", "'new'")
        expr = re.sub(r"env\.(\w+)", lambda m: repr(env.get(m.group(1), "")), expr)
        expr = re.sub(r"steps\.(\w+)\.outcome", lambda m: repr(outcomes.get(m.group(1), "skipped")), expr)
        return eval(expr, {"__builtins__": {}})


BROKEN = dict(NO_FIXED_PAGES, **{"words/index.html": ""})
ROLLBACK = "Auto-rollback after a failed deploy"
FAILED = "Record a failed deploy that was not restored"
SUCCESS = "Record the new live digest in releases/live.json"


class QaWorkflowTest(Workflow):
    name = "deploy-qa.yml"
    env_key = "qa"

    def test_successful_first_deploy(self):
        ran, data, _ = self.simulate(self.name, NO_FIXED_PAGES)
        self.assertIn(SUCCESS, ran, self.log)
        self.assertEqual(data[self.env_key]["digest"], "new", self.log)
        self.assertNotIn(ROLLBACK, ran)
        self.assertNotIn(FAILED, ran)

    def test_failed_first_deploy_is_recorded_and_nothing_is_deleted(self):
        ran, data, served = self.simulate(self.name, BROKEN)
        self.assertEqual([s for s in (ROLLBACK, FAILED, SUCCESS) if s in ran], [FAILED], self.log)
        self.assertIsNone(data[self.env_key]["digest"])
        self.assertEqual(data[self.env_key]["failed"]["digest"], "new")
        self.assertEqual(served, sorted(BROKEN))
        self.assertIn("push origin HEAD:main", (self.tmp / "git.log").read_text())

    def test_normal_rollback_restores_the_previous_release(self):
        ran, data, served = self.simulate(self.name, BROKEN, previous="old", previous_files=FULL)
        self.assertEqual([s for s in (ROLLBACK, FAILED, SUCCESS) if s in ran], [ROLLBACK], self.log)
        self.assertIsNone(data)  # live.json is not rewritten
        self.assertIn("about/index.html", served)

    def test_failed_rollback_is_recorded(self):
        ran, data, _ = self.simulate(self.name, BROKEN, previous="old", previous_files=FULL, fail=("restore",))
        self.assertEqual([s for s in (ROLLBACK, FAILED, SUCCESS) if s in ran], [ROLLBACK, FAILED], self.log)
        self.assertEqual(data[self.env_key]["failed"]["digest"], "new")

    def test_redeploy_of_the_live_digest_that_fails_is_recorded(self):
        ran, data, _ = self.simulate(self.name, BROKEN, previous="new")
        self.assertEqual([s for s in (ROLLBACK, FAILED, SUCCESS) if s in ran], [FAILED], self.log)

    def test_yaml_parses_and_run_blocks_are_valid_shell(self):
        for path in (ROOT / ".github" / "workflows").glob("*.yml"):
            for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values():
                for step in job["steps"]:
                    if "run" in step:
                        script = self.tmp / "check.sh"
                        script.write_text(step["run"], encoding="utf-8", newline="\n")
                        subprocess.run([BASH, "-n", script.as_posix()], check=True)


class DigestGuardTest(TempCase):
    """Every job starts by refusing a digest that is not a SHA-256, before any script reads it."""

    def guard(self, path, job, value):
        first = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"][job]["steps"][0]
        self.assertTrue(first["name"].startswith("Guard - the digest"), (path.name, job))
        script = self.tmp / "guard.sh"
        script.write_text(first["run"], encoding="utf-8", newline="\n")
        env = dict(os.environ, DIGEST_INPUT=value, STORAGE_ENDPOINT="placeholder", STORAGE_BUCKET="placeholder")
        return subprocess.run([BASH, script.as_posix()], env=env, capture_output=True, cwd=self.tmp).returncode

    def test_only_a_sha256_passes_and_no_script_pastes_the_input(self):
        marker = self.tmp / "injected"
        bad = ["", "a" * 63, "A" * 64, "a" * 65, "$(touch injected)", "a" * 64 + "; touch injected", "a" * 64 + "\nx"]
        for path in (ROOT / ".github" / "workflows").glob("*.yml"):
            jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
            for job, body in jobs.items():
                for step in body["steps"]:
                    self.assertNotIn("inputs.digest", step.get("run", ""), (path.name, job, step.get("name")))
                # The guard step belongs to the deploy workflows; the others check their inputs in their own way.
                if path.name not in ("deploy-qa.yml", "deploy-prod.yml", "rollback.yml"):
                    continue
                self.assertEqual(self.guard(path, job, "0123456789abcdef" * 4), 0, (path.name, job))
                for value in bad:
                    self.assertNotEqual(self.guard(path, job, value), 0, (path.name, job, value))
        self.assertFalse(marker.exists())


class ProdWorkflowTest(QaWorkflowTest):
    name = "deploy-prod.yml"
    env_key = "production"


class QaLeakScanTest(Workflow):
    def test_leak_scan_failure_after_the_sync_is_recorded(self):
        ran, data, _ = self.simulate("deploy-qa.yml", FULL, fail=("leak",))
        self.assertEqual([s for s in (ROLLBACK, FAILED, SUCCESS) if s in ran], [FAILED])
        self.assertEqual(data["qa"]["failed"]["digest"], "new")


del Workflow

if __name__ == "__main__":
    unittest.main()
