"""`apu send` places a `files` entry whose dest ends in `/` exactly where `apu run` places it.

build_bundle derived its keys without the source basename, so `{src: note.md, dest: memory/}` was refused at
the seat ("is a directory") and `{src: seed, dest: data/}` lost the `seed/` level. The seat workspace must
equal the local one. Control: a file dest and a directory dest without `/` keep their keys.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from apu import cli
from apu.cache import place_bundle
from apu.run import run
from apu.send import build_bundle
from tests.test_run import bare_repo

FILES = [{"src": "note.md", "dest": "memory/"}, {"src": "seed", "dest": "data/"},
         {"src": "note.md", "dest": "/abs/dir/"}, {"src": "seed/", "dest": "/"}]
CONTROL = [{"src": "note.md", "dest": "plain/note.md"}, {"src": "seed", "dest": "tree"},
           {"src": "note.md", "dest": "/abs/file.md"}]


@pytest.fixture
def base(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    base = tmp_path / "base"
    (base / "seed" / "sub").mkdir(parents=True)
    (base / "note.md").write_text("note\n")
    (base / "seed" / "sub" / "n.md").write_text("n\n")
    (base / "seed" / "top.md").write_text("top\n")
    return base


def spec_for(tmp_path: Path, files: list[dict]) -> dict:
    url = bare_repo(tmp_path, "demo", {"f.txt": "f"})
    return {"name": "t-agent", "model": {"provider": "anthropic", "id": "m"}, "harness": {"name": "echo"},
            "repos": [{"url": url}], "files": files}


def placed(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and "demo" not in p.relative_to(root).parts and p.name != ".mcp.json"}


def test_bundle_lands_where_run_places_the_files(base, tmp_path):
    spec = spec_for(tmp_path, FILES)
    local = tmp_path / "local"
    run(spec, "hi", workdir=local, base=base)
    expected = placed(local)
    assert {"memory/note.md", "data/seed/sub/n.md", "data/seed/top.md", "abs/dir/note.md",
            "seed/sub/n.md", "seed/top.md"} == set(expected)  # the documented layout, not only "equal"

    bundle = build_bundle(spec, base)
    assert {"memory/note.md", "data/seed/sub/n.md", "data/seed/top.md"} <= set(bundle)
    seat = tmp_path / "seat"
    seat.mkdir()
    place_bundle(bundle, seat)
    assert placed(seat) == expected


def test_file_dests_and_plain_directory_dests_keep_their_keys(base, tmp_path):
    spec = spec_for(tmp_path, CONTROL)
    assert set(build_bundle(spec, base)) == {"plain/note.md", "tree/sub/n.md", "tree/top.md", "/abs/file.md"}
    local, seat = tmp_path / "local", tmp_path / "seat"
    run(spec, "hi", workdir=local, base=base)
    seat.mkdir()
    place_bundle(build_bundle(spec, base), seat)
    assert placed(seat) == placed(local)


def test_fake_place_send_with_a_directory_dest_exits_0(base, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APU_SEND_PLACE", "fake")
    path = base / "agent.yaml"
    path.write_text(yaml.safe_dump(spec_for(tmp_path, FILES[:2])))
    code = cli.main(["send", str(path), "--org", "org", "--prompt", "hi"])
    captured = capsys.readouterr()
    assert code == 0
    diagnostic_ok = bool("is a directory" not in captured.err)
    assert diagnostic_ok, "the seat refused the bundle key as a directory"
    diagnostic_ok = bool({"memory", "data", "demo"} <= set(captured.out.splitlines()))
    assert diagnostic_ok, "the echo harness must list the seat's memory, data and demo dirs"
