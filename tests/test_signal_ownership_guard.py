"""Signals in test code require an owned process handle, never stored PID data.

Every spelling of a signal-sending function counts (CSO NIT 4 on apu #95): os and posix kill/killpg, however
imported or aliased, getattr on those modules, signal.pthread_kill and signal.pidfd_send_signal. A call is allowed
when it sends signal zero, when it is os.killpg on the .pid of a name that the same scope binds only to a
subprocess.Popen(...), or when its line says why with `# signal-owner: <reason>`. Any other reference to one of
these functions (passed as a value, a star import) is refused. A module that can signal counts however it is
reached: `import os as o`, `o = os`, `subprocess.os`, `from subprocess import os`. Running kill, pkill or killall
as a program (os.system, os.popen, os.exec*/spawn*, subprocess, however imported, positional or `args=`, an
argv held in a variable, or the script of `sh -c`) counts as a signal, and a launch whose program the guard cannot
read needs a `# launch: <reason>` (pinned in LAUNCH_SITES), which never counts as a signal reason. Where a file patches Popen,
the held-Popen exemption does not apply: a patched Popen's pid is a mock. A functools.partial chain is flattened
(a name bound to one is read in its own scope), its fixed keywords count, and `**` keywords are read when they are a
literal or `dict(...)`; any other `**` on a launch is unreadable. The scan covers tests/, apu/ and tools/,
and every `# signal-owner:` line is pinned in SIGNAL_OWNER_SITES. A launcher named at run time
(`getattr(subprocess, <computed>)`) and a non-literal `executable=` are unreadable launches; `executable='/bin/kill'`
runs kill.

What it does not claim (secrev on apu #100): this is a static scan of spellings, so "every spelling" means every one
listed above. Deliberate evasion through any of these is not caught: wrappers outside the WRAPPERS set (busybox,
sudo, doas, flock, unshare, ...); nested functions that rebind a name through `nonlocal`/`global` across scopes;
`__import__`/`importlib` or `sys.modules` lookups of os, signal or subprocess; Python or shell scripts embedded in
strings run by an interpreter (`[sys.executable, '-c', '...']`, NIT 5 of #96); ctypes or cffi calls into libc; and
code generated at run time (exec, eval, compile).
"""
import ast
import io
import re
import tokenize
from pathlib import Path

SENDERS = {'os': {'kill', 'killpg'}, 'posix': {'kill', 'killpg'},
           'signal': {'pthread_kill', 'pidfd_send_signal'}}
ALLOW = re.compile(r'#\s*signal-owner:\s*\S')
LAUNCH = re.compile(r'#\s*launch:\s*\S')  # a launch the guard cannot read; never a signal reason
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Module)
KILLERS = {'kill', 'pkill', 'killall'}
SHELL_KILL = re.compile(r'(?:^|[\s;&|(`])(?:\S*/)?(?:kill|pkill|killall)(?:\s|$)')
LAUNCHERS = {'os.system', 'os.popen', 'subprocess.run', 'subprocess.call', 'subprocess.check_call',
             'subprocess.check_output', 'subprocess.Popen', 'subprocess.getoutput', 'subprocess.getstatusoutput',
             'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell', 'pty.spawn'}
LAUNCHER_PREFIXES = ('os.exec', 'os.spawn', 'os.posix_spawn')
LAUNCHER_MODULES = {'subprocess', 'asyncio', 'pty'}  # with os/posix, the modules whose functions launch a program
SHELLS = {'sh', 'bash', 'dash', 'zsh', 'ksh'}
READABLE_PROGRAMS = {'sys.executable'}  # a first word that names this interpreter, never kill


def _allowed_lines(source, marker=ALLOW):
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return set()
    return {t.start[0] for t in tokens if t.type == tokenize.COMMENT and marker.search(t.string)}


def _parents(tree):
    parent = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    return parent


def _scope(node, parent):
    while not isinstance(node, SCOPES):
        node = parent[node]
    return node


