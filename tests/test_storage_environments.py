"""Every job that reads a storage secret declares the environment that holds it.

The CEPH_* secrets exist only on the qa and production environments, so a job
without the matching `environment:` gets empty values.
"""
import os
import re
import subprocess
import unittest
from pathlib import Path

import yaml

from tests.test_deploy_state import BASH

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
QA = {f"CEPH_QA_{n}" for n in ("ENDPOINT_URL", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET")}
PROD = {"CEPH_ENDPOINT_URL", "CEPH_PROD_ACCESS_KEY_ID",
        "CEPH_PROD_SECRET_ACCESS_KEY", "CEPH_PROD_BUCKET"}


def faults(workflow):
    out = []
    top = yaml.safe_dump({k: v for k, v in workflow.items() if k != "jobs"})
    if "CEPH_" in top:
        out.append("a CEPH_ name outside the jobs")
    for name, job in workflow["jobs"].items():
        text = yaml.safe_dump(job, width=10**6)
        if re.search(r"\bvars\.CEPH_", text):
            out.append(f"{name}: reads a CEPH_ variable")
        if re.search(r"secrets\s*\[", text) or job.get("secrets") == "inherit":
            out.append(f"{name}: reads secrets this test cannot name")
        environment = job.get("environment")
        if isinstance(environment, dict):
            environment = environment.get("name")
        for secret in re.findall(r"\bsecrets\.(CEPH_\w+)", text):
            needed = "qa" if secret in QA else "production" if secret in PROD else None
            if needed is None or environment != needed:
                out.append(f"{name}: {secret} with environment {environment}")
    return out


class StorageEnvironmentTest(unittest.TestCase):
    def test_every_workflow(self):
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            with self.subTest(path.name):
                self.assertEqual(faults(yaml.safe_load(path.read_text(encoding="utf-8"))), [])

    def test_planted_faults_are_found(self):
        def job(secret, **more):
            step = {"env": {"X": "${{ secrets.%s }}" % secret}}
            return {"jobs": {"j": dict(steps=[step], **more)}}
        for bad in (job("CEPH_PROD_BUCKET"),
                    job("CEPH_PROD_BUCKET", environment="qa"),
                    job("CEPH_QA_BUCKET", environment={"name": "production"}),
                    job("CEPH_OTHER", environment="qa")):
            self.assertTrue(faults(bad), bad)
        self.assertEqual(faults(job("CEPH_QA_BUCKET", environment="qa")), [])


class EmptyStorageValueTest(unittest.TestCase):
    """An empty secret stops the job in its first step, before anything is built or uploaded."""

    def test_first_step_refuses_an_empty_endpoint_or_bucket(self):
        seen = 0
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
                if "secrets.CEPH_" not in yaml.safe_dump(job, width=10**6):
                    continue
                seen += 1
                script = job["steps"][0].get("run", "")
                for endpoint, bucket, passes in (("e", "b", True), ("", "b", False), ("e", "", False)):
                    env = dict(os.environ, DIGEST_INPUT="0" * 64,
                               STORAGE_ENDPOINT=endpoint, STORAGE_BUCKET=bucket)
                    done = subprocess.run([BASH, "-c", script], env=env, capture_output=True)
                    self.assertEqual(done.returncode == 0, passes, (path.name, name, endpoint, bucket))
        self.assertEqual(seen, 4)


if __name__ == "__main__":
    unittest.main()
