"""Validation of an APU agent.yaml.

``validate(data)`` returns a list of ``ValidationError``; an empty list means valid.
Every error names the dotted field path, e.g. ``repos[1].url: required``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, unquote, urlsplit


@dataclass(frozen=True)
class ValidationError:
    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


# --- secret value detection -------------------------------------------------
# Shapes of common credentials. A match anywhere in the document is refused; the
# matched text is never echoed back.
SECRET_SHAPES: list[tuple[str, re.Pattern[str]]] = [
    ("Anthropic API key", re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_\-]{16,}")),
    ("API key (sk-)", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{20,}")),
    ("GitHub fine-grained token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}")),
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_\-]{30,}")),
    ("Slack token", re.compile(r"xox[bpas]-[A-Za-z0-9\-]{10,}")),
    ("private key", re.compile(r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY-----")),
]

SECRET_REF = re.compile(r"^secret://[A-Za-z0-9._\-]+/[A-Za-z0-9._/\-]+$")

GIT_URL = re.compile(
    r"^(?:"
    r"(?:https?|ssh|git)://(?:[^@/\s]+@)?[A-Za-z0-9.\-]+(?::\d+)?/[^\s]+"  # scheme://host/path
    r"|[A-Za-z0-9_.\-]+@[A-Za-z0-9.\-]+:[^\s]+"  # git@host:org/repo.git
    r"|file://[^\s]+"
    r")$"
)


def secret_shape(value: str) -> str | None:
    for label, pattern in SECRET_SHAPES:
        if pattern.search(value):
            return label
    return None


# A field or query-parameter NAME that says it holds a credential. Matched as a whole
# word of the name (split on non-alphanumerics and camelCase), case-insensitive, so
# GITHUB_TOKEN, apiKey and client-secret match while author and tokenizer do not.
CREDENTIAL_NAME = re.compile(
    r"(?:^|_)(?:api_?key|token|secret|password|passwd|pwd|auth|access_?key|client_?secret)(?:_|$)"
)


def credential_name(name: str) -> bool:
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    words = re.sub(r"[^A-Za-z0-9]+", "_", words).lower()
    return bool(CREDENTIAL_NAME.search(words))


def _url_credential(value: str) -> str | None:
    """Why a URL carries a credential, or None. Never includes the credential."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if "@" in parts.netloc and ":" in parts.netloc.rsplit("@", 1)[0]:
        return "must not carry a password in the URL; use a secrets entry with ref: secret://<store>/<key>"
    for name, val in parse_qsl(parts.query, keep_blank_values=True):
        if credential_name(name) and not SECRET_REF.match(val):
            return "query parameter looks like a credential; use a secrets entry with ref: secret://<store>/<key>"
    return None


