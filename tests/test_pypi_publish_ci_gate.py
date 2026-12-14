"""Tests for the CI release gate (`ci_gate`) in scripts/pypi-publish.sh.

Codifies card b89130a5 (owner directive 2026-12-14): a release train
departs ONLY with green CI on the release commit. The gate function is
extracted from the script and exercised under bash with a fake curl on
PATH; a structural pin keeps the invocation before the first PyPI upload
and asserts no bypass flag exists.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pypi-publish.sh"

WORKFLOW_PATH = ".github/workflows/ci.yml"


def _extract_ci_gate() -> str:
    src = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"(?ms)^ci_gate\(\) \{.*?^}$", src)
    return m.group(0)


@pytest.fixture(scope="module")
def ci_gate_src() -> str:
    return _extract_ci_gate()


# --- fake curl ---------------------------------------------------------


FAKE_CURL_SRC = """\
#!/usr/bin/env bash
out=""
args=("$@")
i=0
while [[ $i -lt ${#args[@]} ]]; do
  if [[ "${args[$i]}" == "-o" ]]; then out="${args[$((i+1))]}"; fi
  i=$((i+1))
done
echo "curl: $*" >> "${FAKE_CURL_LOG:?}"
if [[ -n "${FAKE_CURL_EXIT:-}" ]]; then exit "${FAKE_CURL_EXIT}"; fi
if [[ -n "${FAKE_CURL_BODY:-}" ]]; then cp "${FAKE_CURL_BODY}" "$out" 2>/dev/null || :; fi
echo "${FAKE_CURL_CODE:-200}"
"""


def _install_fake_curl(bin_dir: Path, log: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL_SRC)
    curl.chmod(0o755)
    log.write_text("")


# --- git repo + API payload helpers ------------------------------------------


def _git(*args: str, cwd: Path) -> str:
    r = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"git {args} failed: {r.stderr}"
    return r.stdout


def _init_repo(tmp_path: Path, remote_url: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-b", "main", cwd=repo)
    (repo / "f.txt").write_text("x")
    _git("add", ".", cwd=repo)
    _git(
        "-c",
        "user.email=example@example.com",
        "-c",
        "user.name=t",
        "commit",
        "-m",
        "init",
        cwd=repo,
    )
    _git("remote", "add", "origin", remote_url, cwd=repo)
    return repo


def _run_obj(**kw):
    base = {
        "id": 1,
        "name": "CI",
        "path": WORKFLOW_PATH,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
    }
    base.update(kw)
    return base


def _payload(runs: list) -> str:
    return json.dumps({"total_count": len(runs), "workflow_runs": runs})


# --- gate runner ----------------------------------------------------------


def _run_gate(
    tmp_path: Path,
    ci_gate_src: str,
    remote_url: str,
    mode: str,
    env_extra: dict[str, str],
) -> tuple[int, str]:
    """Extract ci_gate() into a scratch dir and run it under bash with a
    fake curl on PATH and a scratch git repo as cwd."""
    bin_dir = tmp_path / "bin"
    log = tmp_path / "fake_curl.log"
    _install_fake_curl(bin_dir, log)
    repo = _init_repo(tmp_path, remote_url)
    inc = tmp_path / "ci_gate.inc.sh"
    inc.write_text(ci_gate_src)
    runner = tmp_path / "gate_runner.sh"
    runner.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            export PATH="{bin_dir}:$PATH"
            . "{inc}"
            cd "{repo}"
            if ci_gate "{mode}"; then echo "GATE_RC=0"; else echo "GATE_RC=1"; fi
            """
        )
    )
    env = dict(os.environ)
    for k in ("GHCR_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        env.pop(k, None)
    env.update(env_extra)
    env["FAKE_CURL_LOG"] = str(log)
    r = subprocess.run(
        ["bash", str(runner)], capture_output=True, text=True, env=env, cwd=str(tmp_path)
    )
    out = r.stdout + r.stderr
    m = re.search(r"GATE_RC=(\d)", out)
    assert m, f"runner produced no GATE_RC marker:\n{out}"
    return int(m.group(1)), out


def _gate_publish(
    tmp_path, ci_gate_src, env_extra, remote_url="https://github.com/vesmaro/vesma.git"
):
    return _run_gate(tmp_path, ci_gate_src, remote_url, "publish", env_extra)


def _gate_info(tmp_path, ci_gate_src, env_extra, remote_url="https://github.com/vesmaro/vesma.git"):
    return _run_gate(tmp_path, ci_gate_src, remote_url, "info", env_extra)


# --- publish-mode verdicts ---------------------------------------------------


def test_publish_green_run_passes(tmp_path, ci_gate_src):
    body = tmp_path / "green.json"
    body.write_text(_payload([_run_obj(id=42, conclusion="success")]))
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {
            "GH_TOKEN": "t",
            "FAKE_CURL_BODY": str(body),
        },
    )
    assert rc == 0
    assert "is GREEN" in out
    assert "release gate satisfied" in out
    assert "CI on vesmaro/vesma@" in out


def test_publish_red_refuses(tmp_path, ci_gate_src):
    body = tmp_path / "red.json"
    body.write_text(
        _payload(
            [
                _run_obj(id=1, conclusion="failure"),
                _run_obj(id=2, conclusion="cancelled"),
            ]
        )
    )
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {
            "GH_TOKEN": "t",
            "FAKE_CURL_BODY": str(body),
        },
    )
    assert rc == 1
    assert "is RED" in out
    assert "cancelled, failure" in out


