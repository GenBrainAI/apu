"""Tests for apu validate.

Key-shaped strings are built by concatenation at runtime, so the repository holds
no literal that looks like a credential.
"""

from __future__ import annotations

import copy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from apu.schema import secret_shape, validate

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "maintainer.yaml"

FILLER = "A1b2C3d4" * 5  # 40 non-secret characters


def fake(prefix: str) -> str:
    return prefix + FILLER


KEY_SHAPES = [
    fake("sk-" + "ant-"),
    fake("s" + "k-"),
    fake("gh" + "p_"),
    fake("github" + "_pat_"),
    fake("AI" + "za"),
    fake("xo" + "xb-"),
    fake("xo" + "xp-"),
    "-----" + "BEGIN RSA " + "PRIVATE KEY" + "-----",
    "-----" + "BEGIN " + "PRIVATE KEY" + "-----",
]


def example() -> dict:
    return yaml.safe_load(EXAMPLE.read_text())


def paths(errors) -> list[str]:
    return [e.path for e in errors]


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "apu", *args], capture_output=True, text=True, cwd=ROOT)


def write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


# --- the valid example ------------------------------------------------------

def test_example_is_valid():
    assert validate(example()) == []


def test_example_shape():
    data = example()
    assert [r["url"] for r in data["repos"]] == [
        "https://github.com/example-org/tool.git",
        "https://github.com/example-org/website.git",
    ]
    assert len(data["mcp"]) == 1
    assert len(data["context"]) == 1


# --- known-negatives --------------------------------------------------------

def test_missing_repo_url():
    data = example()
    del data["repos"][1]["url"]
    assert [str(e) for e in validate(data)] == ["repos[1].url: required"]


def test_unknown_top_level_key():
    data = example()
    data["owner"] = "someone"
    assert [str(e) for e in validate(data)] == ["owner: unknown key"]


def test_unknown_nested_key():
    data = example()
    data["mcp"][0]["token"] = "x"
    assert paths(validate(data)) == ["mcp[0].token"]


@pytest.mark.parametrize("field", ["name", "model", "repos"])
def test_required_top_level(field):
    data = example()
    del data[field]
    assert paths(validate(data)) == [field]


def test_repos_must_have_one():
    data = example()
    data["repos"] = []
    assert [str(e) for e in validate(data)] == ["repos: must have at least 1 item(s)"]


@pytest.mark.parametrize("url", ["not a url", "github.com/GenBrainAI/apu", "https://", "/tmp/repo"])
def test_repo_url_must_look_like_git(url):
    data = example()
    data["repos"][0]["url"] = url
    assert paths(validate(data)) == ["repos[0].url"]


@pytest.mark.parametrize("url", [
    "https://github.com/GenBrainAI/apu.git",
    "https://github.com/GenBrainAI/apu",
    "git@github.com:GenBrainAI/apu.git",
    "ssh://git@github.com/GenBrainAI/apu.git",
])
def test_repo_url_git_forms_accepted(url):
    data = example()
    data["repos"][0]["url"] = url
    assert validate(data) == []


def test_model_fields_required():
    data = example()
    data["model"] = {"provider": "anthropic"}
    assert [str(e) for e in validate(data)] == ["model.id: required"]


def test_mcp_needs_url_or_command():
    data = example()
    data["mcp"][0] = {"name": "x"}
    assert paths(validate(data)) == ["mcp[0].url"]
    data["mcp"][0] = {"name": "x", "command": ["npx", "server"]}
    assert validate(data) == []


def test_secret_value_under_secrets():
    data = example()
    data["secrets"][0] = {"name": "GITHUB_TOKEN", "value": "hunter2"}
    assert paths(validate(data)) == ["secrets[0].value", "secrets[0].ref"]