def _own_nodes(scope):
    """The nodes of a scope, without those of the functions nested in it."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, SCOPES):
            stack.extend(ast.iter_child_nodes(node))


class _Names:
    """What each name in one file means: a module that can signal, a signal function, or subprocess.Popen."""

    def __init__(self, tree):
        self.modules = {name: name for name in SENDERS}
        self.functions = {}
        self.popen = {'subprocess.Popen'}
        self.star = []
        self.launcher_modules = {name: name for name in LAUNCHER_MODULES}  # import subprocess as sp
        self.launcher_functions = {}                                       # from subprocess import run as r
        self.partials = {'functools.partial'}                              # from functools import partial as p
        self.partial_names = set()                                         # r = partial(subprocess.run, ...), any scope
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split('.')[0]
                    if alias.name in SENDERS:
                        self.modules[alias.asname or alias.name] = alias.name
                    elif root in SENDERS and alias.asname is None:
                        self.modules[root] = root
                    if alias.name == 'subprocess' and alias.asname:
                        self.popen.add(alias.asname + '.Popen')
                    if alias.name in LAUNCHER_MODULES:
                        self.launcher_modules[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module in SENDERS:
                for alias in node.names:
                    if alias.name == '*':
                        self.star.append(node.lineno)
                    elif alias.name in SENDERS[node.module]:
                        self.functions[alias.asname or alias.name] = f'{node.module}.{alias.name}'
            elif isinstance(node, ast.ImportFrom) and node.module == 'subprocess':
                self.popen.update(alias.asname or alias.name for alias in node.names if alias.name == 'Popen')
            if isinstance(node, ast.ImportFrom) and node.module == 'functools':
                self.partials.update(alias.asname or alias.name for alias in node.names if alias.name == 'partial')
            if isinstance(node, ast.Import):
                self.partials.update(f'{alias.asname}.partial' for alias in node.names
                                     if alias.name == 'functools' and alias.asname)
            if isinstance(node, ast.ImportFrom) and node.module in LAUNCHER_MODULES | {'os', 'posix'}:
                for alias in node.names:
                    module = 'os' if node.module == 'posix' else node.module
                    self.launcher_functions[alias.asname or alias.name] = f'{module}.{alias.name}'
            if isinstance(node, ast.ImportFrom) and node.module not in SENDERS:
                for alias in node.names:        # from subprocess import os
                    if alias.name in SENDERS:
                        self.modules[alias.asname or alias.name] = alias.name
        changed = True
        while changed:                  # aliases of aliases: k = o.kill; stop = k
            changed = False
            for node in ast.walk(tree):
                launcher = isinstance(node, ast.Assign) and self.launcher(node.value)
                if launcher:                # r = subprocess.run; r = functools.partial(subprocess.run, ...)
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in self.launcher_functions:
                            self.launcher_functions[target.id] = launcher
                            if self.is_partial(node.value):
                                self.partial_names.add(target.id)
                            changed = True
                module = isinstance(node, ast.Assign) and self.module(node.value)
                if module:                  # o = os; p = subprocess.os
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in self.modules:
                            self.modules[target.id] = module
                            changed = True
                if isinstance(node, ast.Assign) and self.resolve(node.value):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in self.functions:
                            self.functions[target.id] = self.resolve(node.value)
                            changed = True

    def module(self, node):
        """The signalling module an expression names: a bound name, or any `<x>.os` / `.posix` / `.signal`."""
        if isinstance(node, ast.Name):
            return self.modules.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr in SENDERS:
            return node.attr
        return None

    def resolve(self, node):
        """The signal function an expression names (e.g. 'os.kill'), or None."""
        if isinstance(node, ast.Name):
            return self.functions.get(node.id)
        if isinstance(node, ast.Attribute):
            module = self.module(node.value)
            if module and node.attr in SENDERS[module]:
                return f'{module}.{node.attr}'
        if isinstance(node, ast.Call) and ast.unparse(node.func) == 'getattr' and len(node.args) >= 2:
            target, attribute = node.args[0], node.args[1]
            module = self.module(target)
            if module and isinstance(attribute, ast.Constant) and attribute.value in SENDERS[module]:
                return f'{module}.{attribute.value}'
            if module in ('os', 'posix') and not isinstance(attribute, ast.Constant):
                return f'{module}.<dynamic>'
        return None

    def is_popen(self, node):
        return isinstance(node, ast.Call) and ast.unparse(node.func) in self.popen

    def is_partial(self, node):
        return isinstance(node, ast.Call) and ast.unparse(node.func) in self.partials and bool(node.args)

    def launcher(self, func):
        """The launching function a call's func names ('subprocess.run', 'os.system', ...), however imported, or None."""
        name = None
        if self.is_partial(func):                             # functools.partial(subprocess.run, ...)
            return self.launcher(func.args[0])
        if isinstance(func, ast.Name):
            name = self.launcher_functions.get(func.id)
        elif isinstance(func, ast.Attribute):
            module = self.module(func.value)
            if module in ('os', 'posix'):
                name = f'os.{func.attr}'
            elif isinstance(func.value, ast.Name) and func.value.id in self.launcher_modules:
                name = f'{self.launcher_modules[func.value.id]}.{func.attr}'
            elif isinstance(func.value, ast.Attribute) and func.value.attr in LAUNCHER_MODULES:
                name = f'{func.value.attr}.{func.attr}'      # x.subprocess.run
        elif isinstance(func, ast.Call) and ast.unparse(func.func) == 'getattr' and len(func.args) >= 2:
            target, attribute = func.args[0], func.args[1]    # getattr(subprocess, 'run')
            module = ('os' if self.module(target) in ('os', 'posix') else
                      self.launcher_modules.get(target.id) if isinstance(target, ast.Name) else None)
            if module and not isinstance(attribute, ast.Constant):
                return f'{module}.<dynamic>'
            if module:
                name = f'{module}.{attribute.value}'
        if name and (name in LAUNCHERS or name.startswith(LAUNCHER_PREFIXES)):
            return name
        return None


def _bound(target):
    """The names an assignment target binds (an attribute or item of a name rebinds nothing)."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Starred):
        return _bound(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_bound(e) for e in target.elts))
    return set()


def _held_popen(name, scope, names):
    """True when every binding of `name` in this scope is a subprocess.Popen(...) and there is at least one."""
    bindings = []
    for node in _own_nodes(scope):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(name in _bound(t) for t in targets):
                bindings.append(isinstance(node, ast.Assign) and len(targets) == 1
                                and isinstance(targets[0], ast.Name) and names.is_popen(node.value))
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            if name in _bound(node.optional_vars):
                bindings.append(isinstance(node.optional_vars, ast.Name) and names.is_popen(node.context_expr))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.NamedExpr, ast.Global, ast.Nonlocal, ast.ExceptHandler,
                               ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound = _bound(node.target) if hasattr(node, 'target') else set()
            bound.update(getattr(node, 'names', None) or [] if isinstance(node, (ast.Global, ast.Nonlocal)) else [])
            bound.update(a.asname or a.name for a in getattr(node, 'names', []) if isinstance(a, ast.alias))
            bound.add(getattr(node, 'name', None))
            if name in bound:
                bindings.append(False)
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        if name in {a.arg for a in ast.walk(scope.args) if isinstance(a, ast.arg)}:
            bindings.append(False)
    return bool(bindings) and all(bindings)


def _patches_popen(tree):
    """True when the file replaces Popen anywhere: mock.patch('...Popen'), patch.object(x, 'Popen'),
    monkeypatch.setattr(x, 'Popen', ...), or an assignment to `<x>.Popen`."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and re.search(r'(patch|setattr)', ast.unparse(node.func)):
            if any(isinstance(a, ast.Constant) and isinstance(a.value, str)
                   and (a.value == 'Popen' or a.value.endswith('.Popen')) for a in node.args):
                return True
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Attribute) and t.attr == 'Popen' for t in targets):
                return True
    return False


