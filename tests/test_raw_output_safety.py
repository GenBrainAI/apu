"""Probe live diagnostic statements with synthetic output, never their subprocesses."""
import ast
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from _pytest.assertion.rewrite import rewrite_asserts

ROOT = Path(__file__).resolve().parents[1]
MARKER = 'SYNTHETIC-RAW-OUTPUT-ONLY-713829'


def function(path, name):
    tree = ast.parse((ROOT / 'tests' / path).read_text())
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)


def execute(nodes, env):
    source = '\n'.join(ast.unparse(n) for n in nodes).encode()
    tree = ast.parse(source)
    rewrite_asserts(tree, source, '<live-diagnostic>')
    exec(compile(tree, '<live-diagnostic>', 'exec'), env)


# Exact predicates are acceptance contracts, not copied replacement statements.
SITES = [
    ('test_run.py', 'lines[:2] == ["alpha-dir", "beta"]'),
    ('test_run.py', 'lines[2:4] == [f"CACHE MISS {two_repos[0][\'url\']}", f"CACHE MISS {two_repos[1][\'url\']}"]'),
    ('test_run.py', 'lines[-2].startswith("TIMING create->first-token ") and lines[-2].endswith("s")'),
    ('test_run.py', 'lines[-1].startswith("TIMING create->answer ") and lines[-1].endswith("s")'),
    ('test_fetch.py', 'lines[0] == f"HIT {url}"'),
    ('test_harness_stdin.py', 'code == 0 and out.decode().splitlines()[0] == "stdin-closed"'),
]


def live_predicate(path, predicate):
    wanted = ast.dump(ast.parse(predicate, mode='eval').body)
    matches = []
    for parent in ast.walk(ast.parse((ROOT / 'tests' / path).read_text())):
        for field in ('body', 'orelse', 'finalbody'):
            statements = getattr(parent, field, [])
            if not isinstance(statements, list):
                continue
            for i, n in enumerate(statements):
                value = n.test if isinstance(n, ast.Assert) else n.value if isinstance(n, ast.Assign) else None
                if value is not None and ast.dump(value) == wanted:
                    selected = [n]
                    if isinstance(n, ast.Assign):
                        following = statements[i + 1]
                        assert isinstance(following, ast.Assert)
                        assert ast.dump(following.test) == ast.dump(n.targets[0]) .replace('Store()', 'Load()')
                        selected.append(following)
                    matches.append(selected)
    assert len(matches) == 1, 'live predicate missing or changed'
    return matches[0]


@pytest.mark.parametrize('path,predicate', SITES)
def test_live_predicates_and_redaction(path, predicate):
    nodes = live_predicate(path, predicate)
    for dirty in (False, True):
        lines = ['alpha-dir', 'beta', 'CACHE MISS a', 'CACHE MISS b',
                 'TIMING create->first-token 1s', 'TIMING create->answer 1s']
        if path == 'test_fetch.py': lines = ['HIT a']
        env = {'lines': [MARKER] * 6 if dirty else lines, 'two_repos': [{'url': 'a'}, {'url': 'b'}],
               'url': 'a', 'code': 0, 'out': (MARKER if dirty else 'stdin-closed').encode(),
               'version': MARKER if dirty else '1.0.0', 'TAG': 'v1.0.0',
               'manifest': {'apuq': {'version': '1.0.0'}}, 'resolved': MARKER if dirty else '1.0.0',
               'pinned_apuq_sha': lambda: 'a' * 40}
        if dirty:
            with pytest.raises(AssertionError) as raised:
                execute(nodes, env)
            exposed = MARKER in str(raised.value)
            assert not exposed, 'assertion exposed subprocess marker'
        else:
            execute(nodes, env)


@pytest.mark.parametrize('path,expression', [
    ('test_run.py', 'float(lines[-1].split()[-1][:-1])'),
    ('test_fetch.py', 'float(lines[-1].split(" in ", 1)[1].split("s ", 1)[0])'),
])
def test_numeric_failure_reason(path, expression):
    tree = ast.parse((ROOT / 'tests' / path).read_text())
    wanted = ast.dump(ast.parse(expression, mode='eval').body)
    node = next(n for n in ast.walk(tree) if isinstance(n, (ast.Assign, ast.Expr)) and ast.dump(n.value) == wanted)
    owner = next((n for n in ast.walk(tree) if isinstance(n, ast.Try) and node in n.body), None)
    for value in ('1.25', MARKER):
        env = {'lines': ['TIMING in ' + value + 's ']}
        if value == MARKER:
            with pytest.raises(ValueError) as raised:
                execute([owner or node], env)
            exposed = MARKER in str(raised.value)
            assert not exposed, 'numeric conversion exposed subprocess marker'
        else:
            execute([owner or node], env)
