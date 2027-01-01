"""The shell steps of .github/workflows/live-agent.yml that decide what a live run connects to.

The scripts are taken from the workflow file and run with bash, as a runner would. Actions
itself is not exercised.
"""

import atexit
import functools
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the workflow runs on Linux")

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github" / "workflows" / "live-agent.yml").read_text(encoding="utf-8")
MARKER = "examples/governed_refunds/LIVE_RUN_REQUEST"
URL, MODEL = "https://api.anthropic.com/v1", "claude-sonnet-5-6"


def step(name):
    blocks = re.split(r"\n      (?:# [^\n]*\n      )?- ", WORKFLOW)
    (block,) = [b for b in blocks if b.startswith(f"name: {name}\n")]
    return block


def script(name):
    body = step(name).split("\n        run: |\n", 1)[1]
    lines = []
    for line in body.split("\n"):
        if line and not line.startswith("          "):
            break
        lines.append(line)
    return textwrap.dedent("\n".join(lines))


@functools.cache
def path_with_python():
    """PATH as actions/setup-python leaves it: a step that calls `python` gets the interpreter of this run.

    Many systems have only `python3`. Without a `python` beside the interpreter, as in /usr/bin, a wrapper stands in.
    """
    directory = Path(sys.executable).parent
    if not (directory / "python").exists():
        directory = Path(tempfile.mkdtemp(prefix="adl-python-"))
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
        (directory / "python").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        (directory / "python").chmod(0o755)
    return f"{directory}{os.pathsep}{os.environ['PATH']}"


def bash(name, directory, **env):
    output = directory / "github_output"
    output.write_text("")
    done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script(name)], cwd=directory,
                          env={"PATH": path_with_python(), "GITHUB_OUTPUT": str(output), **env},
                          capture_output=True, text=True, timeout=30)
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return done.returncode, done.stdout + done.stderr, values


def settings(tmp_path, marker=None, url="", model=""):
    if marker is not None:
        (tmp_path / MARKER).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / MARKER).write_bytes(marker.encode())
    return bash("Endpoint settings", tmp_path, VARIABLE_BASE_URL=url, VARIABLE_MODEL=model)


@pytest.mark.parametrize("key, live, expected_code", [("", "false", 1), ("sk-something", "true", 0)])
def test_gate(tmp_path, key, live, expected_code):
    code, text, values = bash("Check for an API key", tmp_path, ADL_LLM_API_KEY=key)
    assert code == expected_code and values == {"live": live}
    assert ("is missing" in text) is (not key) and (not key or key not in text)


def test_paid_run_is_manual_reviewed_main_and_protected():
    triggers = WORKFLOW.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert "workflow_dispatch:" in triggers and "push:" not in triggers and "pull_request:" not in triggers
    assert "type: boolean" in triggers and "default: false" in triggers
    assert "github.event_name == 'workflow_dispatch'" in WORKFLOW
    assert "github.ref == 'refs/heads/main'" in WORKFLOW
    assert "&& inputs.confirm_paid_run" in WORKFLOW
    assert "environment: adl-live" in WORKFLOW
    assert "persist-credentials: false" in WORKFLOW
    assert not (ROOT / MARKER).exists()


@pytest.mark.parametrize("url, model", [("", ""), (URL, ""), ("", MODEL), (URL, MODEL)])
def test_only_approved_endpoint_and_model(tmp_path, url, model):
    code, text, values = settings(tmp_path, url=url, model=model)
    assert code == 0, text
    assert values == {"base_url": URL, "model": MODEL}


@pytest.mark.parametrize("marker", [
    "", "ADL_LLM_BASE_URL=https://other.example/v1\nADL_LLM_MODEL=other\n",
    "ADL_LLM_API_KEY=sk-planted\n", "PATH=/tmp\n", "live=true\n",
    "ADL_LLM_BASE_URL=$(touch pwned)\n",
])
def test_marker_cannot_redirect_paid_run(tmp_path, marker):
    code, text, values = settings(tmp_path, marker, url=URL, model=MODEL)
    assert code == 0 and values == {"base_url": URL, "model": MODEL}
    assert "sk-planted" not in text and not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("url", [
    "https://other.example/v1", "https://api.anthropic.com.evil.test/v1",
    "https://api.anthropic.com@evil.test/v1", "https://api.anthropic.com:8443/v1",
    "https://api.anthropic.com/v1/", "https://api.anthropic.com/v1?key=1",
    "https://api.anthropic.com/v1#x", "http://api.anthropic.com/v1",
    "https://", "https://user:pw@example.com", "https://exa mple.com", "ftp://example.com",
    "https://example.com/$(touch pwned)", "https://example.com/`touch pwned`", "https://example.com;touch pwned",
    "https://api.anthropic.com/v1\nmodel=other",
])
def test_bad_urls(tmp_path, url):
    code, text, values = settings(tmp_path, url=url, model=MODEL)
    assert code == 1 and values == {} and "not approved" in text
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("model", ["other-model", "a b", "$(touch pwned)", "a;b", "a=b", "mod\u00e8le",
                                      "a\tb", "m\nlive=true"])
def test_bad_models(tmp_path, model):
    code, text, values = settings(tmp_path, url=URL, model=model)
    assert code == 1 and values == {} and "not approved" in text
    assert not (tmp_path / "pwned").exists()


def test_marker_that_is_a_link_has_no_effect(tmp_path):
    (tmp_path / "real").write_text("ADL_LLM_BASE_URL=https://other.example/v1")
    (tmp_path / MARKER).parent.mkdir(parents=True)
    (tmp_path / MARKER).symlink_to(tmp_path / "real")
    code, text, values = settings(tmp_path)
    assert code == 0 and values == {"base_url": URL, "model": MODEL}


def test_key_is_given_only_to_the_steps_that_need_it():
    named = re.findall(r"\n      (?:# [^\n]*\n      )?- name: ([^\n]+)", WORKFLOW)
    with_key = [n for n in named if "secrets." in step(n)]
    assert with_key == ["Check for an API key", "Live run under three user ids",
                        "Prepare the output for upload (no API key)"]
    assert "${{ steps.endpoint.outputs.base_url }}" in step("Live run under three user ids")