def _text(node):
    """The literal text of a string argument (the constant parts of an f-string), or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return ' '.join(v.value for v in node.values if isinstance(v, ast.Constant)) or None
    return None


WRAPPERS = {'env', 'timeout', 'nohup', 'xargs', 'nice', 'setsid', 'stdbuf', 'ionice', 'chrt', 'taskset', 'command', 'exec'}
WRAPPER_OPTIONS_WITH_VALUE = {'-n', '-s', '--signal', '-k', '--kill-after', '-o', '-e', '-i', '-u', '-E', '-I', '-L',
                              '-P', '-d', '-c', '-p', '-C', '-t'}
SHELL_COMMAND_FLAG = re.compile(r'-[A-Za-z]*c[A-Za-z]*')       # -c, -ec, -lc, -xc
# Methods that change a list or dict after its literal binding, so the literal no longer says what it holds
# (secrev on #104: kw.update(executable='/bin/kill'); cmd.append('kill')).
MUTATORS = {'insert', '__setitem__', 'reverse', 'sort', 'pop', 'remove', 'clear', '__iadd__', '__ior__',
            'append', 'extend', 'update', 'setdefault', 'popitem', '__delitem__'}


def _binds(target, name):
    return any(isinstance(node, ast.Name) and node.id == name for node in ast.walk(target))


def _scope_bindings(name, scope):
    """The values `name` is bound to in this scope only: a list (empty when it is not bound here), or None when
    some binding cannot be read (a parameter, a for/with/comprehension target, an unpacking, an augmented or item
    or attribute store, a mutating method call, a global/nonlocal, an import or a def)."""
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        args = scope.args
        params = args.posonlyargs + args.args + args.kwonlyargs + [a for a in (args.vararg, args.kwarg) if a]
        if any(param.arg == name for param in params):
            return None
    values = []
    for node in _own_nodes(scope):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    values.append(node.value)
                elif _binds(target, name) or (isinstance(target, (ast.Subscript, ast.Attribute))
                                              and _binds(target.value, name)):
                    return None
        elif isinstance(node, ast.AnnAssign) and _binds(node.target, name):
            if not isinstance(node.target, ast.Name) or node.value is None:
                return None
            values.append(node.value)
        elif isinstance(node, ast.AugAssign) and _binds(node.target, name):
            return None
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) and _binds(node.target, name):
            return None
        elif isinstance(node, ast.withitem) and node.optional_vars is not None and _binds(node.optional_vars, name):
            return None
        elif isinstance(node, ast.NamedExpr) and node.target.id == name:
            return None
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            return None
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                (alias.asname or alias.name.split('.')[0]) == name for alias in node.names):
            return None
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return None
        elif isinstance(node, ast.ExceptHandler) and node.name == name:
            return None
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in MUTATORS
              and isinstance(node.func.value, ast.Name) and node.func.value.id == name):
            return None
    return values


def _bindings(name, at, parent):
    """The values `name` has where it is read: from the innermost scope that binds it, or None (unreadable)."""
    scope = _scope(at, parent)
    while True:
        values = _scope_bindings(name, scope)
        if values is None or values:
            return values
        if isinstance(scope, ast.Module):
            return None                         # bound nowhere we can see: a builtin, a star import
        scope = _scope(parent[scope], parent)


def _program_index(words):
    """The index of the program word after any wrappers (env VAR=1, timeout 5, nice -n 10, ...); None when a word
    on the way cannot be read."""
    i = 0
    while i < len(words):
        if words[i] is None:
            return None
        if words[i].rsplit('/', 1)[-1] not in WRAPPERS:
            return i
        i += 1
        while i < len(words):
            word = words[i]
            if word is None:
                return None
            if word in WRAPPER_OPTIONS_WITH_VALUE:
                i += 2
            elif word.startswith('-') or '=' in word or re.fullmatch(r'[0-9.]+[smhd]?', word):
                i += 1
            else:
                break
    return None


def _argv_verdict(node, ctx, seen=frozenset()):
    """'kill' when an argv (a list, a string, or a name bound to them in scope) runs kill, pkill or killall, also
    behind a wrapper or as the script of a shell's -c flag; 'unreadable' when the guard cannot read its program;
    None when it can and it is not a killer."""
    names, parent = ctx
    if isinstance(node, ast.Name):
        values = None if node.id in seen else _bindings(node.id, node, parent)
        if not values:
            return 'unreadable'
        verdicts = {_argv_verdict(value, ctx, seen | {node.id}) for value in values}
        return 'kill' if 'kill' in verdicts else 'unreadable' if 'unreadable' in verdicts else None
    if isinstance(node, (ast.List, ast.Tuple)):
        if not node.elts:
            return None
        first = node.elts[0]
        if _text(first) is None:                # a program named by an expression: readable only if it resolves
            return 'unreadable' if isinstance(first, ast.Starred) else _argv_verdict(first, ctx, seen)
        words = [None if isinstance(e, ast.Starred) else _text(e) for e in node.elts]
        i = _program_index(words)
        if i is None:
            return 'unreadable'
        program = words[i].rsplit('/', 1)[-1]
        if program in KILLERS:
            return 'kill'
        if program in SHELLS:                   # sh -c / -ec / -lc '<script>', with an optional `--` before it
            for j in range(i + 1, len(words)):
                if words[j] is None:
                    return 'unreadable'
                if SHELL_COMMAND_FLAG.fullmatch(words[j]):
                    rest = words[j + 1:]
                    if rest and rest[0] == '--':
                        rest = rest[1:]
                    if not rest or rest[0] is None:
                        return 'unreadable'
                    return 'kill' if SHELL_KILL.search(rest[0]) else None
        return None
    if ast.unparse(node) in READABLE_PROGRAMS:
        return None
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'str'
            and len(node.args) == 1 and not node.keywords):
        return _argv_verdict(node.args[0], ctx, seen)     # str(python)
    text = _text(node)
    if text is None:
        return 'unreadable'
    return 'kill' if text.rsplit('/', 1)[-1] in KILLERS or SHELL_KILL.search(text) else None


def _fixed_parts(func, names, parent, seen=frozenset()):
    """The positional and keyword arguments a chain of functools.partial fixes in front of a call, and whether the
    whole chain could be read. A partial of a partial is flattened; a name bound to a partial is read in its own
    scope, like an argv name, so a rebinding elsewhere in the file does not stand in for it."""
    if names.is_partial(func):
        args, keywords, readable = _fixed_parts(func.args[0], names, parent, seen)
        return args + list(func.args[1:]), keywords + list(func.keywords), readable
    if isinstance(func, ast.Name) and func.id in names.partial_names:
        values = None if func.id in seen else _bindings(func.id, func, parent)
        if not values:
            return [], [], False
        args, keywords, readable = [], [], True
        for value in values:
            if names.is_partial(value):
                more = _fixed_parts(value, names, parent, seen | {func.id})
                args, keywords, readable = args + more[0], keywords + more[1], readable and more[2]
            elif names.launcher(value) is None:
                readable = False                # rebound to something that is not a launcher
        return args, keywords, readable
    return [], [], True


def _keyword_values(keywords, names, parent):
    """(name, value) for each keyword a launch receives, `**` mappings opened where they can be read; a `**` the
    guard cannot read yields (None, None)."""
    found = []
    for keyword in keywords:
        if keyword.arg is not None:
            found.append((keyword.arg, keyword.value))
            continue
        mapping = keyword.value
        if isinstance(mapping, ast.Name):
            values = _bindings(mapping.id, mapping, parent)
            mapping = values[0] if values and len(values) == 1 else None
        if isinstance(mapping, ast.Dict) and all(isinstance(k, ast.Constant) for k in mapping.keys):
            found.extend((k.value, v) for k, v in zip(mapping.keys, mapping.values))
        elif (isinstance(mapping, ast.Call) and ast.unparse(mapping.func) == 'dict' and not mapping.args
              and all(k.arg is not None for k in mapping.keywords)):
            found.extend((k.arg, k.value) for k in mapping.keywords)
        else:
            found.append((None, None))          # **kwargs from elsewhere: it could carry executable= or args=
    return found


def _launch_verdict(call, names, parent):
    """For a process-launching call: 'kill', 'unreadable' or None (see _argv_verdict); None for any other call."""
    if names.launcher(call.func) is None:
        return None
    fixed_args, fixed_keywords, readable = _fixed_parts(call.func, names, parent)
    keywords = _keyword_values(fixed_keywords + list(call.keywords), names, parent)
    argvs = fixed_args + list(call.args) + [value for name, value in keywords if name == 'args']
    verdicts = {_argv_verdict(argv, (names, parent)) for argv in argvs}
    if not readable or any(name is None for name, _ in keywords):
        verdicts.add('unreadable')
    for name, value in keywords:            # executable='/bin/kill' runs kill whatever argv[0] says
        if name == 'executable':
            text = _text(value)
            if text is not None:
                verdicts.add('kill' if text.rsplit('/', 1)[-1] in KILLERS else None)
            elif ast.unparse(value) not in READABLE_PROGRAMS:
                verdicts.add('unreadable')
    if names.launcher(call.func).endswith('.<dynamic>'):
        verdicts.add('unreadable')          # getattr(subprocess, <computed>): which launcher runs is not known
    return 'kill' if 'kill' in verdicts else 'unreadable' if 'unreadable' in verdicts else None


def violations(source, filename):
    tree = ast.parse(source)
    names = _Names(tree)
    parent = _parents(tree)
    allowed = _allowed_lines(source)
    launch_ok = _allowed_lines(source, LAUNCH)
    popen_patched = _patches_popen(tree)
    found = [f'{filename}:{line}: star import from a module that can signal' for line in names.star]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith('kill_all'):
            found.append(f'{filename}:{node.lineno}: integer PID cleanup')
            continue
        launch = isinstance(node, ast.Call) and _launch_verdict(node, names, parent)
        if launch:
            # kill as a program needs a signal-owner reason; an argv the guard cannot read needs a launch reason.
            if not set(range(node.lineno, (node.end_lineno or node.lineno) + 1)) & (
                    allowed if launch == 'kill' else launch_ok):
                found.append(f'{filename}:{node.lineno}: runs kill as a program; use held Popen.send_signal'
                             if launch == 'kill' else
                             f'{filename}:{node.lineno}: launches an argv the guard cannot read; '
                             'give its line a `# launch:` reason')
            continue
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            continue                    # the alias being bound, checked at its value
        name = names.resolve(node)
        if name is None:
            continue
        holder = parent.get(node)
        if isinstance(holder, ast.Call) and holder.func is node:
            call = holder
        elif isinstance(holder, ast.Assign) and holder.value is node and all(
                isinstance(t, ast.Name) for t in holder.targets):
            continue                    # an alias; its calls are checked where they happen
        elif isinstance(node, ast.Call) and isinstance(holder, ast.Call) and holder.func is node:
            call = holder
        else:
            if node.lineno not in allowed:
                found.append(f'{filename}:{node.lineno}: {name} used as a value; call it on a held handle')
            continue
        if isinstance(node, ast.Call) and isinstance(holder, ast.Assign):
            continue
        # Signal zero observes existence; it cannot stop a process.
        if len(call.args) > 1 and isinstance(call.args[1], ast.Constant) and call.args[1].value == 0:
            continue
        if set(range(call.lineno, (call.end_lineno or call.lineno) + 1)) & allowed:
            continue
        # A session leader held by a Popen bound in this same scope is allowed for group tests, unless the file
        # patches Popen: then the "held" handle can be a mock whose pid is 1 or -1.
        target = call.args[0] if call.args else None
        if (name == 'os.killpg' and not popen_patched and isinstance(target, ast.Attribute) and target.attr == 'pid'
                and isinstance(target.value, ast.Name)
                and _held_popen(target.value.id, _scope(call, parent), names)):
            continue
        found.append(f'{filename}:{call.lineno}: use held Popen.send_signal, not {name}')
    return found


def test_tests_signal_only_owned_handles():
    locations = []
    for path in sorted(Path(__file__).parent.rglob('*.py')):
        locations.extend(violations(path.read_text(), str(path.relative_to(Path(__file__).parent))))
    assert not locations, '\n' + '\n'.join(locations)


def test_guard_known_negatives():
    for source in ('os.kill(read_pid(path), signal.SIGSTOP)',
                   'pid = int(path.read_text()); os.kill(pid, signal.SIGKILL)',
                   'kill_all(*pids)', 'module.kill_all(pid)',
                   'real_kill = os.kill\nchild.wait()\nreal_kill(child.pid, sig)',
                   "os.killpg(trace['pgid'], signal.SIGKILL)"):
        assert violations(source, 'negative.py'), source
    assert not violations('proc.send_signal(signal.SIGTERM)\nos.kill(pid, 0)', 'positive.py')


MUTANTS = Path(__file__).parent / 'signal_guard_mutants'
# The exact set (CSO NIT 6 on apu #96): a deleted or renamed mutant fails, where `>= 13` let one go unnoticed.
MUTANT_NAMES = {
    'allow_comment_without_reason', 'from_import_kill', 'from_import_killpg_as', 'from_signal_import_pthread_kill',
    'getattr_os', 'getattr_os_dynamic', 'import_os_as', 'killpg_any_pid_attribute', 'killpg_pid_other_scope',
    'killpg_pid_rebound', 'passed_as_value', 'posix_module', 'pthread_kill', 'star_import',
    # CSO NIT 1 on apu #96: a module alias, a module reached through another module, kill as a program
    'module_alias_assign', 'module_via_attribute', 'module_from_other_import_as',
    'argv_kill_list', 'argv_kill_shell', 'argv_pkill_shell_later', 'argv_exec_killall',
    # CSO NIT 2 on apu #96: a held-Popen exemption where Popen itself is patched (a mock pid can be 1 or -1)
    'killpg_pid_popen_patched', 'killpg_pid_popen_setattr',
    # secrev NIT 1 on apu #98: kill as a program through an aliased or imported launcher, an args= keyword, an argv
    # held in a variable (a literal one, and one the guard cannot read) and a shell run as `sh -c`
    'launcher_module_alias', 'launcher_from_import_run', 'launcher_from_os_system', 'launcher_args_keyword',
    'launcher_argv_variable', 'launcher_argv_unreadable', 'launcher_sh_c',
    # ceo on fix/guard-launcher-shapes: a launch marker never stands in for a signal-owner reason
    'launch_marker_on_kill', 'launch_marker_on_kill_program',
    # secrev NITs 1-3 on 98641b9: an argv name bound per scope (a parameter, a for-target and an item store are
    # unreadable), wrappers and shell flags, and a launcher reached by value
    'launcher_argv_param_shadow', 'launcher_argv_for_target', 'launcher_argv_mutated_list',
    'launcher_wrapper_env', 'launcher_wrapper_timeout', 'launcher_sh_ec', 'launcher_bash_lc', 'launcher_sh_c_dashdash',
    'launcher_alias_by_value', 'launcher_getattr',
    # ceo after #100: functools.partial around a sender (caught as a value) and around a launcher, prefilled or not
    'partial_os_kill', 'partial_subprocess_run', 'partial_subprocess_run_later',
    # secrev NITs on #100: a launcher named at run time (getattr with a computed name), and kill as executable=
    'launcher_getattr_dynamic', 'launcher_executable_kill',
    # secrev NITs on #101/#102: a partial rebound in another scope, a partial of a partial, executable= fixed by a
    # partial, and executable= passed through **kwargs
    'partial_rebound_in_scope', 'partial_of_partial', 'partial_executable_keyword', 'launcher_kwargs_executable',
    # secrev NIT on #104: a dict or list changed by a method call after its literal binding
    'kwargs_updated_after_binding', 'argv_appended_after_binding',
}


def test_every_bypass_mutant_fails_the_guard():
    """CSO NIT 4 on apu #95: each file signals a pid it does not hold, through a spelling the guard once missed."""
    mutants = sorted(MUTANTS.glob('*.py.txt'))
    diagnostic_ok = {path.name[:-len('.py.txt')] for path in mutants} == MUTANT_NAMES
    assert diagnostic_ok, 'the mutant files are not exactly MUTANT_NAMES'
    missed = [path.name for path in mutants if not violations(path.read_text(), path.name)]
    assert not missed, f'the guard misses: {missed}'


