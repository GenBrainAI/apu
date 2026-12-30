"""`apu run`: validate, check repos, prepare a work dir (repos, files at their dest), answer the first prompt."""

from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

from apu import cache as cache_mod
from apu import harness as harness_mod
from apu.cache import Cache, FetchError, cache_files, cache_root, place_bundle, place_files
from apu.harness import Harness, HarnessError, get_harness


class RunError(Exception):
    """A refusal before or during the run; the message names the field."""

    def __init__(self, message, *, reason='harness_error'):
        super().__init__(message)
        self.reason = reason


@dataclass
class RunResult:
    answer: str
    first_token: float  # seconds from start to the harness's first output byte
    seconds: float  # seconds from start to the full answer
    cache_lines: list[str] = field(default_factory=list)  # "CACHE HIT|MISS <url>", one per repo


def repo_dir(repo: dict[str, Any]) -> str:
    if repo.get("path"):
        return repo["path"]
    name = repo["url"].rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return name[:-4] if name.endswith(".git") else name


def check_repos(spec: dict[str, Any], timeout: int = 60, cache: Cache | None = None) -> None:
    """Every repo URL not already in the cache must answer `git ls-remote`, before any model call.

    A cached mirror needs no network check: the run starts from it (``--refresh`` fetches it,
    and a failed fetch is refused in ``prepare_mirrors``)."""
    for i, repo in enumerate(spec["repos"]):
        if "\0" in repo["url"]:
            raise RunError(f"repos[{i}].url: NUL bytes are not allowed")
        if cache is not None and cache.mirror_path(repo["url"]).is_dir():
            continue
        try:
            ok = cache_mod._git(["ls-remote", repo["url"]], timeout=timeout).returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
        if not ok:
            raise RunError(f"repos[{i}].url: not reachable")


def prepare_mirrors(spec: dict[str, Any], cache: Cache, refresh: bool = False) -> list[tuple[Path, str, str]]:
    """Put every repo's mirror in the cache and resolve its ref, before the work dir exists.

    Returns (mirror, commit sha, "CACHE HIT|MISS <url>") per repo. A miss clones the mirror;
    a hit makes no network call unless ``refresh``, which fetches it."""
    out = []
    for i, repo in enumerate(spec["repos"]):
        url = repo["url"]
        try:
            mirror, hit = cache.ensure_mirror(url, f"repos[{i}].url", refresh)
        except FetchError as exc:
            raise RunError(str(exc))
        spec_ref = repo.get("ref") or "HEAD"
        proc = cache_mod._git(["rev-parse", "--verify", "--quiet", f"{spec_ref}^{{commit}}"], cwd=mirror)
        if proc.returncode != 0:
            raise RunError(f"repos[{i}].ref: unknown ref {spec_ref!r} in the repo")
        out.append((mirror, proc.stdout.strip(), f"CACHE {'HIT' if hit else 'MISS'} {url}"))
    return out


def _repo_dest(repo: dict[str, Any], workdir: Path, i: int) -> Path:
    """Where ``repos[i]`` is checked out. Refused (RunError naming the field) when the directory is absolute,
    has a ``..``, resolves outside the work dir (a symlink in it that points out), passes through a symlink loop,
    or is a place reserved for a harness's own config or context: a repo checked out as `.claude/` would become the project settings."""
    field_path = f"repos[{i}].path" if repo.get("path") else f"repos[{i}].url"
    rel = repo_dir(repo)
    try:
        cache_mod._safe_relative(rel, field_path)
        root = os.path.realpath(workdir)
        whole = os.path.realpath(os.path.join(root, rel))
    except FetchError:
        raise RunError(f"{field_path}: the repo directory must be a relative path inside the work dir, got {rel!r}")
    except ValueError:  # a NUL byte
        raise RunError(f"{field_path}: {rel!r} cannot be used as a directory name")
    try:  # realpath leaves a looping link unresolved instead of failing; the stat names the loop
        os.stat(whole)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RunError(f"{field_path}: the repo directory passes through a symlink loop; refused")
    if not cache_mod._inside(whole, root):
        raise RunError(f"{field_path}: {rel!r} resolves outside the work dir; refused")
    if cache_mod._reserved(whole, root):
        raise RunError(f"{field_path}: {rel!r} is reserved for the harness's own config or context "
                       f"(.cursor/, .codex/, .claude/, AGENTS.md, CLAUDE.md, .mcp.json); refused")
    return workdir / rel