def _is_git_repo(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    if os.path.exists(os.path.join(path, ".git")):
        return True
    # bare repository
    return (
        os.path.isfile(os.path.join(path, "HEAD"))
        and os.path.isdir(os.path.join(path, "objects"))
        and os.path.isdir(os.path.join(path, "refs"))
    )


# --- schema -----------------------------------------------------------------
# A field spec is (required, checker). A checker gets (value, path, errors).
Checker = Callable[[Any, str, list[ValidationError]], None]


REDACTED_KEY = "<redacted key>"


def _join(path: str, key: str) -> str:
    # A key shaped like a credential is never printed, not even as a path.
    if secret_shape(key):
        key = REDACTED_KEY
    return f"{path}.{key}" if path else key


def _string(nonempty: bool = True) -> Checker:
    def check(value: Any, path: str, errors: list[ValidationError]) -> None:
        if not isinstance(value, str):
            errors.append(ValidationError(path, f"must be a string, got {_type(value)}"))
        elif nonempty and not value.strip():
            errors.append(ValidationError(path, "must not be empty"))

    return check


def _agent_name(value: Any, path: str, errors: list[ValidationError]) -> None:
    """``name`` names the temp work dir and the cache directory, so it must be one directory name."""
    before = len(errors)
    _string()(value, path, errors)
    if len(errors) != before:
        return
    if "/" in value or "\\" in value or value.startswith(".") or any(ord(c) < 32 or ord(c) == 127 for c in value):
        errors.append(ValidationError(path, f"must be one directory name (no / or \\, no leading dot, "
                                            f"no control characters), got {value!r}"))


def relative_path_problem(value: str) -> str | None:
    """Why ``value`` can never be a directory inside another one, or None. Decided from the text alone:
    empty, absolute, a ``..`` component, or the directory itself (``.``). `apu validate`, `apu fetch` and
    `apu run` all refuse through this one function; what needs the real directory (a symlink pointing
    out, a name reserved in the work dir) is checked where that directory exists."""
    rel = Path(value)
    if not value:
        return "is empty"
    if rel.is_absolute():
        return "is absolute"
    if ".." in rel.parts:
        return "has a .. component"
    if not rel.parts:
        return "is the directory itself"
    return None


def _repo_path(value: Any, path: str, errors: list[ValidationError]) -> None:
    """``repos[i].path`` is the repo's directory in the work dir (and in the cache's checkout)."""
    before = len(errors)
    _string()(value, path, errors)
    if len(errors) != before:
        return
    problem = relative_path_problem(value)
    if problem:
        errors.append(ValidationError(path, f"must be a relative path inside the work dir ({problem}), got {value!r}"))


HTTP_USERINFO = ("must not carry a user or token before @ in an http(s) URL; "
                 "use https://host/org/repo with git's credential helper, or an ssh URL")
HTTP_USERINFO_MCP = ("must not carry a user or token before @ in an http(s) or ws(s) URL; "
                     "put credentials in the MCP server's own config or an env var, not in the url")
HTTP_USERINFO_SRC = ("must not carry a user or token before @ in an http(s) URL; "
                     "use a URL that needs no credential, or a gs:// src with the ambient identity")
INVALID_URL = "is not a valid URL"

# Schemes a WHATWG URL parser (Node, browsers: what Claude Code and other MCP clients use) treats as
# "special": a backslash counts as a slash and any run of slashes after the scheme is skipped.
_WEB_SCHEMES = ("http", "https", "ws", "wss")
_AUTHORITY_END = re.compile(r"[/\\?#]")
# WHATWG trims only C0 controls and space from both ends (and removes every tab, CR and LF); str.strip()
# with no argument would also trim other Unicode whitespace, which a WHATWG parser keeps.
_C0_AND_SPACE = "".join(map(chr, range(0x21)))


def _http_userinfo(value: str) -> str | None:
    """"userinfo" when an http(s)/ws(s) URL has any userinfo (a bare user or token, or user:password),
    "invalid" when such a URL does not parse, else None. Refused when EITHER reading finds userinfo:
    the WHATWG authority (Node, browsers: so https:/\\TOKEN@host, https:\\\\TOKEN@host and https:TOKEN@host,
    where urlsplit sees no netloc) or the RFC 3986 netloc (git, curl: so https://host\\TOKEN@x, where a
    WHATWG parser ends the authority at the backslash). ssh's git@ stays allowed. Never returns the value."""
    text = re.sub(r"[\t\n\r]", "", value).strip(_C0_AND_SPACE)
    scheme, sep, rest = text.partition(":")
    if not sep or scheme.lower() not in _WEB_SCHEMES:
        return None
    authority = _AUTHORITY_END.split(rest.lstrip("/\\"), 1)[0]
    if "@" in authority:
        return "userinfo"
    try:
        netloc = urlsplit(text).netloc
        urlsplit(text.replace("\\", "/"))
    except ValueError:
        return "invalid"
    if "@" in netloc:
        return "userinfo"
    return None


def _git_url(value: Any, path: str, errors: list[ValidationError]) -> None:
    if not isinstance(value, str):
        errors.append(ValidationError(path, f"must be a string, got {_type(value)}"))
    elif not GIT_URL.match(value):
        errors.append(ValidationError(path, "must be a git URL (https://host/org/repo.git, ssh://..., git@host:org/repo.git, or file:///path/repo.git)"))
    elif _url_credential(value):
        errors.append(ValidationError(path, _url_credential(value)))
    elif web := _http_userinfo(value):
        errors.append(ValidationError(path, HTTP_USERINFO if web == "userinfo" else INVALID_URL))
    elif value.startswith("file://"):
        parts = urlsplit(value)
        local = os.path.realpath(unquote(parts.path)) if parts.netloc in ("", "localhost") else ""
        if not local or not _is_git_repo(local):
            errors.append(ValidationError(path, "file:// must point at a git repository"))


# GCS bucket names: 3-63 characters of a-z 0-9 - _ . (up to 222 with dots, each dotted
# part at most 63), starting and ending with a letter or digit, not an IP address, and
# not starting with "goog".
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9_.\-]*[a-z0-9]$")
_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def bucket_name_problem(name: str) -> str | None:
    if not name:
        return "needs a bucket: gs://<bucket>/<object>"
    limit = 222 if "." in name else 63
    if len(name) < 3 or len(name) > limit or any(len(part) > 63 for part in name.split(".")):
        return f"bucket name {name!r} is invalid: 3-63 characters (up to 222 with dots, each part at most 63)"
    if not _BUCKET.match(name):
        return f"bucket name {name!r} is invalid: use a-z, 0-9, -, _ and ., starting and ending with a letter or digit"
    if _IPV4.match(name) or name.startswith("goog") or ".." in name:
        return f"bucket name {name!r} is invalid: not an IP address, no \"goog\" prefix, no \"..\""
    return None


