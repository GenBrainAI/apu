"""The joint-run fixture environment check must allow macOS's __CF_USER_TEXT_ENCODING and nothing else.

macOS adds __CF_USER_TEXT_ENCODING to every process. Before this fix the check treated it as a leaked
session variable and the documented joint run failed on every Mac. Other names must still be refused.
"""
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "integration" / "g032_installed_joint.py"


def load():
    spec = importlib.util.spec_from_file_location("g032_installed_joint", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_macos_cf_user_text_encoding_is_allowed_in_fixture_env():
    script = load()
    assert script.leaked_names(["PATH", "HOME", "LANG", "__CF_USER_TEXT_ENCODING"]) == []


def test_other_session_variables_are_still_refused():
    script = load()
    assert script.leaked_names(["PATH", "__CF_USER_TEXT_ENCODING", "SESSION_CANARY"]) == ["SESSION_CANARY"]
    assert script.leaked_names(["PATH", "__CF_USER_TEXT_ENCODING_EXTRA"]) == ["__CF_USER_TEXT_ENCODING_EXTRA"]
