"""The shell steps of .github/workflows/live-agent.yml that decide what a live run connects to.

The scripts are taken from the workflow file and run with bash, as a runner would. Actions
itself is not exercised.
"""

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the workflow runs on Linux")

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github" / "workflows" / "live-agent.yml").read_text(encoding="utf-8")
MARKER = "examples/governed_refunds/LIVE_RUN_REQUEST"
URL, MODEL = "https://api.example.com/v1/", "vendor-model-4.5"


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


def bash(name, directory, **env):
    output = directory / "github_output"
    output.write_text("")
    done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script(name)], cwd=directory,
                          env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output), **env},
                          capture_output=True, text=True, timeout=30)
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return done.returncode, done.stdout + done.stderr, values


def settings(tmp_path, marker=None, url="", model=""):
    if marker is not None:
        (tmp_path / MARKER).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / MARKER).write_bytes(marker.encode())
    return bash("Endpoint settings", tmp_path, VARIABLE_BASE_URL=url, VARIABLE_MODEL=model)


@pytest.mark.parametrize("key, live", [("", "false"), ("sk-something", "true")])
def test_gate(tmp_path, key, live):
    code, text, values = bash("Check for an API key", tmp_path, ADL_LLM_API_KEY=key)
    assert code == 0 and values == {"live": live}
    assert ("live run skipped" in text) is (not key) and (not key or key not in text)


def test_no_default_endpoint_is_written_into_the_workflow():
    assert "openai.com" not in WORKFLOW
    assert "vars.ADL_LLM_BASE_URL ||" not in WORKFLOW and "vars.ADL_LLM_MODEL ||" not in WORKFLOW


@pytest.mark.parametrize("url, model", [("", ""), (URL, ""), ("", MODEL)])
def test_empty_settings_fail_with_a_clear_message(tmp_path, url, model):
    code, text, values = settings(tmp_path, url=url, model=model)
    assert code == 1 and values == {} and "is empty" in text


@pytest.mark.parametrize("marker", [None, "", "\n\n"])
def test_repository_variables(tmp_path, marker):
    code, text, values = settings(tmp_path, marker, url=URL, model=MODEL)
    assert code == 0, text
    assert values == {"base_url": URL, "model": MODEL}


@pytest.mark.parametrize("marker", [
    f"ADL_LLM_BASE_URL={URL}\nADL_LLM_MODEL={MODEL}\n", f"ADL_LLM_MODEL={MODEL}\nADL_LLM_BASE_URL={URL}",
    f"ADL_LLM_BASE_URL={URL}\r\nADL_LLM_MODEL={MODEL}\r\n",
], ids=["plain", "reordered-no-newline", "crlf"])
def test_marker_file(tmp_path, marker):
    code, text, values = settings(tmp_path, marker, url="https://other.example", model="other")
    assert code == 0, text
    assert values == {"base_url": URL, "model": MODEL}


@pytest.mark.parametrize("url, model", [
    ("https://host.example:8443/a/b", "org/model:free"), ("https://10.0.0.1", "m"),
])
def test_accepted_values(tmp_path, url, model):
    code, text, values = settings(tmp_path, f"ADL_LLM_BASE_URL={url}\nADL_LLM_MODEL={model}\n")
    assert code == 0 and values == {"base_url": url, "model": model}, text


GOOD = f"ADL_LLM_BASE_URL={URL}\nADL_LLM_MODEL={MODEL}\n"


@pytest.mark.parametrize("marker", [
    GOOD + "ADL_LLM_API_KEY=sk-planted\n", "ADL_LLM_API_KEY=sk-planted\n", GOOD + "PATH=/tmp\n",
    GOOD + "live=true\n", GOOD + "# comment\n", GOOD + f"ADL_LLM_MODEL={MODEL}\n", f"ADL_LLM_MODEL={MODEL}\n",
    f"ADL_LLM_BASE_URL={URL}\n", f" {GOOD}", f"export {GOOD}",
])
def test_marker_with_anything_else_is_refused(tmp_path, marker):
    code, text, values = settings(tmp_path, marker, url=URL, model=MODEL)
    assert code == 1 and values == {}, text
    assert "sk-planted" not in text


@pytest.mark.parametrize("url", [
    "http://api.example.com/v1", "https://", "https://user:pw@example.com", "https://example.com@evil.test",
    "https://example.com/v1?key=1", "https://example.com/#x", "https://exa mple.com", "ftp://example.com",
    "https://example.com/$(touch pwned)", "https://example.com/`touch pwned`", "https://example.com;touch pwned",
    "",
])
def test_bad_urls(tmp_path, url):
    for given in ({"marker": f"ADL_LLM_BASE_URL={url}\nADL_LLM_MODEL={MODEL}\n"}, {"url": url, "model": MODEL}):
        code, _, values = settings(tmp_path, **given)
        assert code == 1 and values == {}
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("model", ["a b", "$(touch pwned)", "a;b", "a=b", "mod\u00e8le", "", "a\tb"])
def test_bad_models(tmp_path, model):
    code, _, values = settings(tmp_path, f"ADL_LLM_BASE_URL={URL}\nADL_LLM_MODEL={model}\n")
    assert code == 1 and values == {}
    assert not (tmp_path / "pwned").exists()


def test_a_newline_in_a_variable_cannot_add_an_output(tmp_path):
    code, _, values = settings(tmp_path, url=URL, model="m\nlive=true")
    assert code == 1 and values == {}


def test_marker_that_is_a_link_is_refused(tmp_path):
    (tmp_path / "real").write_text(GOOD)
    (tmp_path / MARKER).parent.mkdir(parents=True)
    (tmp_path / MARKER).symlink_to(tmp_path / "real")
    code, text, values = settings(tmp_path)
    assert code == 1 and values == {} and "not a regular file" in text


def test_key_is_given_only_to_the_steps_that_need_it():
    named = re.findall(r"\n      (?:# [^\n]*\n      )?- name: ([^\n]+)", WORKFLOW)
    with_key = [n for n in named if "secrets." in step(n)]
    assert with_key == ["Check for an API key", "Live run under three user ids",
                        "Prepare the output for upload (no keys, no API key)"]
    assert "${{ steps.endpoint.outputs.base_url }}" in step("Live run under three user ids")
