"""The static scans of tools/env_render_sweep.py: which test functions start a child with an env.

Ported from apuq 2febe493 tests/test_child_pytest_env.py, which holds them beside apuq's check that
child pytest runs drop the outer plugin list. apu has no such check, so only the scans come here,
unchanged: _value, CODE_RUNS_PYTEST, _mentions_pytest_main, _is_child_pytest, _child_calls,
child_pytest_sites, ENV_BY_POSITION, _hands_an_env and env_passing_starts.
"""
import ast
import re

def _value(node, function):
    """A node itself, or, for a name, the one value assigned to it in the
    function (or, failing that, the module); None when that is not one value."""
    if not isinstance(node, ast.Name):
        return node
    for scope in (function, getattr(function, '_module', None)):
        if scope is None:
            continue
        values = [a.value for a in ast.walk(scope) if isinstance(a, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == node.id for t in a.targets)]
        if len(values) == 1:
            return values[0]
        if values:
            return None
    return None


# `-c` code that runs pytest: pytest.main, an alias's .main, or `from pytest import main`.
CODE_RUNS_PYTEST = re.compile(
    r"pytest\.main\b|\bimport\s+pytest\s+as\s+(?P<alias>\w+)[^'\"]*?\b(?P=alias)\.main\b"
    r"|\bfrom\s+pytest\s+import\s[^'\"\n]*\bmain\b")
# Every text form that starts a child pytest. One that lies in no node the AST
# scan judged is flagged where it stands, so a form the scan cannot see fails closed.
STARTS_PYTEST = re.compile(
    r"""['"]-m['"]\s*,\s*['"]py\.?test['"]|-m\s*py\.?test\b|\[\s*['"]py\.?test['"]"""
    r"|\brunpytest|pytest\.main\b|\bimport\s+pytest\s+as\s+(?P<alias>\w+)[^'\"]*?\b(?P=alias)\.main\b"
    r"|\bfrom\s+pytest\s+import\s[^'\"\n]*\bmain\b"
    # runpy.run_module('pytest'), __import__('pytest').main(), the console script by
    # shutil.which('pytest') or by a path ending in /pytest (apuq #105 CSO N1)
    r"""|\brun_module\(\s*['"]py\.?test\b|\b__import__\(\s*['"]py\.?test\b|\bwhich\(\s*['"]py\.?test\b"""
    r"""|[/\\]py\.?test(?:\.exe)?['"]"""
    # importlib.import_module('pytest'), pytest.console_main, _pytest.config.main, and the console
    # script as the last argument of a join or the right side of a Path `/` (apuq #109 CSO N1)
    r"""|\bimport_module\(\s*['"]_?py\.?test\b|\b__import__\(\s*['"]_py\.?test\b|\bconsole_main\b"""
    r"""|\b_pytest\.config\b[^'"\n]*\bmain\b|\bfrom\s+_pytest\.config\s+import\s[^'"\n]*\bmain\b"""
    r"""|\bjoin\(.*?,\s*['"]py\.?test(?:\.exe)?['"]\s*\)|/\s*['"]py\.?test(?:\.exe)?['"]"""
    # ... or of a Path.joinpath, or as a Path.with_name/with_stem (apuq #109 r2 CSO N2)
    r"""|\bjoinpath\(.*?['"]py\.?test(?:\.exe)?['"]\s*\)|\bwith_(?:name|stem)\(\s*['"]py\.?test\b""")


def _mentions_pytest_main(node):
    """Any string piece of a literal, f-string or concatenation runs pytest."""
    return node is not None and any(
        isinstance(n, ast.Constant) and isinstance(n.value, str) and CODE_RUNS_PYTEST.search(n.value)
        for n in ast.walk(node))


def _is_child_pytest(call, function):
    """The nodes that make `call` a child pytest (its argv literal and, for `-c`,
    the code), or None. argv is a literal or a name assigned one: '-m', 'pytest'
    in a row, '-mpytest', or '-c' with code that runs pytest."""
    argv = [*call.args[:1], *(k.value for k in call.keywords if k.arg == 'args')]
    for arg in argv:
        arg = _value(arg, function)
        if not isinstance(arg, (ast.List, ast.Tuple)):
            continue
        words = [e.value if isinstance(e, ast.Constant) else None for e in arg.elts]
        for i, word in enumerate(words):
            following = words[i + 1] if i + 1 < len(words) else None
            if word == '-mpytest' or (word == '-m' and following in ('pytest', 'py.test')):
                return [arg]
            if word == '-c' and i + 1 < len(arg.elts):
                code = _value(arg.elts[i + 1], function)
                if _mentions_pytest_main(code):
                    return [arg, code]
    return None



def _child_calls(tree, parents):
    """(function, call, nodes) for every call that starts a child pytest the AST
    scan can judge, in the innermost function that makes it."""
    for function in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        function._module = tree
        for call in ast.walk(function):
            nodes = _is_child_pytest(call, function) if isinstance(call, ast.Call) else None
            if not nodes:
                continue
            owner = parents[call]
            while not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                owner = parents[owner]
            if owner is function:  # else judged in the nested function that makes the call
                yield function, call, nodes


def child_pytest_sites(root):
    """`path::function` of every function in a test file (this one included)
    that starts a child pytest the scan judges: the site list other suite-wide
    checks of child runs must cover."""
    sites = set()
    for path in sorted((root / 'tests').rglob('*.py')):
        tree = ast.parse(path.read_text(), str(path))
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        sites.update(f'{path.relative_to(root).as_posix()}::{function.name}'
                     for function, _, _ in _child_calls(tree, parents))
    return sites


# Calls that take the env by position, and its index (None: the last positional argument).
ENV_BY_POSITION = {'execve': 2, 'execvpe': 2, 'spawnve': 3, 'spawnvpe': 3, 'execle': None,
                   'execlpe': None, 'spawnle': None, 'spawnlpe': None, 'Popen': 10, 'run': 10,
                   'call': 10, 'check_call': 10, 'check_output': 10,
                   'posix_spawn': 2, 'posix_spawnp': 2}  # posix_spawn[p]: apuq #109 r2 CSO N4


def _hands_an_env(call):
    """`call` is given an env: by `env=`, by a `**{'env': ...}` literal, or by position to a call
    in ENV_BY_POSITION (apuq #109 CSO N3)."""
    if any(k.arg == 'env' or (k.arg is None and isinstance(k.value, ast.Dict) and any(
            isinstance(key, ast.Constant) and key.value == 'env' for key in k.value.keys))
           for k in call.keywords):
        return True
    name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, 'id', None)
    if name not in ENV_BY_POSITION:
        return False
    index = ENV_BY_POSITION[name]
    return len(call.args) > (index if index is not None else 1)


def env_passing_starts(root):
    """`path::function` of every function in a test file that hands a call an env (see
    _hands_an_env) and is no child-pytest site: starts only the exec failure of
    tests/test_child_failure_hides_env.py reaches, which that file must classify (apuq #108 CSO N2).
    Not seen: an env inside a `**kwargs` mapping or a `*args` sequence built elsewhere."""
    sites = set()
    for path in sorted((root / 'tests').rglob('*.py')):
        tree = ast.parse(path.read_text(), str(path))
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        judged = {id(call) for _, call, _ in _child_calls(tree, parents)}
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and id(call) not in judged
                    and _hands_an_env(call)):
                continue
            owner = parents.get(call)
            while owner is not None and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = parents.get(owner)
            sites.add(f'{path.relative_to(root).as_posix()}::{owner.name if owner else "<module>"}')
    return sites - child_pytest_sites(root)


