"""The local cache behind ``apu fetch``.

Layout under the cache root (env ``APU_CACHE``, else ``~/.cache/apu``)::

    repos/<sha256(normalized url)[:16]>.git   one bare mirror per repo (git clone --mirror)
    work/<name>/<path or repo-name>           one checkout per (repo, ref), cloned from the mirror
    work/<name>/.apu-files.json               manifest: files[i] -> dest + content hashes
    work/<name>/<dest>                        each files[i], copied from its blob
    blobs/<sha256>                            file contents, stored once per content
    keys/<sha256(key)>                        a remote item's key -> its blob, e.g.
                                              ["gs://bucket/object", "<generation>"]

Every entry is written atomically: it is built in a temporary directory beside its
final place and renamed in. A failure removes the temporary directory, so no partial
entry is ever left behind. A second fetch with nothing new makes no git call at all.
"""

from __future__ import annotations

from apu.harness import ChildEnv, ChildStart, foreign_cli_env

from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import unquote, urlsplit

from apu.schema import relative_path_problem
from apu.sources import BucketSource, GcsSource, Item, LocalSource, Source, SourceError  # noqa: F401
from apu.sources import open_source as _open_source


class FetchError(Exception):
    """A fetch failure that names the agent.yaml field it came from."""

    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path
        self.message = message


# Metadata has small fixed byte budgets; content comparison streams at most the
# opened file's initial size plus one byte (growth makes it a cache miss).
KEY_MAX_BYTES = 64 * 1024
MANIFEST_MAX_BYTES = 4 * 1024 * 1024


_WINDOWS = os.name == 'nt'


def _same_file(before, info) -> bool:
    """Whether the lstat before the open and the fstat after it describe one file.

    A filesystem that reports no file index gives st_ino 0 on both stats; the
    identity is then unknown, so device, size and mtime must all match as well."""
    if before.st_ino == 0 and info.st_ino == 0:
        return ((before.st_dev, before.st_size, before.st_mtime_ns)
                == (info.st_dev, info.st_size, info.st_mtime_ns))
    return (before.st_dev, before.st_ino) == (info.st_dev, info.st_ino)


