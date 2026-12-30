"""G016 `apu send`: send the local agent descriptor to a cloud Place and answer the same prompt there.

The descriptor validator already refuses secret VALUES before any upload (acceptance #2). A local `files`
source is bundled for the seat, and each bundled file's CONTENTS are scanned for secret shapes too (the
validator scans the descriptor text, not file bodies): a match refuses, naming the file,
with no upload. The Place is injected: FakeCloud offline; a real place is not built yet.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from apu.cache import dest_parts
from apu.cloud.place import Approval
from apu.schema import secret_shape
from apu.sources import LocalSource, SourceError, open_source


class SendError(Exception):
    pass


def _within(path_real: str, root_real: str) -> bool:
    return path_real == root_real or path_real.startswith(root_real + os.sep)


# Bundle caps (U6): a bundle is small config/seed data, and it must fit the seat's first-task channel. These
# are conservative DoS/sanity limits refused before any upload; a real
# place may need smaller ones.
MAX_BUNDLE_BYTES = 256 * 1024
MAX_BUNDLE_FILES = 64


def _walk_error(exc: OSError) -> None:
    raise exc                                 # fail closed: an unreadable directory is a refusal, not a silent skip


def _scan_secret(content: bytes) -> str | None:
    """A secret shape in the file's bytes. Decoded several ways so a token cannot slip past by encoding:
    utf-8 with errors='replace' (a single stray byte must NOT skip the whole scan — team-apuq U3 B2: strict
    decode let `token\\xff` ship), latin-1 (every byte maps, so a latin-1 file is covered), and utf-16 (a
    UTF-16 seed file). Returns the shape name, or None."""
    texts = [content.decode("utf-8", "replace"), content.decode("latin-1")]
    try:
        texts.append(content.decode("utf-16"))
    except (UnicodeDecodeError, ValueError):
        pass
    for text in texts:
        shape = secret_shape(text)
        if shape:
            return shape
    return None


def build_bundle(data: dict[str, Any], base: Path) -> dict[str, bytes]:
    """The LOCAL `files` sources as an in-memory bundle {dest: bytes}, each scanned for secret shapes.

    A source is local (bundled) or remote (left for the seat) by its backend, not by a ``"://"`` test:
    ``file://`` and ``~`` are LOCAL (team-apuq U3 B1 — the earlier ``"://" in src`` skip dropped file://
    silently). ``gs://`` / ``bucket://`` are remote and are resolved by the seat (refused by name there until a
    later unit). A missing local src, a dest that climbs out of the work dir (``..``, before any provision), or
    a file whose bytes look like a secret is refused (SendError) naming it — before any upload."""
    bundle: dict[str, bytes] = {}
    total = 0
    for i, entry in enumerate(data.get("files") or []):
        src, dest = entry["src"], entry["dest"]
        if ".." in Path(dest).parts:          # pre-provision guard: an escaping dest fails before a seat is made
            raise SendError(f"files[{i}].dest: {dest!r} climbs out of the work dir (..); refused")
        try:
            source = open_source(src, base)
        except SourceError as exc:            # missing local path, or an unknown scheme — named, no traceback
            raise SendError(f"files[{i}].src: {exc}")
        if not isinstance(source, LocalSource):
            continue                          # remote (gs://, bucket://): the seat resolves it, nothing to bundle
        root = Path(source.root)
        root_real = os.path.realpath(root)
        if root.is_file():
            members = [("", root)]            # a single-file src
        else:
            # Walk the directory WITHOUT following symlinks: a dir symlink is not descended
            # (no exfiltration of its tree, no DoS). A dir symlink would otherwise be dropped silently, so
            # refuse it by name.
            members = []
            try:  # onerror fail-closed: an unreadable subdir is refused, not silently skipped
                for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_walk_error):
                    for dn in sorted(dirnames):
                        dp = Path(dirpath, dn)
                        if dp.is_symlink():
                            raise SendError(f"files[{i}] ({src}): member {dp.relative_to(root).as_posix()!r} is "
                                            f"a directory symlink; refused before upload")
                    for fn in filenames:
                        p = Path(dirpath, fn)
                        members.append((p.relative_to(root).as_posix(), p))
                    if len(members) + len(bundle) > MAX_BUNDLE_FILES:
                        break                 # stop listing once over the count cap (don't walk a huge tree)
            except OSError as exc:
                raise SendError(f"files[{i}] ({src}): cannot list the source directory "
                                f"({exc.__class__.__name__}); refused before upload") from None
            members.sort()
        for name, path in members:            # a single file yields "", a directory each of its files
            try:
                if root.is_dir():
                    st = os.lstat(path)       # do NOT follow: decide on the link itself
                    if stat.S_ISLNK(st.st_mode):
                        # a symlink member: allowed only if it resolves inside the src (B3), and to a regular file
                        if not _within(os.path.realpath(path), root_real):
                            raise SendError(f"files[{i}] ({src}): member {name!r} is a symlink that resolves "
                                            f"outside the source; refused before upload")
                        tgt = os.stat(path)   # os.stat follows: raises on a dangling link
                        if not stat.S_ISREG(tgt.st_mode):
                            raise SendError(f"files[{i}] ({src}): member {name!r} is not a regular file; refused "
                                            f"before upload")
                        size = tgt.st_size
                    elif not stat.S_ISREG(st.st_mode):
                        # B4: a FIFO/socket/device would block read_bytes() forever — refuse, never read
                        raise SendError(f"files[{i}] ({src}): member {name!r} is not a regular file; refused "
                                        f"before upload")
                    else:
                        size = st.st_size
                else:
                    size = os.stat(path).st_size   # single-file src
                # B1: refuse on the stat size BEFORE reading, so a huge file is never read or
                # scanned whole; then read at most remaining+1 bytes in case it grew since the stat.
                remaining = MAX_BUNDLE_BYTES - total
                if size > remaining:
                    raise SendError(f"files: the bundle exceeds the {MAX_BUNDLE_BYTES}-byte cap; refused before "
                                    f"upload")
                with open(path, "rb") as fh:
                    content = fh.read(remaining + 1)
                if len(content) > remaining:
                    raise SendError(f"files: the bundle exceeds the {MAX_BUNDLE_BYTES}-byte cap; refused before "
                                    f"upload")
            except OSError as exc:
                # B5: a dangling symlink (FileNotFoundError) or an unreadable member (PermissionError)
                # must be a NAMED refusal, never an uncaught traceback through `apu send`.
                raise SendError(f"files[{i}] ({src}): member {name!r} cannot be read "
                                f"({exc.__class__.__name__}); refused before upload") from None
            shape = _scan_secret(content)
            if shape:
                raise SendError(f"files[{i}] ({src}): the file's contents look like a {shape}; refused before "
                                f"upload — put the secret in a secret:// reference, not a bundled file")
            if dest.strip():
                # the key is where `apu run` places the member (cache.dest_parts): a dest ending in `/` keeps
                # the source's basename inside it. A leading `/` stays, so the seat still notes it.
                key = ("/" if dest.startswith("/") else "") + "/".join(
                    part.rstrip("/") for part in dest_parts(dest, src, name))
            else:
                key = dest                    # an empty dest is refused by name at the seat (place_bundle)
            bundle[key] = content
            total += len(content)
            if len(bundle) > MAX_BUNDLE_FILES:   # count cap (U6), refused before any upload
                raise SendError(f"files: the bundle exceeds {MAX_BUNDLE_FILES} files; refused before upload")
    return bundle


def send(data: dict[str, Any], org: str, place, prompt: str, *, base: Path, approval: Any = None):
    """Validate-already-done; resolve the org (an unheld org is refused here, before any provision), build and
    scan the local-files bundle, provision a seat and run the prompt. Returns the RunResult. `place` is the
    injected Place. The bundle travels to the seat with the descriptor (its delivery channel is U7); the seat
    builds its workspace from the bundle (not the sender's disk), so U3 proves validate -> resolve ->
    bundle-scan -> provision -> run end to end offline.

    The approval receipt is bound to the plan AND the bundle: by default send builds
    `Approval(plan(data, bundle).plan_hash)`, so a descriptor OR a bundled file edited after the plan is
    refused with PlanChanged (U2's receipt rule, extended to the bundle in U5). A caller may pass its own
    pre-approved receipt."""
    identity = place.resolve(org)
    bundle = build_bundle(data, base)
    if approval is None:
        approval = Approval(plan_hash=place.plan(data, bundle).plan_hash)   # receipt covers the bundle too (U5)
    seat = place.provision(data, approval=approval, bundle=bundle, identity=identity)   # provision stores the checked bundle (U5 NIT)
    return place.run(seat, prompt)
