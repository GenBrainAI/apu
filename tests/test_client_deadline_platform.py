"""Inert import/collection projection for platforms lacking POSIX signal APIs."""
import ast
import builtins
from pathlib import Path
from types import SimpleNamespace

import pytest


def projected(source, *, helper=False):
    original = builtins.__import__
    def importing(name, *args, **kwargs):
        if name == 'sys': return SimpleNamespace(platform='win32')
        if name == 'signal': return SimpleNamespace()
        if helper and name == 'os': return SimpleNamespace(environ={})
        return original(name, *args, **kwargs)
    namespace = {'__builtins__': {**vars(builtins), '__import__': importing}}
    exec(compile(source, 'client-platform-probe', 'exec'), namespace)
    return namespace


def model_execution(source):
    module = projected(source)
    mark = module.get('pytestmark')
    if mark is not None and mark.name == 'skipif' and mark.args[0]:
        return 'skipped'
    # Execute the actual nested process model, not a real client or OS API.
    # This isolates Windows's missing attribute from PATH and loader differences.
    tree = ast.parse(source)
    process = next(node for node in ast.walk(tree)
                   if isinstance(node, ast.ClassDef) and node.name == 'Process')
    module.update(state={'dead': True}, Output=lambda: None)
    exec(compile(ast.Module(body=[process], type_ignores=[]), 'process-model', 'exec'), module)
    module['Process']().wait()
    return 'executed'


def test_client_models_skip_without_sigkill():
    source = Path(__file__).with_name('test_client_deadline_readiness.py').read_text()
    assert model_execution(source) == 'skipped'
    unmarked = '\n'.join(line for line in source.splitlines() if not line.startswith('pytestmark ='))
    with pytest.raises(AttributeError, match='SIGKILL'):
        model_execution(unmarked)


def test_fixture_import_does_not_require_posix_signal_apis():
    source = Path(__file__).with_name('client_deadline_fixture.py').read_text()
    module = projected(source, helper=True)
    assert 'Scene' in module
    assert not any(name.startswith('test_') for name in module), 'fixture helper is not a collected test module'