@contextmanager
def _regular_reader(path: Path):
    """Read a checked regular descriptor within the caller's trusted parents.

    Use no-follow/nonblocking opens. Only on Windows, which has neither flag,
    reject links and reparse points before opening and require the same file
    identity afterward; Windows filesystems cannot contain POSIX FIFOs. A POSIX
    system without both flags is refused: a FIFO swapped in between the lstat and
    the open could hang the read there.
    """
    before = None
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOINHERIT', 0)
    if hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_NONBLOCK'):
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK
    elif not _WINDOWS:
        raise OSError('safe cache reads unavailable on this platform')
    else:
        before = os.lstat(path)
        if (not stat.S_ISREG(before.st_mode)
                or getattr(before, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError('cache reader requires a regular non-reparse file')
        flags |= getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError('cache reader requires a regular file')
        if before is not None and not _same_file(before, info):
            raise OSError('cache file changed while opening')
        # Keep fd ownership here even if fdopen or the caller raises.
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            yield stream, info.st_size
    finally:
        os.close(fd)


def _read_record(path: Path, limit: int) -> str:
    with _regular_reader(path) as (stream, size):
        if size > limit:
            raise OSError('cache record exceeds size limit')
        body = stream.read(limit + 1)
        if len(body) > limit:
            raise OSError('cache record exceeds size limit')
    return body.decode('utf-8')


# --- cache root and keys -------------------------------------------------------

def cache_root(env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    value = env.get("APU_CACHE")
    return Path(value).expanduser() if value else Path.home() / ".cache" / "apu"


_SCP = re.compile(r"^(?P<user>[A-Za-z0-9_.\-]+)@(?P<host>[A-Za-z0-9.\-]+):(?P<path>.+)$")


def normalize_url(url: str) -> str:
    """One spelling per repo: scp-style becomes ssh://, host is lower-cased, and for
    network URLs a trailing ``/`` or ``.git`` is dropped. file:// paths keep their
    exact spelling (two directories may differ only by ``.git``)."""
    url = url.strip()
    m = _SCP.match(url)
    if m and "://" not in url:
        url = f"ssh://{m['user']}@{m['host']}/{m['path'].lstrip('/')}"
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme == "file":
        return "file://" + parts.path.rstrip("/")
    netloc = parts.netloc
    if "@" in netloc:
        user, host = netloc.rsplit("@", 1)
        netloc = f"{user}@{host.lower()}"
    else:
        netloc = netloc.lower()
    path = parts.path.rstrip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    return f"{scheme}://{netloc}{path}"


def repo_key(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()[:16]


def repo_name(url: str) -> str:
    tail = normalize_url(url).rstrip("/").rsplit("/", 1)[-1]
    return tail[: -len(".git")] if tail.endswith(".git") else tail


def _safe_relative(value: str, field_path: str) -> str:
    if relative_path_problem(value):  # the same function `apu validate` refuses with
        raise FetchError(field_path, f"must be a relative path inside the cache, got {value!r}")
    return value


# --- git ------------------------------------------------------------------------

def _git(args: list[str], cwd: Path | None = None, **kw: Any) -> subprocess.CompletedProcess:
    """Run one git command. Every git call in apu.cache and apu.run goes through here."""
    env = ChildEnv(foreign_cli_env(), GIT_TERMINAL_PROMPT="0")
    with ChildStart(["git", *args], env):
        return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, **kw)  # launch: git; callers in apu.cache and apu.run pass only cwd and timeout


def _git_error(proc: subprocess.CompletedProcess) -> str:
    lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
    for line in lines:  # git's first fatal/error line names the cause; later lines are advice
        if line.startswith(("fatal:", "error:")):
            return line
    return lines[-1] if lines else f"git exited {proc.returncode}"


def _atomic_dir(final: Path, build: Callable[[Path], None]) -> bool:
    """Build a directory at a temporary path beside ``final`` and rename it in.

    ``build`` gets the (not yet existing) target path to create. Returns False when
    another process put ``final`` in place first. On any failure nothing is left."""
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=final.parent))
    try:
        target = tmp / "entry"
        build(target)
        try:
            os.rename(target, final)
        except OSError:
            if final.exists():
                return False
            raise
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --- file sources ---------------------------------------------------------------
# The backends live in apu.sources; their names stay importable from apu.cache.


def open_source(src: str, base: Path, field_path: str) -> Source:
    try:
        return _open_source(src, base)
    except SourceError as exc:
        raise FetchError(field_path, str(exc)) from None


# --- fetch ----------------------------------------------------------------------

@dataclass
class FetchReport:
    lines: list[str] = field(default_factory=list)
    repos_hit: int = 0
    repos_cloned: int = 0
    blobs_new: int = 0
    blobs_known: int = 0
    notes: list[str] = field(default_factory=list)


class Cache:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.repos = self.root / "repos"
        self.work = self.root / "work"
        self.blobs = self.root / "blobs"
        self.keys = self.root / "keys"

    # repos
    def mirror_path(self, url: str) -> Path:
        return self.repos / f"{repo_key(url)}.git"

    def ensure_mirror(self, url: str, field_path: str, refresh: bool) -> tuple[Path, bool]:
        """Return (mirror, hit). Clones on a miss; fetches on a hit only if refresh."""
        mirror = self.mirror_path(url)
        if mirror.is_dir():
            if refresh:
                proc = _git(["fetch", "--prune", "--quiet"], cwd=mirror)
                if proc.returncode != 0:
                    raise FetchError(field_path, f"cannot fetch {url}: {_git_error(proc)}")
            return mirror, True

        def build(target: Path) -> None:
            proc = _git(["clone", "--mirror", "--quiet", url, str(target)])
            if proc.returncode != 0:
                raise FetchError(field_path, f"cannot clone {url}: {_git_error(proc)}")

        created = _atomic_dir(mirror, build)
        return mirror, not created

    def ensure_checkout(self, mirror: Path, dest: Path, ref: str | None, ref_path: str, refresh: bool) -> None:
        if dest.is_dir() and not refresh:
            return
        spec = ref or "HEAD"
        proc = _git(["rev-parse", "--verify", "--quiet", f"{spec}^{{commit}}"], cwd=mirror)
        if proc.returncode != 0:
            raise FetchError(ref_path, f"unknown ref {spec!r} in the repo")
        sha = proc.stdout.strip()
        if dest.is_dir():
            head = _git(["rev-parse", "HEAD"], cwd=dest)
            if head.returncode == 0 and head.stdout.strip() == sha:
                return

        def build(target: Path) -> None:
            for args, cwd in (
                (["clone", "--quiet", "--no-checkout", str(mirror), str(target)], None),
                (["checkout", "--quiet", "--detach", sha], target),
            ):
                p = _git(args, cwd=cwd)
                if p.returncode != 0:
                    raise FetchError(ref_path, f"cannot check out {spec!r}: {_git_error(p)}")

        if dest.is_dir():  # refreshed to a new commit: replace the old checkout
            stale = dest.with_name(f".old-{dest.name}")
            shutil.rmtree(stale, ignore_errors=True)
            os.rename(dest, stale)
            try:
                _atomic_dir(dest, build)
            except BaseException:
                os.rename(stale, dest)
                raise
            shutil.rmtree(stale, ignore_errors=True)
        else:
            _atomic_dir(dest, build)

    # blobs
    def blob_path(self, digest: str) -> Path:
        return self.blobs / digest

    def put_blob(self, path: Path) -> tuple[str, bool]:
        """Store a file by its sha256, reading the source once. Returns (digest, newly_stored)."""
        with open(path, "rb") as src:
            return self.put_stream(src)

    def put_stream(self, src: Any) -> tuple[str, bool]:
        """Store a binary stream by its sha256. Returns (digest, newly_stored)."""
        self.blobs.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256()
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=self.blobs)
        try:
            with os.fdopen(fd, "wb") as out:
                for chunk in iter(lambda: src.read(1 << 20), b""):
                    h.update(chunk)
                    out.write(chunk)
            digest = h.hexdigest()
            final = self.blob_path(digest)
            if final.is_file():
                Path(tmp).unlink()
                return digest, False
            os.replace(tmp, final)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return digest, True

    # keys: a remote item's identity -> the blob that holds it
    def _key_path(self, key: str) -> Path:
        return self.keys / hashlib.sha256(key.encode("utf-8")).hexdigest()

    def lookup_key(self, key: str) -> str | None:
        """The blob digest recorded for ``key``, if that blob is still in the cache."""
        try:
            entry = json.loads(_read_record(self._key_path(key), KEY_MAX_BYTES))
        except FileNotFoundError:
            return None
        except OSError:
            raise FetchError('cache key', 'cannot read bounded regular record') from None
        except (ValueError, RecursionError):
            return None
        if not isinstance(entry, dict):
            return None
        digest = entry.get("sha256") if entry.get("key") == key else None
        if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
            return None
        return digest if self.blob_path(digest).is_file() else None

    def record_key(self, key: str, digest: str) -> None:
        body = json.dumps({"key": key, "sha256": digest})
        if len(body.encode('utf-8')) > KEY_MAX_BYTES:
            raise FetchError('cache key', 'record exceeds size limit')
        self.keys.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=self.keys)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(body)
        os.replace(tmp, self._key_path(key))

    def write_manifest(self, name: str, entries: list[dict[str, Any]]) -> None:
        target = self.work / name / ".apu-files.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"files": entries}, indent=2, sort_keys=True) + "\n"
        if len(body.encode('utf-8')) > MANIFEST_MAX_BYTES:
            raise FetchError('manifest', 'record exceeds size limit')
        try:
            if _read_record(target, MANIFEST_MAX_BYTES) == body:
                return
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError):
            raise FetchError('manifest', 'cannot read bounded regular record') from None
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(body)
        os.replace(tmp, target)


