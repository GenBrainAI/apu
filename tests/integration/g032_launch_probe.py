"""Exercise a compiled g032 launch function with a harmless local command.

The installed-joint and real-model scripts require external acceptance setup.
This probe covers only their launch boundary, using the original code object
(filename and lines intact), never their model/network/install workflows.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types


def launch_code(code):
    for child in code.co_consts:
        if isinstance(child, types.CodeType):
            if child.co_name == 'launch':
                yield child
            else:
                yield from launch_code(child)


def cell(value):
    return (lambda: value).__closure__[0]


def main():
    name = sys.argv[1]
    if name not in ('g032_installed_joint.py', 'g032_real_model.py', 'g032_joint.py'):
        raise ValueError('unsupported launch probe')
    source = Path(__file__).with_name(name)
    code, = launch_code(compile(source.read_text(), str(source), 'exec'))
    with tempfile.TemporaryDirectory(prefix='g032-launch-') as directory:
        root, processes, streams = Path(directory), [], []
        values = {'root': root, 'processes': processes, 'streams': streams,
                  'logs': streams, 'env': dict(os.environ)}
        launch = types.FunctionType(code, {'subprocess': subprocess},
                                    closure=tuple(cell(values[k]) for k in code.co_freevars))
        argv = [sys.executable, '-c', 'pass']
        try:
            if name == 'g032_installed_joint.py':
                proc, _ = launch(argv, 'probe', None)
            else:
                proc, _ = launch(argv, root, values['env'], 'probe')
            if proc.wait(timeout=30) != 0:
                raise RuntimeError('probe child failed')
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=30)
            for stream in streams:
                stream.close()


if __name__ == '__main__':
    main()
