"""Test code that uses os.waitid runs only where os.waitid exists.

macOS Python before 3.13 has no os.waitid, os.WNOWAIT or os.P_PID. A test that reaches them unguarded fails there
with AttributeError, though it passes on Linux, so a Linux FULL can never show it. Three findings of this class on
2026-11-20 (secrev's mac imitation at 0127430c; the reap-race spy; test_run's fake pid) made it a check.

A reference is `os.waitid`, `os.WNOWAIT` or `os.P_PID` (also through posix, `import os as x`, or `from os import`),
`getattr(os, 'waitid')` without a default, `from os import *` itself, and `monkeypatch.setattr` / `delattr` of one
of those names on os, or of the string target 'os.waitid', without `raising=False` (it raises when the name is
missing). Each reference in tests/ must be guarded by one of these:
- an enclosing `if <present>:` body, an `else:` of `if <absent>:`, or an earlier `if <absent>:` in the same body
  that skips, returns or raises;
- for code that runs only when a function is called (its body, or a fixture named as a test's parameter): a
  decorator on an enclosing function or class that is `skipif(<absent>)`, written inline, bound to a name in the
  same file, or imported from a sibling tests/ module (g032_script_runner.needs_waitid); a module-level
  `pytestmark` holding one; or being inside a module-level helper or fixture whose every use is itself guarded;
- a `# waitid-ok: <why>` comment on the line, pinned in WAITID_OK_SITES.
A check is `hasattr(<x>, NAME)`, `getattr(<x>, NAME, <default>)` or a `_can_retain()` call, combined with not, and,
or; <present> is an expression whose truth means os.waitid exists, <absent> one whose falsehood does. A skip mark
does not guard what runs at import: default arguments, decorator arguments (parametrize values), annotations, and
class or module bodies (secrev's NITs on #106).

What it does not claim: a test that depends on os.waitid only through apu code (apu.harness, apu.work) without
naming it is not seen. Two of the three rows at a0bdea1b were of that kind, as was test_run's fake pid. Nor are
getattr(os, <computed>), sys.modules or importlib lookups, mock.patch / mock.patch.object, a name a star import
binds (the star import itself is refused), a check stored in a variable or written as a comparison
(`hasattr(os, 'waitid') is False`), or code built at run time. Deliberate evasions are not caught either
(secrev's NIT on #108): a setattr/delattr whose object and name are passed by keyword; os.__dict__['waitid'] or
vars(os); a module alias made by assignment (`o = os`; only `import os as o` is followed); a skip that a later
assignment undoes (`pytestmark = []`, or needs_waitid rebound after it is defined), since any binding to a skipif
counts; and an earlier `if <absent>:` that ends in any `x.skip()` call, which is read as an exit whatever x is.
"""
import ast
import io
import re
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAMES = {'waitid', 'WNOWAIT', 'P_PID'}
CHECKS = NAMES | {'_can_retain'}
OS_MODULES = {'os', 'posix'}
OK = re.compile(r'#\s*waitid-ok:\s*\S')
TARGET = re.compile(r'(?:os|posix)\.(?:waitid|WNOWAIT|P_PID)')
# (path under tests/, stripped line) of every `# waitid-ok:` line; empty today.
WAITID_OK_SITES = set()


def _is_check(node):
    """hasattr(<x>, NAME), getattr(<x>, NAME, <default>) or a _can_retain() call: true exactly when waitid exists."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', None)
    if name == '_can_retain':
        return True
    named = len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value in NAMES
    return named and (name == 'hasattr' or (name == 'getattr' and len(node.args) == 3))


def _present_if(node, value):
    """Whether `node` evaluating to `value` (True or False) means this Python has os.waitid. Reads not, and, or;
    anything else (a comparison, a call of another kind) proves nothing."""
    if _is_check(node):
        return value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _present_if(node.operand, not value)
    if isinstance(node, ast.BoolOp):
        parts = [_present_if(v, value) for v in node.values]
        if isinstance(node.op, ast.And):
            return any(parts) if value else all(parts)
        return all(parts) if value else any(parts)
    return False


def _is_skipif(node):
    """A call skipif(<check>, ...): pytest.mark.skipif, mark.skipif, or a bare skipif."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', None)
    if name != 'skipif':
        return False
    cond = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == 'condition'), None)
    # The test runs when the condition is false, so false must mean os.waitid exists.
    return cond is not None and _present_if(cond, False)


def _skip_names(tree, here, seen=None):
    """Names that this module binds to a skipif(<check>), directly or by import from a sibling tests/ module."""
    seen = set() if seen is None else seen
    seen.add(here)
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and _is_skipif(node.value):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            sibling = here.parent / (node.module.replace('.', '/') + '.py')
            if sibling.is_file() and sibling not in seen:
                theirs = _skip_names(ast.parse(sibling.read_text()), sibling, seen)
                names.update(a.asname or a.name for a in node.names if a.name in theirs)
    return names