HELD = '''import os, signal, subprocess
def run():
    proc = subprocess.Popen(['sleep', '60'], start_new_session=True)
    os.killpg(proc.pid, signal.SIGKILL)
def run_with():
    with subprocess.Popen(['sleep', '60'], start_new_session=True) as child:
        os.killpg(child.pid, signal.SIGTERM)
'''
FROM_IMPORTED_POPEN = '''import os, signal
from subprocess import Popen
leader = Popen(['sleep', '60'], start_new_session=True)
os.killpg(leader.pid, signal.SIGKILL)
'''
ALLOWED = '''import os, signal
def cleanup(proc):
    os.killpg(proc.pid, signal.SIGKILL)  # signal-owner: proc is the caller's held, unreaped Popen
'''


def test_the_guard_still_allows_held_handles():
    """Known-negative for the hardening: a held Popen in the same scope, or a reviewed reason, still passes."""
    for source in (HELD, FROM_IMPORTED_POPEN, ALLOWED, 'import os\nos.kill(pid, 0)',
                   'import signal\nsignal.getsignal(getattr(signal, name))'):
        assert not violations(source, 'positive.py'), source


ROOT = Path(__file__).resolve().parent.parent


def _product_files():
    """Every Python file of the repo outside tests/: the apu package and tools (CSO NIT 4 on apu #96)."""
    return sorted(path for top in ('apu', 'tools') for path in (ROOT / top).rglob('*.py'))


