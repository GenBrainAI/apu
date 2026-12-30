"""Source backends behind ``files[i].src``: a local path, file:// and gs://.

A backend lists the items behind one ``src``. Each item has a relative name ("" for a
single file), an optional cache ``key`` and an ``open()`` that returns its bytes. When an
item has a key the cache can tell, before opening it, whether it already holds the
content: a gs:// item's key is ``(gs://bucket/object, generation)`` from the object's
metadata, so a second fetch that sees the same generation downloads nothing.

gs:// reads the GCS JSON API over HTTPS with the ambient identity only, in this order:

1. Application Default Credentials through google-auth, if it is installed
   (GOOGLE_APPLICATION_CREDENTIALS, gcloud ADC, the metadata server);
2. ``gcloud auth print-access-token``, if gcloud is on PATH;
3. anonymous, which reads public objects.

Credentials never come from agent.yaml, and no error ever prints a token. Set
``APU_GCS_ANONYMOUS=1`` to skip 1 and 2. ``STORAGE_EMULATOR_HOST`` (the standard GCS
emulator variable) points the backend at another endpoint.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
from apu.harness import ChildOutputError, ChildStart, foreign_cli_env
from apu.work import _DeadlineHTTPHandler, _DeadlineHTTPSHandler
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit

GCS_ENDPOINT = "https://storage.googleapis.com"
GCS_READ_SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"
NO_CREDENTIALS = "no ambient Google credentials: set GOOGLE_APPLICATION_CREDENTIALS or run gcloud auth"
SOURCE_REQUEST_SECONDS = 60   # the whole of one GCS request, from connect to the last byte (task-3d6acbfd)
SOURCE_MIN_BYTES_PER_SECOND = 256 * 1024   # an object download may also take its size at this rate
SOURCE_MAX_SECONDS = 6 * 3600   # the ceiling on any one download, however large the object
GCS_MAX_OBJECT_BYTES = 5 * 2 ** 40   # GCS's own object size limit (5 TiB): a larger declared size is a lie


def download_seconds(size: object) -> float:
    """The whole-request limit for downloading an object of GCS ``size`` bytes: SOURCE_REQUEST_SECONDS plus
    the size at SOURCE_MIN_BYTES_PER_SECOND, so a large object is not cut off but a dripping server still is."""
    try:
        n = int(str(size))
    except (TypeError, ValueError):
        return SOURCE_REQUEST_SECONDS
    n = min(max(0, n), GCS_MAX_OBJECT_BYTES)   # clamped first: a huge int never reaches float division
    return min(SOURCE_MAX_SECONDS, SOURCE_REQUEST_SECONDS + n / SOURCE_MIN_BYTES_PER_SECOND)


def impossible_size(size: object) -> bool:
    """True for a declared GCS size no object can have: a negative integer or one above GCS_MAX_OBJECT_BYTES.
    An absent or non-numeric size is not impossible; download_seconds gives it the fallback deadline."""
    try:
        n = int(str(size))
    except (TypeError, ValueError):
        return False
    return n < 0 or n > GCS_MAX_OBJECT_BYTES


class _CrossOriginRedirect(Exception):
    """A redirect left the request's original origin; the fetch is refused so the bearer token stays home."""


