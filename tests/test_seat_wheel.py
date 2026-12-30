"""U7a: test the built artifact, independently of checkout imports. No network/image writes."""
import configparser
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {'apu/cli.py', 'apu/run.py', 'apu/cloud/__init__.py',
            'apu/cloud/place.py', 'apu/cloud/fakecloud.py'}


def check_wheel(path):
    with zipfile.ZipFile(path) as wheel:
        missing = REQUIRED - set(wheel.namelist())
        if missing:
            raise ValueError('missing seat modules: ' + ', '.join(sorted(missing)))
        entries = [n for n in wheel.namelist() if n.endswith('.dist-info/entry_points.txt')]
        if len(entries) != 1:
            raise ValueError('missing or ambiguous entry points')
        config = configparser.ConfigParser()
        config.read_string(wheel.read(entries[0]).decode())
        if config.get('console_scripts', 'apu', fallback='') != 'apu.cli:main':
            raise ValueError('missing apu console entry point')


class SeatWheel(unittest.TestCase):
    def test_built_wheel_and_missing_module_control(self):
        # Offline/no-build-isolation uses the caller's build backend (3.12+ venvs omit it).
        if importlib.util.find_spec('setuptools') is None:
            self.skipTest('offline wheel build requires setuptools; install setuptools in the test venv')
        with tempfile.TemporaryDirectory(prefix='apu-wheel-check-') as directory:
            tmp = Path(directory)
            src = tmp / 'source'
            src.mkdir()
            for name in ('pyproject.toml', 'README.md'):
                shutil.copy2(ROOT / name, src / name)
            shutil.copytree(ROOT / 'apu', src / 'apu', ignore=shutil.ignore_patterns('__pycache__'))
            out = tmp / 'wheel'
            result = subprocess.run([sys.executable, '-m', 'pip', 'wheel', '--no-deps',
                '--no-build-isolation', '--no-index', '--disable-pip-version-check',
                '--wheel-dir', str(out), str(src)], capture_output=True, text=True, timeout=60)
            diagnostic_ok = bool((result.returncode) == (0))
            self.assertTrue(diagnostic_ok, 'offline wheel build failed')
            wheels = list(out.glob('apu-*.whl'))
            self.assertEqual(len(wheels), 1)
            check_wheel(wheels[0])
            broken = tmp / 'missing-cloud.whl'
            with zipfile.ZipFile(wheels[0]) as original, zipfile.ZipFile(broken, 'w') as mutant:
                for name in original.namelist():
                    if name != 'apu/cloud/place.py':
                        mutant.writestr(name, original.read(name))
            with self.assertRaisesRegex(ValueError, 'apu/cloud/place.py'):
                check_wheel(broken)


class WheelPrerequisites(unittest.TestCase):
    def test_missing_setuptools_skips_before_build(self):
        real_find_spec = importlib.util.find_spec
        def without_setuptools(name, *args, **kwargs):
            return None if name == 'setuptools' else real_find_spec(name, *args, **kwargs)
        with patch.object(importlib.util, 'find_spec', side_effect=without_setuptools), \
                patch.object(subprocess, 'run') as build:
            with self.assertRaisesRegex(unittest.SkipTest, 'setuptools'):
                SeatWheel().test_built_wheel_and_missing_module_control()
            build.assert_not_called()

    def test_missing_module_is_rejected_without_build_dependencies(self):
        # This control must run even when the real build test skips.
        with tempfile.TemporaryDirectory(prefix='apu-broken-wheel-') as directory:
            broken = Path(directory) / 'broken.whl'
            with zipfile.ZipFile(broken, 'w') as wheel:
                for name in REQUIRED - {'apu/cloud/place.py'}:
                    wheel.writestr(name, '')
                wheel.writestr('apu-0.1.dist-info/entry_points.txt',
                               '[console_scripts]\napu = apu.cli:main\n')
            with self.assertRaisesRegex(ValueError, 'apu/cloud/place.py'):
                check_wheel(broken)

    def test_failed_build_reports_fixed_reason_without_backend_output(self):
        marker = 'synthetic-build-output-must-not-escape'
        failed = subprocess.CompletedProcess([], 1, stdout=marker, stderr=marker)
        result = unittest.TestResult()
        with patch.object(importlib.util, 'find_spec', return_value=object()), \
                patch.object(subprocess, 'run', return_value=failed):
            SeatWheel('test_built_wheel_and_missing_module_control').run(result)
        self.assertEqual(len(result.failures), 1, 'failed build must fail')
        self.assertEqual(len(result.errors), 0, 'build must report an assertion failure')
        self.assertEqual(len(result.skipped), 0, 'backend present: build failure must not skip')
        exposed = marker in result.failures[0][1]
        self.assertFalse(exposed, 'build output leaked into failure text')