def test_product_code_signals_only_owned_handles():
    """The product package is held to the same rule as tests: a held handle, or a reviewed `# signal-owner:` reason."""
    files = _product_files()
    diagnostic_ok = any(path.parts[-2:] == ('apu', 'work.py') for path in files)
    assert diagnostic_ok, 'the product scan found no apu/work.py'
    locations = []
    for path in files:
        locations.extend(violations(path.read_text(), str(path.relative_to(ROOT))))
    assert not locations, '\n' + '\n'.join(locations)


# Every signal-owner reason line in the repo, by file and exact text (CSO NIT 3 on apu #96). A new site, or a changed
# call or reason on a pinned one, fails here until a reviewer adds it. Pinned by text, not line number, so an
# unrelated edit above a site does not fail the guard; a duplicate of a pinned line still counts as new.
SIGNAL_OWNER_SITES = sorted([
    ('tests/macos_killpg_eperm/sitecustomize.py', "return os.kill(-pgid, sig)  # signal-owner: forwards the caller's killpg of its own group when a member lives"),
    ('apu/harness.py', 'os.killpg(proc.pid, sig)  # signal-owner: the harness child\'s own held Popen, checked unreaped just above'),
    ('apu/harness.py', 'os.kill(os.getpid(), signal.SIGTERM)  # signal-owner: this process itself, the trusted supervisor unwinding'),
    ('apu/work.py', 'os.killpg(proc.pid, signal.SIGTERM)  # signal-owner: the supervisor Popen, retained unreaped (WNOWAIT) and checked to lead its own session'),
    ('apu/work.py', 'os.killpg(proc.pid, signal.SIGKILL)  # signal-owner: the supervisor Popen, retained unreaped (WNOWAIT) and checked to lead its own session'),
    ('apu/work.py', 'os.killpg(os.getpgrp(), signal.SIGKILL)  # signal-owner: this supervisor\'s own process group, never a number from outside'),
    ('tests/g032_script_runner.py', "os.killpg(proc.pid, sig)  # signal-owner: run_held_group's own Popen, checked unreaped by the caller"),
    ('tests/integration/g032_crash.py', "os.killpg(proc.pid, signal.SIGKILL)  # signal-owner: launch()'s held shim, unreaped"),
    ('tests/integration/g032_crash.py', "os.killpg(first.pid, signal.SIGKILL)  # signal-owner: core() returns launch()'s held Popen, unreaped"),
    ('tests/integration/g032_crash.py', "os.killpg(preworker.pid, signal.SIGKILL)  # signal-owner: core() returns launch()'s held Popen, unreaped"),
    ('tests/test_fix_harness_group_kill.py', 'os.killpg(apu.pid, signal.SIGHUP)  # signal-owner: this test\'s own real Popen (the file patches Popen only in another test)'),
    ('tests/test_stop_child_exited_supervisor.py', 'os.killpg(proc.pid, signal.SIGKILL)  # signal-owner: the fixture\'s Popen, returncode checked above'),
])