def _guards_marks(node, skip_names):
    """A decorator, or a pytestmark value, that skips without os.waitid."""
    items = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
    for item in items:
        if _is_skipif(item):
            return True
        if isinstance(item, ast.Name) and item.id in skip_names:
            return True
    return False


def _exits(body):
    last = body[-1] if body else None
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    return (isinstance(last, ast.Expr) and isinstance(last.value, ast.Call)
            and isinstance(last.value.func, ast.Attribute) and last.value.func.attr == 'skip')


def _references(tree):
    """Every node in a module that reaches os.waitid, os.WNOWAIT or os.P_PID."""
    modules, direct = set(OS_MODULES), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.asname for a in node.names if a.name in OS_MODULES and a.asname)
        elif isinstance(node, ast.ImportFrom) and node.module in OS_MODULES:
            hit = [a for a in node.names if a.name in NAMES or a.name == '*']
            direct.update(a.asname or a.name for a in hit if a.name != '*')
            if hit:
                yield node  # a star import is refused itself: the names it binds can't be read statically
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr in NAMES and isinstance(node.value, ast.Name)
                and node.value.id in modules):
            yield node
        elif isinstance(node, ast.Name) and node.id in direct and isinstance(node.ctx, ast.Load):
            yield node
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'getattr'
              and len(node.args) == 2 and isinstance(node.args[0], ast.Name) and node.args[0].id in modules
              and isinstance(node.args[1], ast.Constant) and node.args[1].value in NAMES):
            yield node
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr in ('setattr', 'delattr') and not _raising_false(node)
              and (_os_name_pair(node.args, modules) or _os_name_target(node.args))):
            yield node


def _raising_false(call):
    return any(k.arg == 'raising' and isinstance(k.value, ast.Constant) and k.value.value is False
               for k in call.keywords)


def _os_name_pair(args, modules):
    """setattr(os, 'waitid', ...)"""
    return (len(args) >= 2 and isinstance(args[0], ast.Name) and args[0].id in modules
            and isinstance(args[1], ast.Constant) and args[1].value in NAMES)


def _os_name_target(args):
    """setattr('os.waitid', ...): monkeypatch's string target"""
    return (len(args) >= 1 and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str)
            and bool(TARGET.fullmatch(args[0].value)))


class _Module:
    def __init__(self, source, path):
        self.tree = ast.parse(source)
        self.parent = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
        self.skip_names = _skip_names(self.tree, path)
        self.module_marked = any(
            isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'pytestmark' for t in n.targets)
            and _guards_marks(n.value, self.skip_names) for n in self.tree.body)
        self.helpers = {n.name: n for n in self.tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self._memo = {}

    def _uses(self, name):
        """Every place the module uses a top-level function: a load of its name, or a parameter named after it."""
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load):
                yield node
            elif isinstance(node, ast.arg) and node.arg == name:
                yield node

    def guarded(self, node, stack=()):
        # A skip mark, a pytestmark or a guarded caller stops only code that runs when a function is called.
        # Defaults, decorators (parametrize values), annotations and class or module bodies run at import.
        # A fixture named as a test's parameter runs when that test is called, not at import.
        deferred = isinstance(node, ast.arg)
        child = node
        while child in self.parent:
            up = self.parent[child]
            if isinstance(up, ast.If) and child in up.body and _present_if(up.test, True):
                return True
            if isinstance(up, ast.If) and child in up.orelse and _present_if(up.test, False):
                return True
            for field in ('body', 'orelse', 'finalbody'):
                block = getattr(up, field, None)
                if isinstance(block, list) and child in block:
                    for stmt in block[:block.index(child)]:
                        if isinstance(stmt, ast.If) and _present_if(stmt.test, False) and _exits(stmt.body):
                            return True
            if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                in_body = child in up.body if isinstance(up.body, list) else child is up.body
                deferred = deferred or in_body
            if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and deferred:
                if any(_guards_marks(d, self.skip_names) for d in up.decorator_list):
                    return True
                if self.parent.get(up) is self.tree and up.name in self.helpers and self._helper_guarded(up, stack):
                    return True
            child = up
        return deferred and self.module_marked

    def _helper_guarded(self, func, stack):
        if func.name in stack:
            return False
        if func.name not in self._memo:
            uses = [u for u in self._uses(func.name) if not self._inside(u, func)]
            self._memo[func.name] = bool(uses) and all(self.guarded(u, stack + (func.name,)) for u in uses)
        return self._memo[func.name]

    def _inside(self, node, func):
        while node in self.parent:
            node = self.parent[node]
            if node is func:
                return True
        return False