def _origin(url: str) -> tuple[str, str, int | None]:
    """(scheme, host, port) of ``url``. Raises ValueError for a port urlsplit cannot read."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or '').lower(), parts.port or {'http': 80, 'https': 443}.get(scheme)


class _DeadlineRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a SAME-ORIGIN redirect as urlopen did, carrying the request's deadline to the next hop.

    urllib copies ordinary headers, Authorization included, to the redirect target, so a hop to another origin
    (scheme, host or port) would hand that host the bearer token. Such a redirect is refused outright rather than
    followed without the token: a GCS fetch has no need to leave its endpoint, and add_unredirected_header would
    also strip the token from legitimate same-origin hops. The origin is the FIRST request's, kept across hops."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        home = getattr(req, 'apu_origin', None) or _origin(req.full_url)
        try:
            parts = urlsplit(newurl)
            # userinfo would make urllib dial "user:pass@host" as the host; an unreadable port is no origin at all.
            # Any "@" in the authority counts, an EMPTY userinfo ("http://@host/", "http://:@host/") included.
            elsewhere = '@' in parts.netloc or _origin(newurl) != home
        except ValueError:
            elsewhere = True
        if elsewhere:
            fp.close()
            raise _CrossOriginRedirect()
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.apu_deadline = req.apu_deadline
            new.apu_origin = home
        return new

    def http_error_302(self, req, fp, code, msg, headers):
        # urllib parses the Location before redirect_request sees it, so a URL it cannot parse ("http://[::1/x")
        # raised its own ValueError there. A Location nobody can read has no origin: refuse it like any other.
        # Only the parse sits inside the catch; a ValueError while opening a same-origin next hop is not an origin.
        location = headers['location'] if 'location' in headers else headers['uri'] if 'uri' in headers else None
        if location is not None:
            try:
                urlsplit(urljoin(req.full_url, urlsplit(location).geturl()))
            except ValueError:
                fp.close()
                raise _CrossOriginRedirect() from None
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _opener():
    # The deadline handlers of apu.work's queue client (#123): every socket read and write, the TLS
    # handshake included, waits at most what is left of the request's deadline.
    return urllib.request.build_opener(_DeadlineRedirect(), _DeadlineHTTPHandler(), _DeadlineHTTPSHandler())


class SourceError(Exception):
    """A source failure; the cache turns it into a FetchError naming ``files[i].src``."""


@dataclass
class Item:
    name: str
    open: Callable[[], BinaryIO]
    key: str | None = None
    label: str | None = None  # a line for the fetch report, e.g. the gs:// URL and generation


class Source:
    """A backend that lists and reads the files behind one ``files[i].src``."""

    def walk(self) -> Iterator[tuple[str, Path]]:
        """Yield (relative name, local path) for every file. A single file yields ""."""
        raise NotImplementedError

    def items(self) -> Iterator[Item]:
        for name, path in self.walk():
            yield Item(name, lambda p=path: open(p, "rb"))


@dataclass
class LocalSource(Source):
    root: Path

    def walk(self) -> Iterator[tuple[str, Path]]:
        if self.root.is_file():
            yield "", self.root
            return
        for path in sorted(p for p in self.root.rglob("*") if p.is_file()):
            yield path.relative_to(self.root).as_posix(), path


class BucketSource(Source):
    def __init__(self, src: str) -> None:
        self.src = src

    def walk(self) -> Iterator[tuple[str, Path]]:
        raise NotImplementedError(
            f"bucket:// sources are not implemented in apu v1 ({self.src}); "
            "use a local path, file:// or gs:// for now"
        )


# --- gs:// ------------------------------------------------------------------------

def ambient_token() -> tuple[str | None, str]:
    """(token, where it came from). (None, "anonymous") when there is no ambient identity.

    Only the source NAME is ever shown to a user; the token is used in one header."""
    if os.environ.get("APU_GCS_ANONYMOUS"):
        return None, "anonymous"
    try:
        import google.auth
        import google.auth.exceptions
        import google.auth.transport.requests

        try:
            creds, _ = google.auth.default(scopes=[GCS_READ_SCOPE])
            creds.refresh(google.auth.transport.requests.Request())
            if creds.token:
                return creds.token, "Application Default Credentials (google-auth)"
        except google.auth.exceptions.GoogleAuthError:
            pass
    except ImportError:
        pass
    gcloud = shutil.which("gcloud")
    if gcloud:
        env = foreign_cli_env()
        try:
            with ChildStart([gcloud, "auth", "print-access-token"], env):
                proc = subprocess.run([gcloud, "auth", "print-access-token"], capture_output=True, text=True, timeout=30, env=env)  # launch: the gcloud binary on PATH printing an access token
        except ChildOutputError:
            # The output is discarded with its exception: a token printer's bytes are never shown.
            print("apu: gcloud auth print-access-token printed output that is not text; "
                  "reading anonymously", file=sys.stderr)
            proc = None
        except (OSError, subprocess.TimeoutExpired):
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip(), "gcloud auth print-access-token"
    return None, "anonymous"


def gcs_endpoint() -> str:
    host = os.environ.get("STORAGE_EMULATOR_HOST")
    if host:
        return host.rstrip("/") if "://" in host else f"http://{host.rstrip('/')}"
    return GCS_ENDPOINT


def split_gs(src: str) -> tuple[str, str]:
    """gs://bucket/object -> (bucket, object). The object may be "" or end in /."""
    parts = urlsplit(src)
    return parts.netloc, unquote(parts.path[1:] if parts.path.startswith("/") else parts.path)


class _Deadlined:
    """A response whose reads turn the deadline running out (or any transport failure) into a SourceError."""

    def __init__(self, response, what: str) -> None:
        self.response, self.what = response, what

    def read(self, n: int = -1) -> bytes:
        try:
            return self.response.read(n)
        except (OSError, http.client.HTTPException, ArithmeticError):   # TimeoutError is an OSError
            raise SourceError(f"GCS did not finish sending {self.what} in time or the connection failed") from None

    def close(self) -> None:
        self.response.close()

    def __enter__(self) -> "_Deadlined":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _Md5Check:
    """Wrap a response so EOF compares the bytes read with GCS's md5Hash."""

    def __init__(self, stream: BinaryIO, md5_b64: str | None, url: str) -> None:
        self.stream, self.want, self.url = stream, md5_b64, url
        self.h = hashlib.md5()

    def read(self, n: int = -1) -> bytes:
        chunk = self.stream.read(n)
        self.h.update(chunk)
        if not chunk and self.want and base64.b64encode(self.h.digest()).decode() != self.want:
            raise SourceError(f"download of {self.url} does not match its md5Hash; nothing stored")
        return chunk

    def __enter__(self) -> "_Md5Check":
        return self

    def __exit__(self, *exc: object) -> None:
        self.stream.close()


