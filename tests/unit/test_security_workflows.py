import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"


def workflow(name):
    path = WORKFLOWS / f"{name}.yml"
    assert path.is_file()
    return yaml.safe_load(path.read_text())


def test_weekly_and_manual_checks_are_read_only():
    config = workflow("security")
    assert set(config["on"]) == {"schedule", "workflow_dispatch"}
    assert re.fullmatch(r"\d+ \d+ \* \* [0-6]", config["on"]["schedule"][0]["cron"])
    assert config["permissions"] == {"contents": "read"}
    for job in config["jobs"].values():
        assert 0 < job["timeout-minutes"] <= 30
        assert "permissions" not in job
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", step["uses"])
                assert step["with"] == {"fetch-depth": 0, "persist-credentials": False}
    checks = str(config["jobs"])
    assert "uv export --locked --all-extras" in checks
    assert "pip-audit==" in checks and "--disable-pip --no-deps" in checks
    assert "gitleaks git --redact" in checks


@pytest.mark.parametrize("name", ["security", "release"])
def test_both_platforms_scanned_by_digest(name):
    steps = workflow(name)["jobs"]["image"]["steps"]
    scan = next(s for s in steps if "trivy image" in s.get("run", ""))
    script = scan["run"]
    assert re.search(r"[a-f0-9]{64}  trivy.tar.gz", script)
    assert "sha256sum -c -" in script
    assert "for arch in amd64 arm64" in script
    assert '--platform "linux/$arch"' in script
    assert '"$IMAGE@$digest"' in script
    assert "HIGH,CRITICAL" in script and "GITHUB_STEP_SUMMARY" in script
    assert "if (( findings > 0 )); then exit 1" in script
    forbidden = ("VulnerabilityID", "PkgName", "InstalledVersion", "@tsv", "--ignore-unfixed")
    assert all(field not in script for field in forbidden)
    assert ".FixedVersion" in script and "with fix" in script
    assert "[.Results[].Vulnerabilities[]?] | length" in script
    if name == "security":
        assert 'imagetools inspect "$IMAGE:latest"' in script
    else:
        assert scan["env"]["digest"] == "${{ steps.existing.outputs.digest || steps.build.outputs.digest }}"
        assert steps.index(scan) < len(steps) - 1 and "imagetools create" in steps[-1]["run"]
        assert "--format spdx-json" in script
        signed = [s["with"] for s in steps if "sbom-path" in s.get("with", {})]
        assert {s["sbom-path"] for s in signed} == {"amd64.spdx.json", "arm64.spdx.json"}
        assert all(s["subject-digest"] == scan["env"]["digest"] for s in signed)


@pytest.mark.parametrize("name", ["security", "ci"])
@pytest.mark.parametrize("command", ["gitleaks git --redact", "pip-audit=="])
def test_source_checks_fail_privately(name, command):
    scripts = [s.get("run", "") for job in workflow(name)["jobs"].values() for s in job["steps"]]
    script = next(s for s in scripts if command in s)
    scan = next(line for line in script.splitlines() if command in line)
    assert scan.endswith(">/dev/null 2>&1 || {")
    assert '>> "$GITHUB_STEP_SUMMARY"' in script
    assert "status=$?" in script and 'exit "$status"' in script


@pytest.mark.skipif(not shutil.which("jq") or not shutil.which("bash"), reason="requires jq and bash")
@pytest.mark.parametrize("name", ["security", "release"])
@pytest.mark.parametrize("severity", ["", "HIGH", "CRITICAL"])
def test_trivy_output_and_gate(name, severity, tmp_path):
    steps = workflow(name)["jobs"]["image"]["steps"]
    script = next(s["run"] for s in steps if "trivy image" in s.get("run", ""))
    # Exercise the actual scan loop without downloading tools or resolving an image.
    script = script[script.index('echo "### Trivy') :]
    stub = tmp_path / "trivy"
    stub.write_text("""#!/bin/bash
echo private-package >&2
if [[ "$*" == *spdx-json* ]]; then
  echo '{"name":"inventory"}'
else
  echo "$REPORT" > report.json
fi
""")
    stub.chmod(0o700)
    vuln = {"Severity": severity, "PkgName": "private-package", "VulnerabilityID": "private-id"}
    if severity == "CRITICAL":
        vuln["FixedVersion"] = "private-version"
    summary = tmp_path / "summary"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(summary),
            "IMAGE": "test",
            "digest": "sha256:test",
            "REPORT": json.dumps({"Results": [{"Vulnerabilities": [vuln] if severity else []}]}),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == int(bool(severity))
    output = summary.read_text()
    assert "private-" not in result.stdout + result.stderr + output
    high, critical = int(severity == "HIGH"), int(severity == "CRITICAL")
    for arch in ("amd64", "arm64"):
        assert f"linux/{arch} HIGH {high}, CRITICAL {critical}, with fix {critical}, without fix {high}" in output
        if name == "release":
            assert json.loads((tmp_path / f"{arch}.spdx.json").read_text())["name"] == f"inventory linux/{arch}"