def fetch(data: dict[str, Any], root: Path, base: Path, refresh: bool = False) -> FetchReport:
    """Fetch every repo and file a validated agent.yaml declares into the cache."""
    cache = Cache(root)
    report = FetchReport()
    name = data["name"]
    if "/" in name or name in (".", "..") or name.startswith("."):
        raise FetchError("name", f"cannot be used as a cache directory name: {name!r}")

    for i, repo in enumerate(data["repos"]):
        url = repo["url"]
        rel = repo.get("path") or repo_name(url)
        rel = _safe_relative(rel, f"repos[{i}].path")
        mirror, hit = cache.ensure_mirror(url, f"repos[{i}].url", refresh)
        cache.ensure_checkout(mirror, cache.work / name / rel, repo.get("ref"), f"repos[{i}].ref", refresh)
        if hit:
            report.repos_hit += 1
            report.lines.append(f"HIT {url}")
        else:
            report.repos_cloned += 1
            report.lines.append(f"MISS {url} (cloned)")

    manifest = cache_files(data, cache, base, report)
    if manifest:
        report.notes += place_files(cache, manifest, cache.work / name)
        cache.write_manifest(name, manifest)
    return report


# --- files: cache and place at dest ----------------------------------------------

def cache_files(data: dict[str, Any], cache: Cache, base: Path, report: FetchReport | None = None) -> list[dict[str, Any]]:
    """Store every ``files[i]`` source in blobs/ (each source read once); return the manifest."""
    manifest: list[dict[str, Any]] = []
    for i, entry in enumerate(data.get("files") or []):
        field_path = f"files[{i}].src"
        source = open_source(entry["src"], base, field_path)
        stored = []
        try:
            for item in source.items():
                digest = cache.lookup_key(item.key) if item.key else None
                if digest is not None:
                    new = False
                    if report is not None and item.label:
                        report.lines.append(f"HIT {item.label}")
                else:
                    with item.open() as stream:
                        digest, new = cache.put_stream(stream)
                    if item.key:
                        cache.record_key(item.key, digest)
                        if report is not None and item.label:
                            report.lines.append(f"MISS {item.label} (downloaded)")
                if report is not None:
                    report.blobs_new += new
                    report.blobs_known += not new
                stored.append({"name": item.name, "sha256": digest})
        except NotImplementedError as exc:
            raise FetchError(field_path, str(exc)) from None
        except SourceError as exc:
            raise FetchError(field_path, str(exc)) from None
        manifest.append({"src": entry["src"], "dest": entry["dest"], "blobs": stored})
    return manifest