# Every launch-marker line, by file and exact text (ceo on fix/guard-launcher-shapes): a launch whose argv the guard
# cannot read (a parameter, a computed program path). Kept apart from SIGNAL_OWNER_SITES so that list stays the real
# signal sites only; a new launch line fails here until a reviewer adds it.
LAUNCH_SITES = sorted([
    ('tests/test_readme_journey.py', 'return subprocess.run(["/bin/sh", "-c", line], cwd=work, env=env, capture_output=True, text=True,  # launch: one README journey line, checked by journey() to signal nothing'),
    ('tests/test_fix_run_ctrl_c.py', "apu = subprocess.Popen(argv, cwd=ROOT, env=env,  # launch: this interpreter's `apu run`, argv built above"),
    ('tests/test_windows_collect.py', "done = subprocess.run(argv,  # launch: this interpreter's pytest, collect-only, argv built above"),
    ('apu/harness.py', 'proc = subprocess.Popen(cmd, cwd=workdir, stdin=input_file if stdin_text is not None else subprocess.DEVNULL,  # launch: the harness CLI (claude, codex, cursor or ritma) this harness built'),
    ('apu/harness.py', 'proc = subprocess.run([*ritma, "build", str(path), "--base", target], capture_output=True, text=True, timeout=60, env=env)  # launch: the configured ritma binary building its archetype'),
    ('apu/sources.py', 'proc = subprocess.run([gcloud, "auth", "print-access-token"], capture_output=True, text=True, timeout=30, env=env)  # launch: the gcloud binary on PATH printing an access token'),
    ('tests/deadline_start_gate.py', 'os.execvp(sys.argv[2], sys.argv[2:])  # launch: execs the command its own test passes after the startup gate'),
    ('tests/g032_script_runner.py', 'proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, text=True, start_new_session=True)  # launch: runs the g032 script argv its callers in this module build'),
    ('tests/integration/g032_ambiguous.py', "replacement=subprocess.run(worker.args,cwd=APU_ROOT,env={**os.environ,'PYTHONPATH':str(APU_ROOT),'PATH':str(bins)+os.pathsep+os.environ.get('PATH',''),'APU_HOME':str(root/'home'),'TMPDIR':str(root)},capture_output=True,text=True,timeout=30)  # launch: reruns the apu worker argv this scenario launched above"),
    ('tests/integration/g032_ambiguous.py', 'server=subprocess.Popen(server.args,cwd=queue,env=env,stdout=server_log,stderr=subprocess.STDOUT)  # launch: restarts the apu server argv this scenario launched above'),
    ('tests/integration/g032_fanout_race.py', 'process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT)  # launch: the apu commands this scenario builds for launch()'),
    ('tests/integration/g032_installed_joint.py', 'process = subprocess.Popen(argv, cwd=root, env={**env, **(extra or {})},  # launch: the apu commands this scenario builds for launch()'),
    ('tests/integration/g032_installed_joint.py', "subprocess.run([str(python), '-m', 'pip', 'install', str(source)], check=True, stdout=sys.stderr)  # launch: the installed venv's Python running pip"),
    ('tests/integration/g032_installed_joint.py', "subprocess.run([str(python), str(Path(__file__).resolve()),  # launch: the installed venv's Python rerunning this script"),
    ('tests/integration/g032_lifeline.py', 'child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)  # launch: the child argv the g032 runner hands this shim'),
    ('tests/integration/g032_real_model.py', 'proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.DEVNULL)  # launch: the apu commands this scenario builds for launch()'),
    ('tests/integration/g032_rolling.py', 'proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT)  # launch: the apu commands this scenario builds for launch()'),
    ('tests/test_encoding.py', 'result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,  # launch: this interpreter running apu (sys.executable -m apu)'),
    ('tests/test_fix_harness_group.py', 'proc = subprocess.Popen(command, cwd=ROOT,  # launch: this interpreter running apu or its cleanup driver'),
    ('tests/test_upgrade_backup_docs.py', 'again = subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True)  # launch: sh runs the backup command quoted from the docs'),
    ('tests/test_upgrade_backup_docs.py', 'result = subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True)  # launch: sh runs the backup command quoted from the docs'),
    ('tests/test_upgrade_backup_docs.py', 'result = subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True)  # launch: sh runs the backup command quoted from the docs'),
    ('tests/test_upgrade_backup_docs.py', 'result = subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True)  # launch: sh runs the backup command quoted from the docs'),
    ('tests/test_upgrade_backup_docs.py', 'self.assertNotEqual(subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True).returncode, 0)  # launch: sh runs the backup command quoted from the docs'),
    ('tests/test_upgrade_backup_docs.py', 'self.assertNotEqual(subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True).returncode, 0)  # launch: sh runs the backup command quoted from the docs'),
    ('tests/integration/g032_joint.py', 'process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT)  # launch: the apu commands this scenario builds for launch()'),
    ('tests/integration/g032_joint.py', 'result = subprocess.run(argv, capture_output=True, text=True, **kwargs)  # launch: the apu and git commands this scenario passes to command()'),
    ('tests/test_deadline_wait_models.py', 'return original_popen(args, *a, **kw)  # launch: the real Popen, passing through the argv apu itself launches'),
    ('tests/test_fix_harness_group_kill.py', 'proc = real_popen(*args, **kwargs)  # launch: the real Popen, passing through the argv apu itself launches'),
    ('tests/test_fix_harness_group_record.py', 'proc = real_popen(*args, **kwargs)  # launch: the real Popen, passing through the argv apu itself launches'),
    ('apu/cache.py', 'return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, **kw)  # launch: git; callers in apu.cache and apu.run pass only cwd and timeout'),
    ('tests/test_ritma.py', 'done = subprocess.run([str(tmp_path / "bin" / "claude"), "-p"], input="hi", text=True, capture_output=True, timeout=60)  # launch: the fake claude the claude_calls fixture wrote, run once without --system-prompt-file'),
    ('tests/test_store_readers.py', "done = subprocess.run([sys.executable, '-c', PROBE, str(root), mode],  # launch: owned Python reader probe"),
])