def _file_src(value: Any, path: str, errors: list[ValidationError]) -> None:
    _string()(value, path, errors)
    if not isinstance(value, str):
        return
    problem = _url_credential(value) if "://" in value else None
    if problem:
        errors.append(ValidationError(path, problem))
        return
    web = _http_userinfo(value)
    if web:
        errors.append(ValidationError(path, HTTP_USERINFO_SRC if web == "userinfo" else INVALID_URL))
        return
    if "://" not in value:
        return
    try:
        parts = urlsplit(value)
    except ValueError:
        errors.append(ValidationError(path, INVALID_URL))
        return
    if parts.scheme.lower() != "gs":
        return
    if parts.query or parts.fragment or "?" in value:
        errors.append(ValidationError(path, "gs:// takes no query string; credentials come from the ambient identity, never agent.yaml"))
        return
    if "@" in parts.netloc:
        errors.append(ValidationError(path, "gs:// takes no user in the URL; credentials come from the ambient identity, never agent.yaml"))
        return
    problem = bucket_name_problem(parts.netloc)
    if problem:
        errors.append(ValidationError(path, problem))


def _mcp_url(value: Any, path: str, errors: list[ValidationError]) -> None:
    if not isinstance(value, str):
        errors.append(ValidationError(path, f"must be a string, got {_type(value)}"))
    elif not value.strip():
        errors.append(ValidationError(path, "must not be empty"))
    elif _url_credential(value):
        errors.append(ValidationError(path, _url_credential(value)))
    elif web := _http_userinfo(value):
        errors.append(ValidationError(path, HTTP_USERINFO_MCP if web == "userinfo" else INVALID_URL))


def _secret_ref(value: Any, path: str, errors: list[ValidationError]) -> None:
    if not isinstance(value, str) or not SECRET_REF.match(value):
        errors.append(ValidationError(path, "must be a reference secret://<store>/<key>; secret values are not allowed"))


def _command(value: Any, path: str, errors: list[ValidationError]) -> None:
    if isinstance(value, str):
        if not value.strip():
            errors.append(ValidationError(path, "must not be empty"))
    elif isinstance(value, list):
        if not value:
            errors.append(ValidationError(path, "must not be empty"))
        for i, part in enumerate(value):
            if not isinstance(part, str):
                errors.append(ValidationError(f"{path}[{i}]", f"must be a string, got {_type(part)}"))
    else:
        errors.append(ValidationError(path, f"must be a string or a list of strings, got {_type(value)}"))


def _mapping(fields: dict[str, tuple[bool, Checker]], extra: Callable[[dict, str, list[ValidationError]], None] | None = None) -> Checker:
    def check(value: Any, path: str, errors: list[ValidationError]) -> None:
        if not isinstance(value, dict):
            errors.append(ValidationError(path or "<root>", f"must be a mapping, got {_type(value)}"))
            return
        for key in value:
            if key not in fields:
                errors.append(ValidationError(_join(path, str(key)), "unknown key"))
        for key, (required, checker) in fields.items():
            if key not in value or value[key] is None:
                if required:
                    errors.append(ValidationError(_join(path, key), "required"))
                continue
            checker(value[key], _join(path, key), errors)
        if extra:
            extra(value, path, errors)

    return check


def _list(item: Checker, min_items: int = 0) -> Checker:
    def check(value: Any, path: str, errors: list[ValidationError]) -> None:
        if not isinstance(value, list):
            errors.append(ValidationError(path, f"must be a list, got {_type(value)}"))
            return
        if len(value) < min_items:
            errors.append(ValidationError(path, f"must have at least {min_items} item(s)"))
        for i, entry in enumerate(value):
            item(entry, f"{path}[{i}]", errors)

    return check


def _mcp_transport(value: dict, path: str, errors: list[ValidationError]) -> None:
    has_url, has_cmd = value.get("url") is not None, value.get("command") is not None
    if has_url == has_cmd:
        errors.append(ValidationError(_join(path, "url"), "exactly one of url or command is required"))


RITMA_TARGETS = ("claude-code", "codex", "cursor")  # Ritma build targets APU can run (codex/cursor provisional)

# The harnesses `apu run` supports, sorted. A test asserts this equals apu.harness.HARNESSES once the plugin
# harnesses are loaded; the schema cannot import harness.py (that would import every adapter to validate).
HARNESS_NAMES = ("claude-code", "codex", "cursor", "echo", "ritma")


def unsupported_harness(name: str) -> str:
    """The one refusal text for a harness name `apu run` does not support (validate and run print it)."""
    return f"harness {name}: not supported in v1 (supported: {', '.join(HARNESS_NAMES)}; choose one with --harness)"