def materialize_repos(spec: dict[str, Any], workdir: Path, mirrors: list[tuple[Path, str, str]]) -> list[Path]:
    """Put every repo into workdir as a detached `git worktree` of its cached mirror: no clone,
    no network, no object copy."""
    # git runs with the mirror as its cwd: a relative work dir would be created inside the mirror.
    workdir = Path(os.path.abspath(workdir))
    dests = [_repo_dest(repo, workdir, i) for i, repo in enumerate(spec["repos"])]  # all checked before any checkout
    out = []
    for i, (dest, (mirror, sha, _)) in enumerate(zip(dests, mirrors)):
        cache_mod._git(["worktree", "prune"], cwd=mirror)  # forget work dirs deleted since
        proc = cache_mod._git(["worktree", "add", "--quiet", "--detach", str(dest), sha], cwd=mirror)
        if proc.returncode != 0:
            raise RunError(f"repos[{i}]: cannot check out into {dest}: {cache_mod._git_error(proc)}")
        out.append(dest)
    return out


def write_context(spec: dict[str, Any], workdir: Path) -> Path | None:
    """CLAUDE.md at the work dir root importing each `context` entry (URLs listed as text)."""
    entries = spec.get("context") or []
    if not entries:
        return None
    lines = [f"# {spec['name']}", ""]
    if spec.get("description"):
        lines += [spec["description"], ""]
    for i, entry in enumerate(entries):
        if "://" in entry:
            lines.append(f"- context: {entry}")
        else:
            if not (workdir / entry).exists():
                print(f"context[{i}]: {entry} not found in the work dir", file=sys.stderr)
            lines.append(f"@{entry}")
    path = workdir / "CLAUDE.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def mcp_config(spec: dict[str, Any]) -> dict[str, Any]:
    """Claude Code `.mcp.json` from the yaml `mcp` entries."""
    servers: dict[str, Any] = {}
    for entry in spec.get("mcp") or []:
        if entry.get("url"):
            servers[entry["name"]] = {"type": "http", "url": entry["url"]}
        else:
            cmd = entry["command"]
            argv = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
            servers[entry["name"]] = {"type": "stdio", "command": argv[0], "args": argv[1:]}
    return {"mcpServers": servers}


def write_mcp_config(spec: dict[str, Any], workdir: Path, extra: dict[str, Any] | None = None) -> Path:
    """`.mcp.json` from the yaml `mcp` entries, plus ``extra`` servers the yaml does not name."""
    cfg = mcp_config(spec)
    cfg["mcpServers"] = {**(extra or {}), **cfg["mcpServers"]}
    path = workdir / ".mcp.json"
    path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return path


def choose_harness(spec: dict[str, Any], override: str | None) -> Harness:
    name = override or (spec.get("harness") or {}).get("name") or "claude-code"
    try:
        return get_harness(name)
    except HarnessError as exc:
        field = "--harness" if override else "harness.name"
        raise RunError(f"{field}: {exc}")


def materialize_files(spec: dict[str, Any], workdir: Path, base: Path, root: Path | None = None) -> list[str]:
    """Put every ``files[i]`` at its dest in workdir, copied from the cache's blobs.

    Every dest is checked before the first write; returns the stderr notes."""
    entries = spec.get("files") or []
    if not entries:
        return []
    cache = Cache(cache_root() if root is None else root)
    try:
        return place_files(cache, cache_files(spec, cache, base), workdir)
    except FetchError as exc:
        raise RunError(str(exc))


def _remove_workdir(workdir: Path) -> None:
    """Remove apu's own temp work dir; a removal that fails is said on stderr, never silent."""
    failed: list[BaseException] = []

    def note(_function, _path, error) -> None:
        failed.append(error[1] if isinstance(error, tuple) else error)

    if sys.version_info >= (3, 12):
        shutil.rmtree(workdir, onexc=note)
    else:
        shutil.rmtree(workdir, onerror=note)
    if failed:
        print(f"workdir {workdir} not removed: {failed[0]}", file=sys.stderr)