def test_secret_ref_must_be_reference():
    data = example()
    data["secrets"][0]["ref"] = "plain-text-password"
    errors = validate(data)
    diagnostic_ok = bool(paths(errors) == ["secrets[0].ref"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:152'
    diagnostic_ok = bool("secret://" in errors[0].message)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:153'


def test_secret_entry_as_bare_string():
    data = example()
    data["secrets"].append("plain-text-password")
    assert paths(validate(data)) == ["secrets[1]"]


@pytest.mark.parametrize("value", KEY_SHAPES, ids=[f"shape{i}" for i in range(len(KEY_SHAPES))])
def test_key_shaped_string_elsewhere(value):
    data = example()
    data["description"] = "token " + value
    errors = validate(data)
    diagnostic_ok = bool(paths(errors) == ["description"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:168'
    diagnostic_ok = bool(value not in str(errors[0]))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:168'


def test_key_shaped_string_deep():
    data = example()
    data["files"][0]["src"] = fake("gh" + "p_")
    assert paths(validate(data)) == ["files[0].src"]


def test_secret_shapes_known_negatives():
    for harmless in ["task-1234", "risk-assessment", "https://github.com/x/y.git", "skate", "AIza"]:
        assert secret_shape(harmless) is None, harmless


def test_root_must_be_mapping():
    assert paths(validate(["a"])) == ["<root>"]
    assert paths(validate(None)) == ["<root>"]


# --- the CLI ----------------------------------------------------------------

def test_cli_valid_example():
    result = run_cli("validate", str(EXAMPLE))
    diagnostic_ok = bool(result.returncode == 0)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:191'
    diagnostic_ok = bool(result.stdout == "OK maintainer\n")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:192'


def test_cli_missing_repo_url(tmp_path):
    data = example()
    del data["repos"][1]["url"]
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(result.stderr == "repos[1].url: required\n")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:200'
    diagnostic_ok = bool("OK" not in result.stdout)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:201'


def test_cli_unknown_top_level_key(tmp_path):
    data = example()
    data["owner"] = "someone"
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(result.stderr == "owner: unknown key\n")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:209'


def test_cli_secret_value_under_secrets(tmp_path):
    data = copy.deepcopy(example())
    data["secrets"][0] = {"name": "GITHUB_TOKEN", "value": "hunter2"}
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool("secrets[0].value:" in result.stderr)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:217'


def test_cli_key_shaped_string(tmp_path):
    data = example()
    value = fake("sk-" + "ant-")
    data["context"].append(value)
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(result.stderr.startswith("context[1]: looks like a secret value"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:226'
    diagnostic_ok = bool(value not in result.stderr + result.stdout)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:227'


def test_cli_multiple_errors_one_line_each(tmp_path):
    data = example()
    del data["name"]
    data["extra"] = 1
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(sorted(result.stderr.splitlines()) == ["extra: unknown key", "name: required"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:236'


def test_cli_missing_file(tmp_path):
    path = tmp_path / "nope.yaml"
    result = run_cli("validate", str(path))
    assert result.returncode == 3
    ok = bool(str(path) in result.stderr)
    assert ok, 'missing FILE diagnostic must name the path'


def test_cli_bad_yaml(tmp_path):
    path = tmp_path / "agent.yaml"
    path.write_text("name: [unclosed\n")
    result = run_cli("validate", str(path))
    assert result.returncode == 2
    diagnostic_ok = bool("invalid YAML" in result.stderr)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:249'


# --- G018: credentials in URLs, credential-named fields, secret keys, file:// ---

PLANTED = "Zq7" + "Wx9" + "Lp4" + "Mn2" + "Rt8"  # 15 characters, built at runtime


def no_substring_of(secret: str, text: str, width: int = 8) -> bool:
    return all(secret[i:i + width] not in text for i in range(len(secret) - width + 1))


def test_repo_url_with_password_refused(tmp_path):
    data = example()
    data["repos"][0]["url"] = "https://x-access-" + "token:" + PLANTED + "@github.com/o/r.git"
    errors = validate(data)
    diagnostic_ok = bool(paths(errors) == ["repos[0].url"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:277'
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(result.stderr.startswith("repos[0].url: must not carry a password"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:268'
    diagnostic_ok = bool(no_substring_of(PLANTED, result.stderr + result.stdout))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:269'


@pytest.mark.parametrize("url", ["git@github.com:o/r.git", "ssh://git@github.com/o/r.git"])
def test_repo_url_bare_user_accepted(url):
    data = example()
    data["repos"][0]["url"] = url
    assert validate(data) == []


def test_mcp_url_with_password_refused():
    data = example()
    data["mcp"][0] = {"name": "x", "url": "https://u:" + PLANTED + "@mcp.example.com/sse"}
    assert paths(validate(data)) == ["mcp[0].url"]


@pytest.mark.parametrize("param", ["api_key", "API-KEY", "apikey", "token", "Secret", "password", "passwd", "pwd", "auth", "access_key", "client_secret"])
def test_mcp_url_credential_query_refused(tmp_path, param):
    data = example()
    data["mcp"][0] = {"name": "x", "url": "https://mcp.example.com/sse?region=us&" + param + "=" + PLANTED}
    errors = validate(data)
    diagnostic_ok = bool(paths(errors) == ["mcp[0].url"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:304'
    diagnostic_ok = bool("query parameter" in errors[0].message)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:291'
    diagnostic_ok = bool(no_substring_of(PLANTED, str(errors[0])))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:292'


def test_mcp_url_query_secret_ref_and_harmless_accepted():
    data = example()
    data["mcp"][0] = {"name": "x", "url": "https://mcp.example.com/sse?api_key=secret://vault/mcp-key&author=me&page=2"}
    assert validate(data) == []


def test_secret_shaped_mapping_key_redacted(tmp_path):
    secret = fake("gh" + "p_")
    data = example()
    data["mcp"][0][secret] = "x"
    errors = validate(data)
    diagnostic_ok = bool(errors and all(e.path == "mcp[0].<redacted key>" for e in errors))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:306'
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool("mcp[0].<redacted key>" in result.stderr)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:309'
    diagnostic_ok = bool(no_substring_of(secret, result.stderr + result.stdout))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:310'


def test_bad_yaml_does_not_echo_source(tmp_path):
    path = tmp_path / "agent.yaml"
    path.write_text("name: [" + PLANTED + "\n")
    result = run_cli("validate", str(path))
    assert result.returncode == 2
    diagnostic_ok = bool(no_substring_of(PLANTED, result.stderr))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:318'


def bare_git_repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return path


def test_file_url_to_non_repo_refused():
    data = example()
    data["repos"][0]["url"] = "file:///etc/passwd"
    assert [str(e) for e in validate(data)] == ["repos[0].url: file:// must point at a git repository"]


def test_file_url_missing_or_plain_dir_refused(tmp_path):
    data = example()
    data["repos"][0]["url"] = (tmp_path / "missing.git").as_uri()
    assert [str(e) for e in validate(data)] == ["repos[0].url: file:// must point at a git repository"]
    data["repos"][0]["url"] = tmp_path.as_uri()
    assert [str(e) for e in validate(data)] == ["repos[0].url: file:// must point at a git repository"]


def test_file_url_to_git_repo_accepted(tmp_path):
    data = example()
    data["repos"][0]["url"] = bare_git_repo(tmp_path / "r.git").as_uri()
    assert validate(data) == []
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    data["repos"][0]["url"] = work.as_uri()
    assert validate(data) == []


@pytest.mark.parametrize("key", ["GITHUB_TOKEN", "apiKey", "password", "client-secret", "auth"])
def test_credential_named_field_refused(tmp_path, key):
    data = example()
    data["files"][0][key] = PLANTED
    errors = validate(data)
    diagnostic_ok = bool(paths(errors) == [f"files[0].{key}"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:375'
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(no_substring_of(PLANTED, result.stderr + result.stdout))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:358'


def test_credential_named_field_generic_scan():
    # The scan names a credential-named field even where the schema has no opinion on it.
    from apu.schema import CREDENTIAL_FIELD, _scan_secret_shapes
    errors: list = []
    _scan_secret_shapes({"x": {"db_password": PLANTED, "token": "secret://vault/t", "author": "me"}}, "", errors)
    diagnostic_ok = bool([(e.path, e.message) for e in errors] == [("x.db_password", CREDENTIAL_FIELD)])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:387'


# task-41c95d72: any userinfo in an http(s) repo URL is refused, bare token or user:password alike.
# A token without a known prefix (abc123) is not caught by SECRET_SHAPES, so only the URL rule stops it.
USERINFO_URLS = [
    "https://ghp_x@github.com/o/r",
    "https://abc123@host/r",
    "https://user@github.com/o/r.git",
    "http://abc123@host/r.git",
    # review BLOCKING-1 on cbc27004: git/curl read the RFC 3986 netloc "host\abc123@x" and send
    # abc123, though a WHATWG parser ends the authority at the backslash.
    "https://host\\abc123@x/r",
]


@pytest.mark.parametrize("url", USERINFO_URLS)
def test_repo_url_https_userinfo_refused(url):
    data = example()
    data["repos"][0]["url"] = url
    errors = validate(data)
    diagnostic_ok = bool(paths(errors) == ["repos[0].url"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:417'
    diagnostic_ok = bool("must not carry a user or token" in str(errors[0]))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:418'


@pytest.mark.parametrize("prefix", ["https://", "https://host\\"])
def test_cli_validate_https_userinfo_refused_never_echoed(tmp_path, prefix):
    data = example()
    data["repos"][0]["url"] = prefix + PLANTED + "@host/r"
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(result.stderr.startswith("repos[0].url: must not carry a user or token"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:427'
    diagnostic_ok = bool(no_substring_of(PLANTED, result.stderr + result.stdout))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:428'


# review NIT-1 on cbc27004: the WHATWG-only forms are refused in repos[].url too (GIT_URL needs
# scheme://, so the error is the git-URL one), exit 1, never echoed.
@pytest.mark.parametrize("prefix", ["https:/\\", "https:\\\\"])
def test_cli_validate_repo_whatwg_userinfo_refused_never_echoed(tmp_path, prefix):
    data = example()
    data["repos"][0]["url"] = prefix + PLANTED + "@host/r"
    assert paths(validate(data)) == ["repos[0].url"]
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(result.stderr.startswith("repos[0].url: "))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:440'
    diagnostic_ok = bool(no_substring_of(PLANTED, result.stderr + result.stdout))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:441'


@pytest.mark.parametrize("url", [
    "https://github.com/o/r",
    "https://github.com:443/o/r.git",
    "git@github.com:o/r.git",
    "ssh://git@github.com/o/r.git",
])
def test_repo_url_without_https_userinfo_still_accepted(url):
    data = example()
    data["repos"][0]["url"] = url
    assert validate(data) == []


# task-41c95d72 (review): mcp[].url and http(s) files[].src get the same userinfo refusal as repos[].url.
FIELD_USERINFO_URLS = [
    "https://abc123@mcp-host/sse",
    "https://ghp_x@host/f.md",
    "https://user@host/f.md",
    "http://abc123@host/f.md",
    # secrev B1: a WHATWG parser (Node, so Claude Code reading .mcp.json) treats \ as / and skips any
    # run of slashes, so these carry username=TOKEN there though Python's urlsplit sees no netloc.
    "https:/\\abc123@host/mcp",
    "https:\\\\abc123@host/mcp",
    "https:abc123@host/mcp",
    "HTTPS:///abc123@host/mcp",
    # review NIT-2: ws/wss too.
    "wss://abc123@host/mcp",
    "ws://abc123@host/mcp",
    # review NIT-1 / secrev NIT: an unparseable URL no longer skips the check.
    "https://abc123@[::1/x",
    # review BLOCKING-1 on cbc27004: the RFC 3986 netloc (git, curl) has userinfo here.
    "https://host\\abc123@x/r",
]


@pytest.mark.parametrize("url", FIELD_USERINFO_URLS)
def test_mcp_url_https_userinfo_refused(url):
    data = example()
    data["mcp"][0] = {"name": "x", "url": url}
    errors = validate(data)
    diagnostic_ok = bool(paths(errors) == ["mcp[0].url"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:483'
    diagnostic_ok = bool("must not carry a user or token" in str(errors[0]))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:484'


@pytest.mark.parametrize("url", FIELD_USERINFO_URLS)
def test_files_src_https_userinfo_refused(url):
    data = example()
    data["files"][0]["src"] = url
    errors = validate(data)
    diagnostic_ok = bool(paths(errors) == ["files[0].src"])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:492'
    diagnostic_ok = bool("must not carry a user or token" in str(errors[0]))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:493'


@pytest.mark.parametrize("field", ["mcp", "files"])
@pytest.mark.parametrize("prefix", ["https://", "https:/\\", "https:\\\\", "wss://", "https://host\\"])
def test_cli_validate_field_https_userinfo_refused_never_echoed(tmp_path, field, prefix):
    data = example()
    url = prefix + PLANTED + "@host/x"
    if field == "mcp":
        data["mcp"][0] = {"name": "x", "url": url}
        where = "mcp[0].url"
    else:
        data["files"][0]["src"] = url
        where = "files[0].src"
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(result.stderr.startswith(where + ": must not carry a user or token"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:509'
    diagnostic_ok = bool(no_substring_of(PLANTED, result.stderr + result.stdout))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:510'


@pytest.mark.parametrize("url", [
    "https://mcp.example.com/sse",
    "https://mcp.example.com:8443/sse",
    "http://localhost:8080/mcp",
    "wss://mcp.example.com/ws",
    "https://mcp.example.com/@scope/sse",
    "https://mcp.example.com/sse?u=a@b",
    "https://[::1]:8080/mcp",
])
def test_mcp_url_without_https_userinfo_still_accepted(url):
    data = example()
    data["mcp"][0] = {"name": "x", "url": url}
    assert validate(data) == []


@pytest.mark.parametrize("src", ["https://host/f.md", "https://host:443/dir/f.md", "files/seed-note.md"])
def test_files_src_without_https_userinfo_still_accepted(src):
    data = example()
    data["files"][0]["src"] = src
    assert validate(data) == []


# task-41c95d72: a URL that does not parse is a field error, exit 1, never a crash
# and never accepted; the value is not echoed.
@pytest.mark.parametrize("field,url", [
    ("mcp", "https://[::1/x"),
    ("files", "https://[::1/x"),
    ("files", "gs://[::1/x"),
])
def test_unparseable_url_is_field_error(tmp_path, field, url):
    data = example()
    if field == "mcp":
        data["mcp"][0] = {"name": "x", "url": url}
        where = "mcp[0].url"
    else:
        data["files"][0]["src"] = url
        where = "files[0].src"
    assert [(e.path, e.message) for e in validate(data)] == [(where, "is not a valid URL")]
    result = run_cli("validate", str(write(tmp_path, data)))
    assert result.returncode == 1
    diagnostic_ok = bool(result.stderr.startswith(where + ": is not a valid URL"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:553'
    diagnostic_ok = bool("[::1/x" not in result.stderr + result.stdout)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_validate.py:554'