def _marked_lines(marker):
    found = []
    for path in _product_files() + sorted((ROOT / 'tests').rglob('*.py')):
        lines = path.read_text().splitlines()
        for number in sorted(_allowed_lines(path.read_text(), marker)):
            found.append((str(path.relative_to(ROOT)), lines[number - 1].strip()))
    return sorted(found)


def test_signal_owner_sites_are_pinned():
    found = _marked_lines(ALLOW)
    diagnostic_ok = found == SIGNAL_OWNER_SITES
    unpinned = sorted(set(found) - set(SIGNAL_OWNER_SITES))
    stale = sorted(set(SIGNAL_OWNER_SITES) - set(found))
    assert diagnostic_ok, f'signal-owner sites not reviewed: {unpinned}; pinned but gone: {stale}'


def test_launch_sites_are_pinned():
    found = _marked_lines(LAUNCH)
    diagnostic_ok = found == LAUNCH_SITES
    unpinned = sorted(set(found) - set(LAUNCH_SITES))
    stale = sorted(set(LAUNCH_SITES) - set(found))
    assert diagnostic_ok, f'launch sites not reviewed: {unpinned}; pinned but gone: {stale}'


def test_a_held_popen_is_not_exempt_where_popen_is_patched():
    """CSO NIT 2 on apu #96: under a patched Popen, proc.pid is a mock (MagicMock.__index__ is 1, so killpg(1)
    or kill(-1)); the structural exemption is refused there and only a `# signal-owner:` reason passes."""
    for patch_line in ("    with mock.patch('subprocess.Popen'):\n",
                       "    with mock.patch.object(subprocess, 'Popen'):\n",
                       "    monkeypatch.setattr(subprocess, 'Popen', fake)\n    if True:\n",
                       "    subprocess.Popen = fake\n    if True:\n"):
        source = ('import os, signal, subprocess\nfrom unittest import mock\ndef test_stop(monkeypatch, fake):\n'
                  + patch_line + "        proc = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
                  "        os.killpg(proc.pid, signal.SIGKILL)\n")
        assert violations(source, 'patched.py'), patch_line
        assert not violations(source.replace('SIGKILL)\n', 'SIGKILL)  # signal-owner: a real child here\n'),
                              'patched.py'), patch_line
    # Known-negative: patching something else leaves a held Popen exempt.
    assert not violations(HELD + "def other(monkeypatch):\n    monkeypatch.setattr(os, 'getcwd', str)\n", 'held.py')