def build_workspace(spec, workdir, mirrors, *, base, cache_root, mcp_servers, files_bundle=None):
    """Populate an existing ``workdir`` from the spec: repo worktrees, files at their dest, CLAUDE.md and
    .mcp.json. This is the one build `apu run` and a cloud Place both use (G016), so a seat produces the
    identical workspace. The caller owns ``workdir`` creation/removal and the ``mirrors``; ``base`` is the
    yaml's directory (for relative file srcs), ``cache_root`` the repo cache root, ``mcp_servers`` the
    harness's injected MCP servers.

    ``files_bundle`` ({dest: bytes}) is the seat path: a cloud Place that received an uploaded `files` bundle
    passes it, and the files are written at their dest from those bytes (apu.cache.place_bundle) rather than
    read from the sender's disk — the seat has no sender filesystem. Local `apu run` passes None and reads the
    `files` srcs through the cache as before. Returns the written .mcp.json path."""
    materialize_repos(spec, workdir, mirrors)
    if files_bundle is not None:
        # Seat path: the local sources are in the bundle. A remote source (gs://, bucket://) is NOT resolved at
        # the seat in v1 — refuse it by name rather than drop it silently.
        for i, entry in enumerate(spec.get("files") or []):
            src = entry["src"]
            scheme = src.split("://", 1)[0].lower() if "://" in src else ""
            if scheme in ("gs", "bucket"):
                raise RunError(f"files[{i}].src: {src} is a remote source not resolved at the seat in v1 "
                               f"(resolved in a later unit)")
        try:  # a crafted dest fails as a NAMED refusal, not a raw traceback
            for note in place_bundle(files_bundle, workdir):
                print(note, file=sys.stderr)
        except FetchError as exc:
            raise RunError(str(exc))
    else:
        for note in materialize_files(spec, workdir, base, root=cache_root):
            print(note, file=sys.stderr)
    write_context(spec, workdir)
    return write_mcp_config(spec, workdir, mcp_servers)


def run(
    spec: dict[str, Any],
    prompt: str,
    harness_name: str | None = None,
    workdir: Path | None = None,
    start: float | None = None,
    refresh: bool = False,
    cache_dir: Path | None = None,
    base: Path | None = None,
    files_bundle: dict[str, bytes] | None = None,
) -> RunResult:
    """Answer `prompt` with a validated spec, starting from the repo cache.

    ``base`` is the yaml's directory: relative ``files[i].src`` and ``harness.manifest`` paths
    resolve against it (default: the cwd)."""
    start = time.monotonic() if start is None else start
    harness = choose_harness(spec, harness_name)
    if harness.posix_only and not harness_mod.posix():
        # Refused by name before any repo, work dir or child, as `apu work` refuses (work.py).
        raise RunError(f"harness {harness.name}: its process supervision currently requires POSIX (macOS or Linux); "
                       f"on this platform only the echo harness runs")
    needed = harness.secrets_needed(spec)
    if needed:
        i, name = needed[0]
        raise RunError(f"secrets[{i}] ({name}): harness {harness.name} needs it, and secret references are not resolved in v1")
    try:  # e.g. ritma: build the manifest; an invalid one stops here, before repos or a model call
        harness.prepare(spec, base or Path.cwd())
    except (HarnessError, TimeoutError) as exc:
        from apu.failure import reason_of
        raise RunError(str(exc), reason=reason_of(exc)) from exc
    cache = Cache(cache_dir or cache_root())
    check_repos(spec, cache=cache)
    mirrors = prepare_mirrors(spec, cache, refresh)
    own = workdir is None
    if own:
        # the name is only a label here: anything that is not a plain file-name character becomes `_`
        workdir = Path(tempfile.mkdtemp(prefix=f"apu-{re.sub(r'[^A-Za-z0-9._ -]', '_', spec['name'])}-"))
    else:
        workdir = Path(os.path.abspath(workdir))  # a relative --workdir is the caller's cwd, wherever git runs
        workdir.mkdir(parents=True, exist_ok=True)
    try:
        print(f"workdir {workdir}", file=sys.stderr)
        cfg = build_workspace(spec, workdir, mirrors, base=Path.cwd() if base is None else base,
                              cache_root=cache.root, mcp_servers=harness.mcp_servers(), files_bundle=files_bundle)
        first: list[float] = []

        def on_first_output() -> None:
            if not first:
                first.append(time.monotonic() - start)

        try:
            answer = harness.run(prompt, workdir, spec, cfg, on_first_output=on_first_output)
        except (HarnessError, TimeoutError) as exc:
            from apu.failure import reason_of
            raise RunError(str(exc), reason=reason_of(exc)) from exc
    finally:
        if own:
            # apu's own temp work dir goes on success, error and Ctrl-C; a --workdir is the user's and stays.
            # Its repos are worktrees of the cached mirrors: materialize_repos prunes them before the next add.
            _remove_workdir(workdir)
    seconds = time.monotonic() - start
    return RunResult(answer, first[0] if first else seconds, seconds, [m[2] for m in mirrors])