def _ritma_manifest(value: dict, path: str, errors: list[ValidationError]) -> None:
    """A Ritma harness is a manifest file; only `ritma build` reads it (at `apu run`)."""
    name = value.get("name")
    if isinstance(name, str) and name not in HARNESS_NAMES:
        errors.append(ValidationError(_join(path, "name"), unsupported_harness(name)))
    if name == "ritma" and "manifest" not in value:
        errors.append(ValidationError(_join(path, "manifest"), "required when name is ritma (a Ritma manifest path, relative to this file)"))
    if "manifest" in value and isinstance(name, str) and name in HARNESS_NAMES and name != "ritma":
        errors.append(ValidationError(_join(path, "manifest"), "only for name ritma (a Ritma manifest path); "
                                                                "remove it or set harness.name: ritma"))
    if "target" in value:
        if value.get("name") != "ritma":
            errors.append(ValidationError(_join(path, "target"), "only for name ritma (the Ritma build target)"))
        elif value["target"] not in RITMA_TARGETS:
            errors.append(ValidationError(_join(path, "target"), f"must be one of {', '.join(RITMA_TARGETS)}"))


def _secret_entry(value: Any, path: str, errors: list[ValidationError]) -> None:
    if not isinstance(value, dict):
        errors.append(ValidationError(path, "must be a mapping {name, ref: secret://<store>/<key>}; secret values are not allowed"))
        return
    for key in value:
        if key not in ("name", "ref"):
            errors.append(ValidationError(_join(path, str(key)), "not allowed under secrets; only name and ref: secret://<store>/<key>"))
    if value.get("name") is None:
        errors.append(ValidationError(_join(path, "name"), "required"))
    else:
        _string()(value["name"], _join(path, "name"), errors)
    if value.get("ref") is None:
        errors.append(ValidationError(_join(path, "ref"), "required"))
    else:
        _secret_ref(value["ref"], _join(path, "ref"), errors)


AGENT_SCHEMA: Checker = _mapping(
    {
        "name": (True, _agent_name),
        "description": (False, _string(nonempty=False)),
        "model": (True, _mapping({"provider": (True, _string()), "id": (True, _string())})),
        "harness": (False, _mapping({"name": (True, _string()), "ref": (False, _string()), "manifest": (False, _string()),
                                     "target": (False, _string())}, extra=_ritma_manifest)),
        "repos": (True, _list(_mapping({"url": (True, _git_url), "ref": (False, _string()), "path": (False, _repo_path)}), min_items=1)),
        "mcp": (False, _list(_mapping({"name": (True, _string()), "url": (False, _mcp_url), "command": (False, _command)}, extra=_mcp_transport))),
        "context": (False, _list(_string())),
        "files": (False, _list(_mapping({"src": (True, _file_src), "dest": (True, _string())}))),
        "secrets": (False, _list(_secret_entry)),
    }
)


CREDENTIAL_FIELD = "field name says it holds a credential; use a secrets entry with ref: secret://<store>/<key>"


def _scan_secret_shapes(value: Any, path: str, errors: list[ValidationError]) -> None:
    if isinstance(value, str):
        label = secret_shape(value)
        if label:
            errors.append(ValidationError(path or "<root>", f"looks like a secret value ({label}); use a secrets entry with ref: secret://<store>/<key>"))
    elif isinstance(value, dict):
        for key, child in value.items():
            child_path = _join(path, str(key))
            if isinstance(key, str) and secret_shape(key):
                errors.append(ValidationError(child_path, "key looks like a secret value"))
            elif isinstance(key, str) and credential_name(key) and isinstance(child, str) and not SECRET_REF.match(child):
                errors.append(ValidationError(child_path, CREDENTIAL_FIELD))
            _scan_secret_shapes(child, child_path, errors)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            _scan_secret_shapes(child, f"{path}[{i}]", errors)


def _type(value: Any) -> str:
    return {dict: "mapping", list: "list", str: "string", type(None): "null", bool: "boolean"}.get(type(value), type(value).__name__)


def validate(data: Any) -> list[ValidationError]:
    """Validate a parsed agent.yaml document. Returns all errors found."""
    errors: list[ValidationError] = []
    AGENT_SCHEMA(data, "", errors)
    schema_count = len(errors)
    _scan_secret_shapes(data, "", errors)
    # One line per field: a secret-shape hit may repeat a path already refused. A
    # credential-named field the schema already refused needs no second line.
    schema_paths = {e.path for e in errors[:schema_count]}
    seen: set[tuple[str, str]] = set()
    unique = []
    for err in errors:
        if err.message == CREDENTIAL_FIELD and err.path in schema_paths:
            continue
        if (err.path, err.message) not in seen:
            seen.add((err.path, err.message))
            unique.append(err)
    return unique
