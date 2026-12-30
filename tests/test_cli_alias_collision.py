"""apu add collision: a newer APUQ mounts its own top-level goal shortcuts (ALIASES, apuq a9b40d9).

APU must then keep APUQ's row instead of adding a second `add` subparser, which argparse refuses with
'conflicting subparser: add'. The newer mount is simulated here, so the test needs no new APUQ: it was
red on apu main before #161. Since A-T9 the pinned APUQ mounts the shortcuts itself and APU adds none, so it
now guards against APU adding its own row again."""
import sys
import unittest

if sys.platform == "win32":
    raise unittest.SkipTest("POSIX only: APUQ CLI imports grp")

import pytest

from apu.cli import main
from apuq.cli import tree


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    for name, path in [('HOME', tmp_path), ('APUQ_HOME', tmp_path / 'apuq'),
                       ('APU_TOKEN_FILE', tmp_path / 'owner.tok')]:
        monkeypatch.setenv(name, str(path))


def _mount_with_alias(monkeypatch):
    real_mount = tree.mount

    def mount(subparsers, prog):
        real_mount(subparsers, prog)
        # What a newer APUQ does: a top-level `add` on the same subparsers action APU then extends. Since the
        # Q-T9 pin the real mount already adds it (apuq tree.ALIASES); then mark that row instead of adding a
        # second one, which argparse itself would refuse before APU ran.
        if 'add' in subparsers.choices:
            subparsers.choices['add'].usage = f'{prog} add MARKER-APUQ-ALIAS'
        else:
            subparsers.add_parser('add', help='apuq shortcut for goal add', usage=f'{prog} add MARKER-APUQ-ALIAS')
    monkeypatch.setattr(tree, 'mount', mount)


def test_known_negative_second_add_parser_conflicts():
    # KN: the instrument. Two `add` parsers on one action are refused by this argparse.
    import argparse
    sub = argparse.ArgumentParser().add_subparsers()
    sub.add_parser('add')
    with pytest.raises(argparse.ArgumentError, match='conflicting subparser: add'):
        sub.add_parser('add')


def test_apu_keeps_apuq_add_when_apuq_mounts_it(monkeypatch, capsys):
    _mount_with_alias(monkeypatch)
    with pytest.raises(SystemExit) as exit_info:
        main(['add', '--help'])
    assert exit_info.value.code == 0
    # APUQ's help prints the purpose first and the usage on its own `USAGE:` line, so read that line, not the
    # first paragraph (which is the purpose and never holds the usage).
    out = capsys.readouterr().out
    usage = [line for line in out.splitlines() if line.startswith('USAGE: ')]
    assert len(usage) == 1, out
    assert usage[0].startswith('USAGE: apu add MARKER-APUQ-ALIAS'), 'APU must keep the row APUQ mounted'
