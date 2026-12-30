"""J13: a pip-only user gets the editor and no-edit Ritma manifests the README tells them to use.

The README points at the editor harness (editor.yaml, and no-edit.yaml, the same manifest without the edit
tools). Before this fix they lived only in the repo's examples/, so `pip install apu` did not ship them.
This builds the wheel offline (as test_seat_wheel does), checks the zip holds both manifests, installs the
wheel into a temp dir and runs `apu examples` from the installed copy: it must print a directory that holds
them. Control: the zip check rejects a wheel with editor.yaml removed.
"""
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = {'apu/examples/harness/editor.yaml', 'apu/examples/harness/no-edit.yaml'}


def check_wheel(path):
    with zipfile.ZipFile(path) as wheel:
        missing = MANIFESTS - set(wheel.namelist())
    if missing:
        raise ValueError('wheel lacks example manifests: ' + ', '.join(sorted(missing)))


class ShippedEditorManifests(unittest.TestCase):
    def test_installed_wheel_ships_the_manifests_and_apu_examples_finds_them(self):
        if importlib.util.find_spec('setuptools') is None:
            self.skipTest('offline wheel build requires setuptools; install setuptools in the test venv')
        with tempfile.TemporaryDirectory(prefix='apu-examples-wheel-') as directory:
            tmp = Path(directory)
            src = tmp / 'source'
            src.mkdir()
            for name in ('pyproject.toml', 'README.md'):
                shutil.copy2(ROOT / name, src / name)
            shutil.copytree(ROOT / 'apu', src / 'apu', ignore=shutil.ignore_patterns('__pycache__'))
            out = tmp / 'wheel'
            build = subprocess.run([sys.executable, '-m', 'pip', 'wheel', '--no-deps', '--no-build-isolation',
                                    '--no-index', '--disable-pip-version-check', '--wheel-dir', str(out), str(src)],
                                   capture_output=True, text=True, timeout=120)
            self.assertEqual(build.returncode, 0, 'offline wheel build failed')
            wheels = list(out.glob('apu-*.whl'))
            self.assertEqual(len(wheels), 1)
            check_wheel(wheels[0])

            site = tmp / 'site'
            install = subprocess.run([sys.executable, '-m', 'pip', 'install', '--no-deps', '--no-index',
                                      '--disable-pip-version-check', '--target', str(site), str(wheels[0])],
                                     capture_output=True, text=True, timeout=120)
            self.assertEqual(install.returncode, 0, 'installing the wheel into a temp dir failed')
            # The installed copy first on sys.path, run from a dir without a checkout: never the repo's apu.
            code = (f'import sys; sys.path.insert(0, {str(site)!r}); import apu.cli as c; '
                    f'assert c.__file__.startswith({str(site)!r}), "not the installed apu"; '
                    "sys.exit(c.main(['examples']))")
            shown = subprocess.run([sys.executable, '-c', code], cwd=tmp, capture_output=True, text=True, timeout=60)
            self.assertEqual(shown.returncode, 0, 'apu examples failed on the installed wheel')
            printed = Path(shown.stdout.strip())
            self.assertTrue(printed.resolve().is_relative_to(site.resolve()), 'apu examples does not point into the installed package')
            for name in ('editor.yaml', 'no-edit.yaml'):
                self.assertTrue((printed / name).is_file(), f'{name} is not in the printed directory')

    def test_control_a_wheel_without_editor_yaml_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix='apu-examples-broken-') as directory:
            broken = Path(directory) / 'broken.whl'
            with zipfile.ZipFile(broken, 'w') as wheel:
                wheel.writestr('apu/examples/harness/no-edit.yaml', '')
            with self.assertRaisesRegex(ValueError, 'editor.yaml'):
                check_wheel(broken)