def test_publish_inflight_refuses(tmp_path, ci_gate_src):
    body = tmp_path / "inflight.json"
    body.write_text(_payload([_run_obj(id=7, status="in_progress", conclusion=None)]))
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {
            "GH_TOKEN": "t",
            "FAKE_CURL_BODY": str(body),
        },
    )
    assert rc == 1
    assert "STILL IN FLIGHT" in out
    assert "wait for it to finish" in out


def test_publish_no_run_refuses(tmp_path, ci_gate_src):
    body = tmp_path / "norun.json"
    body.write_text(_payload([_run_obj(id=3, path=".github/workflows/release.yml")]))
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {
            "GH_TOKEN": "t",
            "FAKE_CURL_BODY": str(body),
        },
    )
    assert rc == 1
    assert "NO CI run on commit" in out


def test_publish_empty_list_refuses(tmp_path, ci_gate_src):
    body = tmp_path / "empty.json"
    body.write_text(_payload([]))
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {
            "GH_TOKEN": "t",
            "FAKE_CURL_BODY": str(body),
        },
    )
    assert rc == 1
    assert "NO CI run on commit" in out


def test_publish_api_401_refuses(tmp_path, ci_gate_src):
    body = tmp_path / "resp.json"
    body.write_text("{}")
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {
            "GH_TOKEN": "t",
            "FAKE_CURL_BODY": str(body),
            "FAKE_CURL_CODE": "401",
        },
    )
    assert rc == 1
    assert "HTTP 401" in out
    assert "fail closed" in out


def test_publish_api_down_refuses(tmp_path, ci_gate_src):
    body = tmp_path / "resp.json"
    body.write_text("")
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {
            "GH_TOKEN": "t",
            "FAKE_CURL_EXIT": "7",
        },
    )
    assert rc == 1
    assert "GitHub API request failed" in out
    assert "fail closed" in out


def test_publish_no_token_refuses(tmp_path, ci_gate_src):
    rc, out = _gate_publish(tmp_path, ci_gate_src, {})
    assert rc == 1
    assert "no GitHub token" in out
    log = tmp_path / "fake_curl.log"
    assert log.read_text() == "", "curl must not be called without a token"


def test_publish_malformed_json_refuses(tmp_path, ci_gate_src):
    body = tmp_path / "bad.json"
    body.write_text("not json at all")
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {
            "GH_TOKEN": "t",
            "FAKE_CURL_BODY": str(body),
        },
    )
    assert rc == 1
    assert "could not read/parse the GitHub API response" in out
    assert "fail closed" in out


def test_publish_ssh_remote_parses(tmp_path, ci_gate_src):
    body = tmp_path / "green_ssh.json"
    body.write_text(_payload([_run_obj(id=5, conclusion="success")]))
    rc, out = _gate_publish(
        tmp_path,
        ci_gate_src,
        {"GH_TOKEN": "t", "FAKE_CURL_BODY": str(body)},
        remote_url="git@github.com:vesmaro/vesma.git",
    )
    assert rc == 0
    assert "is GREEN" in out
    log = (tmp_path / "fake_curl.log").read_text()
    assert "repos/vesmaro/vesma/actions/runs" in log


# --- info mode (check/dry-run: informational, never fails) -------------------


@pytest.mark.parametrize(
    "case",
    [
        "green",
        "red",
        "inflight",
        "norun",
        "no_token",
    ],
)
def test_info_mode_never_fails(tmp_path, ci_gate_src, case):
    env_extra = {"GH_TOKEN": "t"}
    if case in ("green", "red", "inflight", "norun"):
        body = tmp_path / f"info_{case}.json"
        if case == "green":
            body.write_text(_payload([_run_obj(id=9, conclusion="success")]))
        elif case == "red":
            body.write_text(_payload([_run_obj(id=1, conclusion="failure")]))
        elif case == "inflight":
            body.write_text(_payload([_run_obj(id=2, status="in_progress", conclusion=None)]))
        else:
            body.write_text(_payload([]))
        env_extra["FAKE_CURL_BODY"] = str(body)
    else:
        env_extra = {}
    rc, out = _gate_info(tmp_path, ci_gate_src, env_extra)
    assert rc == 0
    assert "[CI gate info]" in out


# --- structural pin ----------------------------------------------------------


def test_structural_pin_gate_before_first_upload():
    src = SCRIPT.read_text(encoding="utf-8")
    # gate defined before invoked
    assert src.index("ci_gate() {") < src.index("elif ci_gate publish; then")
    # gate sits after the tag checks (G1/G2) and before the first upload
    assert src.index("ERROR [G1]") < src.index("elif ci_gate publish; then")
    assert src.index("elif ci_gate publish; then") < src.index("twine upload --non-interactive")
    # no bypass flag anywhere
    for forbidden in ("--skip-ci", "--no-ci", "--force-publish", "--skip-gate"):
        assert forbidden not in src