def _src_basename(src: str) -> str:
    parts = urlsplit(src) if "://" in src else None
    path = unquote(parts.path) if parts else src
    name = Path(path.rstrip("/")).name
    return name or (parts.netloc if parts else "")  # gs://bucket/ is placed as <bucket>/


def dest_parts(dest: str, src: str, name: str) -> list[str]:
    """The path of one member of a ``files`` entry under the work dir, as parts: the dest without its leading
    ``/``, the source's basename when the dest is a directory (it ends in ``/``), then the member's name
    inside a directory source (``""`` for a single file). `apu run` (plan_files) and `apu send`
    (apu.send.build_bundle) both place by this one rule, so a seat's workspace equals the local one."""
    rel = dest.lstrip("/") if dest.startswith("/") else dest
    parts = [rel] if rel else []
    if dest.endswith("/") or rel == "":
        parts.append(_src_basename(src))
    if name:
        parts.append(name)
    return parts


def _inside(path: str, root: str) -> bool:
    return path != root and os.path.commonpath([path, root]) == root


# Where the harnesses put their own config and context (review A8): a yaml `files` entry may not write there, or
# it could rewrite a harness's permissions, rules or MCP servers, or replace the generated context file.
RESERVED_DIRS = {".cursor", ".codex", ".claude"}
RESERVED_FILES = {"agents.md", "claude.md", ".mcp.json"}


def _reserved(whole: str, root: str) -> bool:
    """``whole`` (a realpath inside ``root``) lands in a reserved place. Case-folded: macOS and Windows file
    systems are case-insensitive, so `.Cursor/` is `.cursor/` there."""
    parts = os.path.relpath(whole, root).split(os.sep)
    return parts[0].lower() in RESERVED_DIRS or (len(parts) == 1 and parts[0].lower() in RESERVED_FILES)


def plan_files(manifest: list[dict[str, Any]], workdir: Path) -> tuple[list[tuple[Path, str]], list[str]]:
    """Resolve every blob of every ``files[i]`` to a path in ``workdir``.

    Returns ([(target, sha256)], notes). Raises FetchError naming ``files[i].dest`` for a
    dest that resolves outside the work dir (``..``, or a symlink inside it that points
    out). Nothing is written here, so a refusal leaves the work dir untouched."""
    root = os.path.realpath(workdir)
    plan: list[tuple[Path, str]] = []
    notes: list[str] = []
    for i, entry in enumerate(manifest):
        field_path = f"files[{i}].dest"
        dest = entry["dest"]
        if not dest.strip():
            raise FetchError(field_path, "must not be empty")
        rel = dest
        if rel.startswith("/"):
            rel = rel.lstrip("/")
            notes.append(f"{field_path}: absolute {dest!r} is placed under the work dir as {rel or '.'!r}")
        for blob in entry["blobs"]:
            target = os.path.join(root, *dest_parts(dest, entry["src"], blob["name"]))
            parent = os.path.realpath(os.path.dirname(target))
            whole = os.path.realpath(target)
            if not (parent == root or _inside(parent, root)) or not _inside(whole, root):
                raise FetchError(field_path, f"{dest!r} resolves outside the work dir ({whole}); refused")
            if _reserved(whole, root):
                raise FetchError(field_path, f"{dest!r} is reserved for the harness's own config or context "
                                             f"(.cursor/, .codex/, .claude/, AGENTS.md, CLAUDE.md, .mcp.json); refused")
            if os.path.isdir(whole):
                raise FetchError(field_path, f"{dest!r} names a directory in the work dir; end it with / to place inside it")
            plan.append((Path(parent) / os.path.basename(target), blob["sha256"]))
    return plan, notes


