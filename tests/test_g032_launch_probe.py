"""Launch-boundary coverage only; no model, network or installation acceptance."""
import sys

import pytest

from g032_script_runner import INTEGRATION, run_held_group


@pytest.mark.parametrize('script', ['g032_installed_joint.py', 'g032_real_model.py'])
def test_external_acceptance_script_launch(script):
    code, _ = run_held_group([sys.executable, str(INTEGRATION / 'g032_launch_probe.py'), script],
                             cwd=INTEGRATION, timeout=60)
    assert code == 0, 'launch probe failed'