def test_kill_as_a_program_is_a_signal():
    """CSO NIT 1 on apu #96: kill/pkill/killall run as a program signal a pid the test does not hold."""
    for source in ("import subprocess\nsubprocess.run(['kill', '-9', pid])",
                   "import subprocess\nsubprocess.Popen(('/bin/kill', pid))",
                   "import os\nos.system(f'kill -TERM {pid}')",
                   "import os\nos.popen('true && pkill -f worker')",
                   "import subprocess\nsubprocess.call('killall python3', shell=True)",
                   "import os\nos.spawnlp(os.P_WAIT, 'kill', 'kill', pid)",
                   "import os\nos.execv('/usr/bin/pkill', ['pkill', 'x'])"):
        assert violations(source, 'argv.py'), source
    # Known-negatives: a program or word that only contains "kill", and a setattr naming os.kill as a patch target.
    for source in ("import subprocess\nsubprocess.run(['skill-check', 'kill'])",
                   "import subprocess\nsubprocess.run(['echo', 'kill -9 1'])",
                   "import os\nos.system('echo killed')",
                   "def t(monkeypatch, module):\n    monkeypatch.setattr(module.os, 'kill', print)",
                   # secrev NIT 1 on apu #98: readable launches that are not kill pass, so the new rules do not
                   # refuse by default
                   "import subprocess as sp, sys\nsp.run([sys.executable, '-c', 'pass'])",
                   "from subprocess import run\nrun(args=['echo', 'kill'])",
                   "import subprocess\ncmd = ['git', 'status']\nsubprocess.run(cmd)",
                   "import subprocess, sys\npython = sys.executable\nsubprocess.run([str(python), '-V'])",
                   "import subprocess\nsubprocess.run(['sh', '-c', 'echo killed'])",
                   "def run(spec, prompt):\n    return spec\nrun(make_spec(), 'hi')",
                   # secrev NITs 1-3 on 98641b9: wrappers, shell flags and scoped names that are readable and not kill
                   "import subprocess\nsubprocess.run(['env', 'LC_ALL=C', 'git', 'status'])",
                   "import subprocess\nsubprocess.run(['timeout', '5', 'python3', '-V'])",
                   "import subprocess\nsubprocess.run(['nice', '-n', '10', 'make'])",
                   "import subprocess\nsubprocess.run(['sh', '-ec', 'echo ok'])",
                   "import subprocess\nsubprocess.run(['bash', '-lc', '--', 'echo killed'])",
                   "import subprocess\ndef a(cmd):\n    return cmd\ndef b():\n    cmd = ['git', 'status']\n    subprocess.run(cmd)",
                   "import subprocess\nr = subprocess.run\nr(['git', 'status'])",
                   "import functools, subprocess\nrun = functools.partial(subprocess.run, check=True)\nrun(['git', 'status'])",
                   "import subprocess, sys\nsubprocess.run(['python3', '-V'], executable=sys.executable)",
                   "import subprocess\nsubprocess.run(['x', '-V'], executable='/usr/bin/python3')",
                   "import functools, subprocess\nfirst = functools.partial(subprocess.run, ['git'])\nsecond = functools.partial(first, check=True)\nsecond()",
                   "import subprocess\nsubprocess.run(['git', 'status'], **{'check': True})"):
        assert not violations(source, 'argv.py'), source
    # The same shapes with an argv the guard cannot read are refused until the line gives a reason.
    reason = '  # launch: a test'
    for call in ("import subprocess\ndef go(argv):\n    subprocess.run(argv)",
                 "import subprocess\nsubprocess.run(['sh', '-c', script])"):
        assert violations(call, 'argv.py'), call
        assert not violations(call + reason, 'argv.py'), call