def unguarded(source, path):
    """Line numbers of every unguarded reference in one module, minus the `# waitid-ok:` lines."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
        ok_lines = {t.start[0] for t in tokens if t.type == tokenize.COMMENT and OK.search(t.string)}
    except (tokenize.TokenError, SyntaxError):
        ok_lines = set()
    module = _Module(source, path)
    return sorted({n.lineno for n in _references(module.tree)
                   if n.lineno not in ok_lines and not module.guarded(n)})


def _tree_files():
    return sorted(p for p in ROOT.rglob('*.py') if p.name != Path(__file__).name)


def test_every_waitid_reference_in_tests_is_guarded():
    refused = []
    for path in _tree_files():
        for line in unguarded(path.read_text(), path):
            refused.append('%s:%d' % (path.relative_to(ROOT), line))
    diagnostic_ok = not refused
    assert diagnostic_ok, ('a test reaches os.waitid/WNOWAIT/P_PID without a skip that checks for it: '
                           + ', '.join(refused))


def test_every_waitid_ok_line_is_pinned():
    found = set()
    for path in _tree_files():
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if OK.search(line):
                found.add((str(path.relative_to(ROOT)), line.strip()))
    diagnostic_ok = found == WAITID_OK_SITES
    assert diagnostic_ok, 'every `# waitid-ok:` line must be pinned in WAITID_OK_SITES, and every pin must exist'


# One mutant per shape the guard must refuse, then one per guard it must accept. Each is a whole test module.
REFUSED = {
    'bare call': 'import os\ndef test_x(p):\n    os.waitid(os.P_PID, p.pid, os.WEXITED)\n',
    'alias': 'import os as o\ndef test_x(p):\n    o.waitid(1, 2, 3)\n',
    'posix': 'import posix\ndef test_x():\n    posix.WNOWAIT\n',
    'from import': 'from os import waitid as w\ndef test_x():\n    w(1, 2, 3)\n',
    'setattr raising': 'import os\ndef test_x(monkeypatch):\n    monkeypatch.setattr(os, "waitid", None)\n',
    'helper of an unguarded test': ('import os, pytest\nneeds = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                                    'def h(p):\n    return os.waitid(1, p, 3)\n@needs\ndef test_a():\n    h(1)\n'
                                    'def test_b():\n    h(2)\n'),
    'unused helper': 'import os\ndef h():\n    return os.waitid(1, 2, 3)\n',
    'skipif on another thing': ('import os, sys, pytest\n@pytest.mark.skipif(sys.platform == "win32", reason="")\n'
                                'def test_x():\n    os.waitid(1, 2, 3)\n'),
    'if on another thing': 'import os, sys\ndef test_x():\n    if sys.platform == "linux":\n        pass\n    os.waitid(1, 2, 3)\n',
    'else branch': 'import os\ndef test_x():\n    if hasattr(os, "waitid"):\n        pass\n    else:\n        os.waitid(1, 2, 3)\n',
    # secrev's NITs on #106: shapes that run at import, or read the check the wrong way round.
    'default argument under a skip': ('import os, pytest\nneeds = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                                      '@needs\ndef test_x(flag=os.WNOWAIT):\n    pass\n'),
    'parametrize value under a skip': ('import os, pytest\nneeds = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                                       '@needs\n@pytest.mark.parametrize("f", [os.P_PID])\ndef test_x(f):\n    pass\n'),
    'class body under a skip': ('import os, pytest\nneeds = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                                '@needs\nclass T:\n    FLAG = os.WNOWAIT\n    def test_x(self):\n        pass\n'),
    'helper default argument': ('import os, pytest\nneeds = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                                'def h(flag=os.WNOWAIT):\n    return flag\n@needs\ndef test_a():\n    h()\n'),
    'module constant under pytestmark': ('import os, pytest\npytestmark = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                                         'FLAG = os.WNOWAIT\ndef test_x():\n    pass\n'),
    'inverted if': 'import os\ndef test_x():\n    if not hasattr(os, "waitid"):\n        os.waitid(1, 2, 3)\n',
    'inverted skipif': ('import os, pytest\n@pytest.mark.skipif(hasattr(os, "waitid"), reason="")\n'
                        'def test_x():\n    os.waitid(1, 2, 3)\n'),
    'skipif or-ed with an unrelated condition': ('import os, sys, pytest\n'
                                                 '@pytest.mark.skipif(sys.platform == "x" and not hasattr(os, "waitid"), reason="")\n'
                                                 'def test_x():\n    os.waitid(1, 2, 3)\n'),
    'getattr literal': 'import os\ndef test_x():\n    getattr(os, "waitid")(1, 2, 3)\n',
    'setattr string target': 'def test_x(monkeypatch):\n    monkeypatch.setattr("os.waitid", None)\n',
    'star import': 'from os import *\ndef test_x():\n    waitid(1, 2, 3)\n',
    # Kills the mutation "_exits always True": an earlier check that does not leave the body guards nothing.
    'an earlier check that does not exit': ('import os\ndef test_x():\n    if not hasattr(os, "waitid"):\n'
                                            '        print("no waitid")\n    os.waitid(1, 2, 3)\n'),
    'an ok comment without its colon': 'import os\ndef test_x():\n    os.waitid(1, 2, 3)  # waitid ok without colon\n',
}
ACCEPTED = {
    'inline skipif': ('import os, pytest\n@pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                      'def test_x():\n    os.waitid(1, 2, 3)\n'),
    'named skipif': ('import os, pytest\nneeds = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                     '@needs\ndef test_x():\n    os.waitid(1, 2, 3)\n'),
    'can_retain': ('import os, pytest\nfrom apu import harness\n'
                   '@pytest.mark.skipif(not harness._can_retain(), reason="")\ndef test_x():\n    os.waitid(1, 2, 3)\n'),
    'pytestmark': ('import os, pytest\npytestmark = [pytest.mark.skipif(not hasattr(os, "WNOWAIT"), reason="")]\n'
                   'def test_x():\n    os.waitid(1, 2, 3)\n'),
    'class decorator': ('import os, pytest\n@pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\nclass T:\n'
                        '    def test_x(self):\n        os.waitid(1, 2, 3)\n'),
    'if body': 'import os\ndef test_x():\n    if hasattr(os, "waitid"):\n        os.waitid(1, 2, 3)\n',
    'early skip': ('import os, pytest\ndef test_x():\n    if not hasattr(os, "waitid"):\n        pytest.skip("no")\n'
                   '    os.waitid(1, 2, 3)\n'),
    'helper of guarded tests': ('import os, pytest\nneeds = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                                'def h(p):\n    return os.waitid(1, p, 3)\n@needs\ndef test_a():\n    h(1)\n'),
    'fixture of a guarded test': ('import os, pytest\nneeds = pytest.mark.skipif(not hasattr(os, "waitid"), reason="")\n'
                                  '@pytest.fixture\ndef fx(monkeypatch):\n    monkeypatch.setattr(os, "waitid", None)\n'
                                  '@needs\ndef test_a(fx):\n    pass\n'),
    'setattr raising=False': 'import os\ndef test_x(monkeypatch):\n    monkeypatch.setattr(os, "waitid", None, raising=False)\n',
    'else of a negative check': ('import os\ndef test_x():\n    if not hasattr(os, "waitid"):\n        return\n'
                                 '    else:\n        os.waitid(1, 2, 3)\n'),
    'module-level if': 'import os\nif hasattr(os, "WNOWAIT"):\n    FLAG = os.WNOWAIT\n',
    'getattr with a default': 'import os\ndef test_x():\n    getattr(os, "waitid", None)\n',
    'setattr string target, raising=False': ('def test_x(monkeypatch):\n'
                                             '    monkeypatch.setattr("os.waitid", None, raising=False)\n'),
    'skipif with an or': ('import os, sys, pytest\n'
                          '@pytest.mark.skipif(sys.platform == "x" or not hasattr(os, "waitid"), reason="")\n'
                          'def test_x():\n    os.waitid(1, 2, 3)\n'),
    'waitid-ok line': 'import os\ndef test_x():\n    os.waitid(1, 2, 3)  # waitid-ok: a reason\n',
}


def test_every_refused_mutant_fails_the_guard():
    missed = [name for name, source in REFUSED.items() if not unguarded(source, ROOT / 'mutant.py')]
    diagnostic_ok = not missed
    assert diagnostic_ok, 'the guard accepted an unguarded waitid shape: ' + ', '.join(missed)


def test_every_accepted_guard_passes():
    wrong = [name for name, source in ACCEPTED.items() if unguarded(source, ROOT / 'mutant.py')]
    diagnostic_ok = not wrong
    assert diagnostic_ok, 'the guard refused a guarded waitid shape: ' + ', '.join(wrong)


def test_a_needs_waitid_imported_from_the_g032_runner_counts():
    source = ('import os\nfrom g032_script_runner import needs_waitid\n'
              '@needs_waitid\ndef test_x():\n    os.waitid(1, 2, 3)\n')
    diagnostic_ok = not unguarded(source, ROOT / 'mutant.py')
    assert diagnostic_ok, 'needs_waitid from tests/g032_script_runner.py must count as a guard'