def place_bundle(bundle: dict[str, bytes], workdir: Path) -> list[str]:
    """Write each delivered file (``dest`` -> bytes) into ``workdir`` at its dest, atomically.

    The seat uses this to materialize an uploaded `files` bundle (apu/send.py) before `apu run`; it never
    reads the sender's filesystem, since the bundle is all it was given. The escape guard mirrors
    ``plan_files`` exactly (a dest with ``..`` or a symlink that points out of the work dir is refused before
    any write), so a bundled path cannot land outside the workspace. Returns the stderr notes."""
    root = os.path.realpath(workdir)
    notes: list[str] = []
    # A reserved dest anywhere in the bundle refuses it before the first write (review A8).
    for dest in bundle:
        try:
            whole = os.path.realpath(os.path.join(root, dest.lstrip("/")))
        except ValueError:
            continue  # a NUL byte: the loop below names it
        if _inside(whole, root) and _reserved(whole, root):
            raise FetchError(f"bundle[{dest!r}]", f"{dest!r} is reserved for the harness's own config or context; refused")
    for dest, content in bundle.items():
        field_path = f"bundle[{dest!r}]"      # dest is always repr'd in a refusal, so control bytes never reach stderr
        if not dest.strip():
            raise FetchError(field_path, "must not be empty")
        rel = dest
        if rel.startswith("/"):
            rel = rel.lstrip("/")
            notes.append(f"{field_path}: absolute {dest!r} is placed under the work dir as {rel or '.'!r}")
        if dest.endswith("/") or rel == "":
            raise FetchError(field_path, f"{dest!r} is a directory; a bundled file needs a file dest")
        # Every OS-level failure of a crafted dest becomes a NAMED FetchError: a NUL byte
        # (ValueError), an over-long component (ENAMETOOLONG) and a dest under a file parent (NotADirectory/
        # FileExists) must not surface as a raw traceback through `apu send`.
        try:
            target = os.path.join(root, rel)
            parent = os.path.realpath(os.path.dirname(target))
            whole = os.path.realpath(target)
            if not (parent == root or _inside(parent, root)) or not _inside(whole, root):
                # repr the realpath too: a newline/ESC in the dest must not reach stderr raw.
                raise FetchError(field_path, f"{dest!r} resolves outside the work dir ({whole!r}); refused")
            if os.path.isdir(whole):
                raise FetchError(field_path, f"{dest!r} names a directory in the work dir")
            real_target = Path(parent) / os.path.basename(target)
            real_target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=real_target.parent)
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(content)
                os.replace(tmp, real_target)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except (OSError, ValueError) as exc:
            raise FetchError(field_path, f"cannot place {dest!r}: {exc.__class__.__name__}") from None
    return notes


def _same_content(target: Path, digest: str) -> bool:
    h = hashlib.sha256()
    try:
        with _regular_reader(target) as (fh, size):
            remaining = size
            while True:
                chunk = fh.read(min(1 << 20, remaining + 1))
                if not chunk:
                    break
                remaining -= len(chunk)
                if remaining < 0:
                    return False
                h.update(chunk)
    except OSError:
        return False
    return h.hexdigest() == digest


def place_files(cache: Cache, manifest: list[dict[str, Any]], workdir: Path) -> list[str]:
    """Copy every blob to its dest in ``workdir``. Every dest is checked before the first
    write; each file is written to a temporary name beside it and renamed in."""
    plan, notes = plan_files(manifest, workdir)
    for target, digest in plan:
        if _same_content(target, digest):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as out, open(cache.blob_path(digest), "rb") as src:
                shutil.copyfileobj(src, out)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return notes
