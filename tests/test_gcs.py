"""gs:// sources. No network: a fake GCS JSON API on a local HTTP server, reached through
STORAGE_EMULATOR_HOST, and the ambient identity replaced by a stub."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import yaml

from apu import sources
from apu.cli import main
from apu.schema import validate

from test_fetch import make_repo

TOKEN = "ya29.fake-token-value-never-printed"


class FakeGcs:
    """Objects keyed by (bucket, name) -> (generation, bytes); records every request."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[int, bytes]] = {}
        self.requests: list[tuple[str, dict]] = []  # (path, query)
        self.auth_headers: list[str | None] = []
        self.require_token = False

    def put(self, bucket: str, name: str, body: bytes) -> None:
        gen = self.objects.get((bucket, name), (1000, b""))[0] + 1
        self.objects[(bucket, name)] = (gen, body)

    def meta(self, bucket: str, name: str) -> dict:
        gen, body = self.objects[(bucket, name)]
        return {"bucket": bucket, "name": name, "generation": str(gen), "size": str(len(body)),
                "md5Hash": base64.b64encode(hashlib.md5(body).digest()).decode()}

    def media_requests(self) -> list[str]:
        return [p for p, q in self.requests if q.get("alt") == ["media"]]


@pytest.fixture
def gcs(monkeypatch):
    fake = FakeGcs()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            fake.requests.append((parts.path, query))
            auth = self.headers.get("Authorization")
            fake.auth_headers.append(auth)
            if fake.require_token and auth != f"Bearer {TOKEN}":
                return self._send(401 if auth is None else 403, b'{"error": {"code": 401}}')
            seg = parts.path.split("/")  # ['', 'storage', 'v1', 'b', bucket, 'o', name?]
            if seg[1:4] != ["storage", "v1", "b"] or len(seg) < 6 or seg[5] != "o":
                return self._send(400, b"{}")
            bucket = unquote(seg[4])
            if len(seg) == 6 or seg[6] == "":  # list
                prefix = query.get("prefix", [""])[0]
                items = [fake.meta(b, n) for (b, n) in sorted(fake.objects) if b == bucket and n.startswith(prefix)]
                if not any(b == bucket for b, _ in fake.objects):
                    return self._send(404, b'{"error": {"code": 404}}')
                return self._send(200, json.dumps({"items": items}).encode())
            name = unquote("/".join(seg[6:]))
            if (bucket, name) not in fake.objects:
                return self._send(404, b'{"error": {"code": 404}}')
            if query.get("alt") == ["media"]:
                gen, body = fake.objects[(bucket, name)]
                if query.get("generation", [str(gen)])[0] != str(gen):
                    return self._send(404, b"{}")
                return self._send(200, body, "application/octet-stream")
            return self._send(200, json.dumps(fake.meta(bucket, name)).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(sources, "ambient_token", lambda: (None, "anonymous"))
    yield fake
    server.shutdown()
    server.server_close()


@pytest.fixture
def cache_dir(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "cache"
    monkeypatch.setenv("APU_CACHE", str(root))
    return root


def write_yaml(tmp_path: Path, files: list[dict]) -> Path:
    url = make_repo(tmp_path, "alpha", "alpha\n")
    data = {"name": "gcs-agent", "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
            "repos": [{"url": url}], "files": files}
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def blobs(cache_dir: Path) -> list[str]:
    return sorted(p.name for p in (cache_dir / "blobs").iterdir() if not p.name.startswith("."))


# --- first fetch downloads, second is metadata only, new generation re-downloads ---------

def test_first_fetch_downloads_second_hits_new_generation_redownloads(tmp_path, cache_dir, gcs, capsys):
    gcs.put("apu-test", "cfg/settings.json", b'{"a": 1}\n')
    path = write_yaml(tmp_path, [{"src": "gs://apu-test/cfg/settings.json", "dest": "/etc/settings.json"}])
    work = cache_dir / "work" / "gcs-agent"

    assert main(["fetch", str(path)]) == 0
    out = capsys.readouterr().out
    assert "MISS gs://apu-test/cfg/settings.json (generation 1001) (downloaded)" in out
    assert len(gcs.media_requests()) == 1
    diagnostic_ok = bool((work / "etc" / "settings.json").read_bytes() == b'{"a": 1}\n')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:132'
    assert blobs(cache_dir) == [hashlib.sha256(b'{"a": 1}\n').hexdigest()]

    gcs.requests.clear()
    assert main(["fetch", str(path)]) == 0
    out = capsys.readouterr().out
    assert "HIT gs://apu-test/cfg/settings.json (generation 1001)" in out
    assert "0 new blob(s), 1 cached blob(s)" in out
    assert gcs.media_requests() == []  # metadata GET only, no media download
    assert len(gcs.requests) == 1

    gcs.put("apu-test", "cfg/settings.json", b'{"a": 2}\n')
    gcs.requests.clear()
    assert main(["fetch", str(path)]) == 0
    out = capsys.readouterr().out
    assert "MISS gs://apu-test/cfg/settings.json (generation 1002) (downloaded)" in out
    assert len(gcs.media_requests()) == 1
    diagnostic_ok = bool((work / "etc" / "settings.json").read_bytes() == b'{"a": 2}\n')
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:149'
    assert len(blobs(cache_dir)) == 2


def test_prefix_lists_objects_and_reuses_them(tmp_path, cache_dir, gcs, capsys):
    gcs.put("apu-test", "mem/one.md", b"same\n")
    gcs.put("apu-test", "mem/sub/two.md", b"same\n")
    gcs.put("apu-test", "mem/", b"")  # a folder placeholder is not a file
    gcs.put("apu-test", "other.md", b"no\n")
    path = write_yaml(tmp_path, [{"src": "gs://apu-test/mem/", "dest": "/agent-data/"}])

    assert main(["fetch", str(path)]) == 0
    out = capsys.readouterr().out
    assert "1 new blob(s), 1 cached blob(s)" in out  # two objects, one content
    work = cache_dir / "work" / "gcs-agent" / "agent-data" / "mem"
    diagnostic_ok = bool((work / "one.md").read_bytes() == b"same\n")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:164'
    diagnostic_ok = bool((work / "sub" / "two.md").read_bytes() == b"same\n")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:165'
    assert not (work.parent / "other.md").exists()

    gcs.requests.clear()
    assert main(["fetch", str(path)]) == 0
    assert gcs.media_requests() == []
    assert [p for p, _ in gcs.requests] == ["/storage/v1/b/apu-test/o"]  # one listing call


def test_apu_run_places_gs_file(tmp_path, cache_dir, gcs, capsys):
    gcs.put("apu-test", "hello.txt", b"hello from gcs\n")
    path = write_yaml(tmp_path, [{"src": "gs://apu-test/hello.txt", "dest": "/in/"}])
    workdir = tmp_path / "wd"
    assert main(["run", str(path), "--prompt", "hi", "--harness", "echo", "--workdir", str(workdir)]) == 0
    diagnostic_ok = bool((workdir / "in" / "hello.txt").read_bytes() == b"hello from gcs\n")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:179'


# --- errors -----------------------------------------------------------------------------

def test_missing_object_names_the_field(tmp_path, cache_dir, gcs, capsys):
    gcs.put("apu-test", "present.txt", b"x")
    path = write_yaml(tmp_path, [{"src": "gs://apu-test/absent.txt", "dest": "/x"}])
    assert main(["fetch", str(path)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool(err.strip() == "error: files[0].src: gs://apu-test/absent.txt not found (HTTP 404)")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:194'
    assert not (cache_dir / "blobs").exists() or blobs(cache_dir) == []


def test_401_without_ambient_identity_names_the_credential_source(tmp_path, cache_dir, gcs, capsys):
    gcs.put("apu-private", "secret.txt", b"x")
    gcs.require_token = True
    path = write_yaml(tmp_path, [{"src": "gs://apu-private/secret.txt", "dest": "/x"}])
    assert main(["fetch", str(path)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool(err.startswith(
        "error: files[0].src: no ambient Google credentials: set GOOGLE_APPLICATION_CREDENTIALS or run gcloud auth"
    ))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:204'
    diagnostic_ok = bool("HTTP 401" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:207'
    diagnostic_ok = bool(gcs.auth_headers == [None])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:203'


def test_ambient_token_is_sent_and_never_printed(tmp_path, cache_dir, gcs, capsys, monkeypatch):
    gcs.put("apu-private", "secret.txt", b"private\n")
    gcs.require_token = True
    monkeypatch.setattr(sources, "ambient_token", lambda: (TOKEN, "gcloud auth print-access-token"))
    path = write_yaml(tmp_path, [{"src": "gs://apu-private/secret.txt", "dest": "/x"}])
    assert main(["fetch", str(path)]) == 0
    diagnostic_ok = bool(set(gcs.auth_headers) == {f"Bearer {TOKEN}"})
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:212'
    captured = capsys.readouterr()
    diagnostic_ok = bool(TOKEN not in captured.out + captured.err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:214'

    monkeypatch.setattr(sources, "ambient_token", lambda: ("ya29.wrong", "Application Default Credentials (google-auth)"))
    gcs.put("apu-private", "secret.txt", b"changed\n")  # new generation: forces a request with the bad token
    assert main(["fetch", str(path)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool("the Google credentials from Application Default Credentials (google-auth) were refused" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:220'
    diagnostic_ok = bool("ya29" not in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:221'


def test_md5_mismatch_stores_nothing(tmp_path, cache_dir, gcs, capsys, monkeypatch):
    gcs.put("apu-test", "f.txt", b"good\n")
    real_meta = gcs.meta
    monkeypatch.setattr(gcs, "meta", lambda b, n: dict(real_meta(b, n), md5Hash="AAAAAAAAAAAAAAAAAAAAAA=="))
    path = write_yaml(tmp_path, [{"src": "gs://apu-test/f.txt", "dest": "/f"}])
    assert main(["fetch", str(path)]) == 1
    diagnostic_ok = bool("does not match its md5Hash" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:230'
    assert blobs(cache_dir) == []


def test_ambient_order_anonymous_override(monkeypatch):
    monkeypatch.setenv("APU_GCS_ANONYMOUS", "1")
    diagnostic_ok = bool(sources.ambient_token() == (None, "anonymous"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:236'


def test_ambient_falls_back_to_gcloud_then_anonymous(monkeypatch, tmp_path):
    import builtins
    import sys as _sys

    monkeypatch.delenv("APU_GCS_ANONYMOUS", raising=False)
    real_import = builtins.__import__

    def no_google(name, *a, **kw):
        if name.startswith("google"):
            raise ImportError(name)
        return real_import(name, *a, **kw)

    for mod in [m for m in _sys.modules if m.startswith("google")]:
        monkeypatch.delitem(_sys.modules, mod)
    monkeypatch.setattr(builtins, "__import__", no_google)
    fake = tmp_path / "bin" / "gcloud"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho tok-from-gcloud\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent))
    diagnostic_ok = bool(sources.ambient_token() == ("tok-from-gcloud", "gcloud auth print-access-token"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:259'
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    diagnostic_ok = bool(sources.ambient_token() == (None, "anonymous"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:261'


# --- validator --------------------------------------------------------------------------

def _spec(src: str) -> dict:
    return {"name": "a", "model": {"provider": "anthropic", "id": "m"},
            "repos": [{"url": "https://github.com/o/r.git"}], "files": [{"src": src, "dest": "/x/"}]}


@pytest.mark.parametrize("src", ["gs://cloud-samples-data/storage/sample.txt", "gs://my_bucket.example.com/a/", "gs://abc/"])
def test_validator_accepts_gs(src):
    assert validate(_spec(src)) == []


@pytest.mark.parametrize("src,needle", [
    ("gs://Upper/x", "bucket name 'Upper' is invalid"),
    ("gs://ab/x", "3-63 characters"),
    ("gs://goog-bucket/x", "goog"),
    ("gs://192.168.0.1/x", "IP address"),
    ("gs:///x", "needs a bucket"),
    ("gs://bucket-x/o?access_token=abc", "query parameter looks like a credential"),
    ("gs://bucket-x/o?generation=5", "gs:// takes no query string"),
])
def test_validator_refuses_bad_gs(src, needle):
    errors = [str(e) for e in validate(_spec(src))]
    diagnostic_ok = bool(len(errors) == 1 and errors[0].startswith("files[0].src: ") and needle in errors[0])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:287'
    diagnostic_ok = bool("abc" not in errors[0] or needle == "needs a bucket")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_gcs.py:288'
