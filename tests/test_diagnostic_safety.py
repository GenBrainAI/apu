"""Diagnostic guard and synthetic failure probes; never forward captured values.

The syntactic guard covers named raw captures, not arbitrary alias/taint flow.
The audit probes resolve live statements by function and assertion ordinal, so
line shifts cannot silently turn a probe into a copied, already-safe predicate.
"""
import ast
import base64
import json
from pathlib import Path
import signal
import unittest
from types import SimpleNamespace as NS

import pytest
from _pytest.assertion.rewrite import rewrite_asserts

ROOT = Path(__file__).parent
SITES = json.loads((ROOT / 'diagnostic_probe_sites.json').read_text())
RAW = {'auth_headers', 'authorization', 'ambient_token', 'calls', 'servers',
       'cfg', 'keep', 'child', 'captured', 'caught', 'errors', 'err', 'stderr',
       'stdout', 'blob', 'payload', 'bodies', 'output', 'token', 'secret',
       'planted', 'request_body', 'captured_requests', 'environ'}


def raw(node):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'len':
        return False
    if isinstance(node, ast.Name) and node.id.lower() in RAW:
        return True
    if isinstance(node, ast.Attribute) and node.attr.lower() in RAW:
        return True
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == 'Authorization':
        return True
    return any(raw(child) for child in ast.iter_child_nodes(node))


def violations(source):
    locations = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assert) and raw(node):
            locations.append(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr.startswith('assert')):
            if any(raw(arg) for arg in node.args + [kw.value for kw in node.keywords]):
                locations.append(node.lineno)
    return sorted(set(locations))


def test_raw_diagnostic_guard():
    found = [(p.relative_to(ROOT).as_posix(), line) for p in ROOT.rglob('*.py')
             for line in violations(p.read_text())]
    assert not found, f'raw diagnostic locations: {found}'


@pytest.mark.parametrize('source', [
    'assert gcs.auth_headers == [None]', 'assert sources.ambient_token() == (None, "anonymous")',
    'assert token not in captured.out + captured.err', 'assert child == keep',
    'self.assertEqual(gw.calls, [])', 'assert result.returncode == 0, result.stderr',
    'assert headers["Authorization"] == expected', 'self.assertTrue(ok, msg=payload)',
])
def test_guard_rejects_unsafe_shapes(source):
    assert violations(source) == [1]


@pytest.mark.parametrize('source', [
    'diagnostic_ok = bool(gw.calls == [])\nassert diagnostic_ok, "calls mismatch"',
    'self.assertEqual(len(gw.calls), 0)',
    'diagnostic_ok = bool(child == keep)\nself.assertTrue(diagnostic_ok, "env mismatch")',
])
def test_guard_accepts_safe_shapes(source):
    assert violations(source) == []


def is_assertion(node):
    return (isinstance(node, ast.Assert) or isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr.startswith('assert'))


def live_check(site):
    tree = ast.parse((ROOT / site['path']).read_text())
    scopes = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == site['function']]
    assert len(scopes) == 1, 'audited function missing or duplicated'
    scope = scopes[0]
    assertions = sorted([n for n in ast.walk(scope) if is_assertion(n)], key=lambda n:n.lineno)
    statement = assertions[site['index']]
    selected = [statement]
    for parent in ast.walk(scope):
        for field in ('body', 'orelse', 'finalbody'):
            body = getattr(parent, field, None)
            if isinstance(body, list) and statement in body:
                index = body.index(statement)
                if index and isinstance(body[index - 1], ast.Assign):
                    previous = body[index - 1]
                    if any(isinstance(t, ast.Name) and t.id == 'diagnostic_ok' for t in previous.targets):
                        selected.insert(0, previous)
    return '\n'.join(ast.unparse(n) for n in selected)


def no_substring_of(secret, text, width=8):
    return all(secret[i:i+width] not in text for i in range(len(secret)-width+1))


def execute_failure(source, env, rewritten):
    raw_source = source.encode()
    tree = ast.parse(raw_source)
    if rewritten:
        rewrite_asserts(tree, raw_source, '<diagnostic-probe>')
    try:
        exec(compile(tree, '<diagnostic-probe>', 'exec'), env)
    except AssertionError as error:
        return str(error)
    pytest.fail('forced mismatch did not fail', pytrace=False)


@pytest.mark.parametrize('site', SITES, ids=[f"{s['path']}:{s['line']}" for s in SITES])
def test_audited_failure_is_redacted(site):
    marker = 'SYNTHETIC-' + 'DIAGNOSTIC-ONLY-784219'
    env = dict(NS=NS, marker=marker, json=json, base64=base64, signal=signal,
               self=unittest.TestCase(), no_substring_of=no_substring_of)
    exec(site['setup'], env)
    source = live_check(site)
    rewritten = not site['path'].startswith('integration/')
    diagnostic = execute_failure(source, env, rewritten)
    exposed = marker in diagnostic
    # Same predicate with reporting isolated must still fail, without its data.
    tree = ast.parse(source)
    first = tree.body[0]
    if isinstance(first, ast.Assign):
        predicate = first.value
    elif isinstance(first, ast.Assert):
        predicate = first.test
    else:
        call = first.value
        name = call.func.attr
        left, right = call.args[:2]
        operations = {'assertEqual': ast.Eq, 'assertIn': ast.In, 'assertNotIn': ast.NotIn}
        assert name in operations, 'unsupported audit predicate'
        predicate = ast.Compare(left=left, ops=[operations[name]()], comparators=[right])
    safe = 'probe_ok = bool(' + ast.unparse(predicate) + ')\nassert probe_ok, "mismatch"'
    safe_diagnostic = execute_failure(safe, env, rewritten)
    safe_exposed = marker in safe_diagnostic
    assert not safe_exposed, 'safe control rendered marker'
    assert not exposed, 'audited failure diagnostic rendered a synthetic credential'


def test_joint_command_failure_does_not_forward_child_output():
    tree = ast.parse((ROOT / 'integration/g032_joint.py').read_text())
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'command')
    marker = 'SYNTHETIC-' + 'STDERR-ONLY-784219'
    env = {'subprocess': NS(run=lambda *a, **kw: NS(returncode=7, stderr=marker, stdout=marker))}
    exec(compile(ast.Module(body=[function], type_ignores=[]), '<command-probe>', 'exec'), env)
    with pytest.raises(RuntimeError) as caught:
        env['command'](['synthetic'])
    diagnostic = str(caught.value)
    exposed = marker in diagnostic
    assert not exposed, 'child stderr was forwarded'
    has_status = '7' in diagnostic
    assert has_status, 'failure must retain exit status'