class GcsSource(Source):
    """gs://bucket/object (one object) or gs://bucket/prefix/ (every object under it)."""

    def __init__(self, src: str) -> None:
        self.src = src
        self.bucket, self.object = split_gs(src)
        self._auth: tuple[str | None, str] | None = None

    # http
    def _auth_pair(self) -> tuple[str | None, str]:
        if self._auth is None:
            self._auth = ambient_token()
        return self._auth

    def _request(self, url: str, what: str, limit: float | None = None):
        """One GCS request, bounded as a whole: from connect to its last body byte it takes at most ``limit``
        seconds (default SOURCE_REQUEST_SECONDS), however slowly a server drips. Running out is a SourceError."""
        token, where = self._auth_pair()
        deadline = time.monotonic() + (limit if limit is not None else SOURCE_REQUEST_SECONDS)
        req = urllib.request.Request(url, headers={"User-Agent": "apu"})
        req.apu_deadline = deadline   # the carrier the deadline handlers read when they connect
        req.apu_origin = _origin(url)   # the only origin the bearer token may reach (see _DeadlineRedirect)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            return _Deadlined(_opener().open(req, timeout=max(0.001, deadline - time.monotonic())), what)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                raise SourceError(f"{what} not found (HTTP 404)") from None
            if exc.code in (401, 403):
                if token is None:
                    raise SourceError(f"{NO_CREDENTIALS} (HTTP {exc.code} reading {what})") from None
                raise SourceError(f"the Google credentials from {where} were refused for {what} (HTTP {exc.code})") from None
            raise SourceError(f"GCS answered HTTP {exc.code} for {what}") from None
        except _CrossOriginRedirect:
            raise SourceError(f"GCS redirected {what} to another origin; refused so the credentials stay with GCS") from None
        except ValueError:   # any other ValueError from the opener (e.g. opening a next hop): fixed text, no value
            raise SourceError(f"{what}: bucket request failed") from None
        except ArithmeticError:   # OverflowError from a socket timeout no clock can hold: belt and braces
            raise SourceError(f"the deadline for {what} cannot be set") from None
        except TimeoutError:
            raise SourceError(f"GCS did not answer for {what} in time") from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError):
                raise SourceError(f"GCS did not answer for {what} in time") from None
            raise SourceError(f"cannot reach GCS for {what}: {reason}") from None

    def _json(self, url: str, what: str) -> dict:
        with self._request(url, what) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _object_url(self, name: str) -> str:
        return f"{gcs_endpoint()}/storage/v1/b/{quote(self.bucket, safe='')}/o/{quote(name, safe='')}"

    # listing
    def _metadata(self) -> list[dict]:
        if self.object and not self.object.endswith("/"):
            meta = self._json(self._object_url(self.object), f"gs://{self.bucket}/{self.object}")
            return [meta]
        found: list[dict] = []
        page: str | None = None
        while True:
            query = {"prefix": self.object}
            if page:
                query["pageToken"] = page
            url = f"{gcs_endpoint()}/storage/v1/b/{quote(self.bucket, safe='')}/o?{urlencode(query)}"
            body = self._json(url, self.src)
            found += [o for o in body.get("items", []) if not o["name"].endswith("/")]
            page = body.get("nextPageToken")
            if not page:
                break
        if not found:
            raise SourceError(f"no objects under {self.src}")
        return sorted(found, key=lambda o: o["name"])

    def items(self) -> Iterator[Item]:
        for meta in self._metadata():
            name, generation = meta["name"], str(meta["generation"])
            url = f"gs://{self.bucket}/{name}"
            rel = "" if name == self.object else name[len(self.object):]

            def opener(name: str = name, generation: str = generation, url: str = url, md5: str | None = meta.get("md5Hash"), size: object = meta.get("size")):
                if impossible_size(size):
                    raise SourceError(f"GCS reported an impossible size for {url}")
                media = f"{self._object_url(name)}?{urlencode({'alt': 'media', 'generation': generation})}"
                return _Md5Check(self._request(media, url, download_seconds(size)), md5, url)

            yield Item(rel, opener, key=json.dumps([url, generation]), label=f"{url} (generation {generation})")

    def walk(self) -> Iterator[tuple[str, Path]]:  # pragma: no cover - gs:// is read through items()
        raise NotImplementedError("gs:// sources are read through items()")


# --- choosing a backend -------------------------------------------------------------

def open_source(src: str, base: Path) -> Source:
    """The backend for one ``src``. Raises SourceError for an unknown scheme or a missing path."""
    parts = urlsplit(src)
    scheme = parts.scheme.lower() if "://" in src else ""
    if scheme == "bucket":
        return BucketSource(src)
    if scheme == "gs":
        return GcsSource(src)
    if scheme == "file":
        local = Path(unquote(parts.path))
    elif scheme == "":
        local = Path(src).expanduser()
        if not local.is_absolute():
            local = base / local
    else:
        raise SourceError(f"scheme {scheme}:// is not supported in v1 (supported: a local path, file://, gs://, bucket:// stub)")
    if not local.exists():
        raise SourceError(f"does not exist: {local}")
    return LocalSource(local)
