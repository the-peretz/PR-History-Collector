import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def workflow(name):
    path = ROOT / ".github/workflows" / f"{name}.yml"
    assert path.is_file()
    config = yaml.safe_load(path.read_text())
    assert config["permissions"] == {}
    for job in config["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"])
    return config


def test_release_requires_tested_main():
    config = workflow("release")
    assert set(config["on"]) == {"workflow_dispatch"}
    check = config["jobs"]["check"]
    assert check["permissions"] == {"actions": "read", "contents": "read"}
    assert "github.ref == 'refs/heads/main'" in check["if"]
    for fragment in ("ci.yml", "--commit", "$GITHUB_SHA", "--event push", "--branch main", "--status success"):
        assert fragment in str(check["steps"])
    for name in ("assets", "image"):
        assert config["jobs"][name]["needs"] == "check"


def test_signed_outputs():
    jobs = workflow("release")["jobs"]
    signing = {"id-token": "write", "attestations": "write"}
    assert jobs["assets"]["permissions"] == {**signing, "contents": "write"}
    assert jobs["image"]["permissions"] == {**signing, "contents": "read", "packages": "write"}
    assets = jobs["assets"]["steps"]
    image = jobs["image"]["steps"]
    for fragment in ("uv build --python 3.12", "git archive", "sha256sum", "gh release create"):
        assert fragment in str(assets)
    assert "--clobber" not in str(assets)
    paths = next(s["with"]["subject-path"] for s in assets if s.get("uses", "").startswith("actions/attest@"))
    assert set(paths.split()) == {
        "dist/*.whl", "dist/*.tar.gz", "dist/*.zip", "dist/python.cdx.json", "dist/SHA256SUMS"
    }
    assert "uv export --locked --all-extras --no-dev --format cyclonedx1.5" in str(assets)
    assert "sha256sum -- *.whl *.tar.gz *.zip python.cdx.json > SHA256SUMS" in str(assets)
    assert "dist/python.cdx.json dist/SHA256SUMS)" in str(assets)
    assert "linux/amd64,linux/arm64" in str(image)
    signature = next(s["with"] for s in image if s.get("uses", "").startswith("actions/attest@"))
    assert signature["subject-digest"] == "${{ steps.build.outputs.digest }}"
    assert signature["push-to-registry"] is True
    final = (ROOT / "deploy/docker/Dockerfile").read_text().split("FROM ")[-1]
    assert "LICENSE" in final and "/app/.venv" in final


def test_pypi_requires_verified_release():
    config = workflow("pypi")
    assert set(config["on"]) == {"workflow_dispatch", "workflow_run"}
    job = config["jobs"]["publish"]
    assert job["permissions"] == {"contents": "read", "attestations": "read", "id-token": "write"}
    assert job["environment"] == "pypi"
    for gate in ("refs/heads/main", "vars.PYPI_AUTO_PUBLISH", "conclusion == 'success'", "head_branch == 'main'"):
        assert gate in job["if"]
    steps = job["steps"]
    for fragment in ("gh release download", "gh attestation verify", "--source-digest", "--signer-workflow",
                     ".github/workflows/release.yml", ".whl", ".tar.gz"):
        assert fragment in str(steps[:-1])
    assert steps[-1]["uses"].startswith("pypa/gh-action-pypi-publish@")
    assert steps[-1]["with"]["attestations"] is True


def test_image_version_is_never_replaced():
    image = workflow("release")["jobs"]["image"]["steps"]
    build = next(step for step in image if step.get("id") == "build")
    assert "push-by-digest=true" in build["with"]["outputs"]
    assert "tags" not in build
    assert "steps.existing.outputs.digest == ''" in build["if"]
    existing = next(step for step in image if step.get("id") == "existing")
    assert "imagetools inspect" in existing["run"]
    assert "gh attestation verify" in existing["run"]
    assert '--source-digest "$GITHUB_SHA"' in existing["run"]
    assert 'if [[ -z "$existing" ]]' in image[-1]["run"]
