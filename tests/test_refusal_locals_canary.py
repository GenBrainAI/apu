"""apu #142 r3: CSO-CHANGES 4824a4fc..aac531cb, B1-B6. Each refusal path keeps the rejected
value out of every frame local, chained exception and value attribute (tests/locals_canary.py).

One test per BLOCKING finding (parametrized where the finding names several paths), each
beside a control that passes on both trees. Only synthetic values enter these probes.
"""
from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from locals_canary import leaks, refusal_of

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX stubs")

CANARY = "synthetic-locals-canary-142r3"
FIXTURES = Path(__file__).parent / "fixtures" / "ritma"


def base_config(target: str) -> dict:
    if target == "claude-code":
        from ritma_fixture import CONFIG
        return json.loads(json.dumps(CONFIG))
    return json.loads((FIXTURES / f"0990609-{target}.json").read_text())


def build_output(target: str, **fields) -> str:
    return json.dumps({**base_config(target), **fields})


def fake_build(monkeypatch, returncode: int, stdout: str, stderr: str = "") -> None:
    """`ritma build` replaced in-process: the fake's own frame has returned before any refusal."""
    monkeypatch.setattr("shutil.which", lambda name: "/fake/ritma")
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, returncode, stdout, stderr))


def prepare(target: str, tmp_path: Path):
    from apu.harness import RitmaHarness
    harness = RitmaHarness()
    harness.prepare({"harness": {"manifest": "fake.yaml", "target": target}}, tmp_path)
    return harness


def script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n")
    path.chmod(0o755)
    return path


# --- the instrument ---------------------------------------------------------------------------

def _unsafe_refusal():
    held = CANARY
    raise ValueError("field-only refusal")


def test_scanner_finds_a_held_local_and_a_suppressed_context():
    """Known-negative for the instrument: both unsafe shapes are found, a clean one is not."""
    with pytest.raises(ValueError) as held_local:
        _unsafe_refusal()
    with pytest.raises(ValueError) as suppressed:
        try:
            raise UnicodeDecodeError("utf-8", CANARY.encode(), 0, 1, "invalid")
        except UnicodeDecodeError:
            raise ValueError("replacement") from None
    with pytest.raises(ValueError) as clean:
        raise ValueError("field-only refusal")
    found = bool(leaks(held_local.value, CANARY) and leaks(suppressed.value, CANARY))
    assert found, "scanner missed a held local or a suppressed context"
    assert leaks(clean.value, CANARY) == [], "scanner flagged a clean refusal"


# --- B1: the environment preflight -------------------------------------------------------------

class EncodeRefuses(str):
    def encode(self, *args, **kwargs):
        raise RuntimeError("encode refused")


class ContainsInterrupts(str):
    """Interrupts the preflight mid-loop: its NUL check calls __contains__ after earlier args were read."""
    calls: list[str] = []

    def __contains__(self, item):
        ContainsInterrupts.calls.append(item)
        raise KeyboardInterrupt


@pytest.mark.parametrize("case", ["interrupt", "str_subclass"])
def test_b1_environment_preflight_keeps_entries_out_of_locals(monkeypatch, case):
    from apu.harness import ChildEnv, ChildStart
    args = ["true"]
    if case == "interrupt":
        # The interrupt fires inside the args loop (after a canary arg was read), with the
        # loop locals and the environment live in the preflight frame.
        ContainsInterrupts.calls.clear()
        args = ["true", CANARY, ContainsInterrupts(CANARY)]
        env = ChildEnv({CANARY + "_KEY": CANARY})
    else:
        env = ChildEnv({"SUBCLASS": EncodeRefuses(CANARY)})
    held = [env]
    del env   # the start below holds the only reference

    def start():
        with ChildStart(held_args.pop(), held.pop()):
            raise LookupError("start body reached")
    held_args = [args]
    del args
    refusal = refusal_of(start)
    places = leaks(refusal, CANARY)
    assert places == [], "a preflight failure rendered an environment entry"
    if case == "interrupt":
        mid_loop = bool(ContainsInterrupts.calls == ["\0"])
        assert mid_loop, "the interrupt did not fire inside the preflight loop"
        kept = bool(type(refusal) is KeyboardInterrupt)
        assert kept, "the interruption type was not preserved"
    else:
        allowed = bool(type(refusal) is LookupError or "child environment" in str(refusal))
        assert allowed, "a str subclass changed the preflight outcome"


def test_b1_control_clean_environment_reaches_the_body():
    from apu.harness import ChildEnv, ChildStart
    with pytest.raises(LookupError):
        with ChildStart(["true"], ChildEnv({"PLAIN": "fake"})):
            raise LookupError("start body reached")


# --- B2: direct Codex and Cursor validation and dispatch ----------------------------------------

@pytest.mark.parametrize("target,entry", [("codex", "check"), ("cursor", "check"),
                                          ("codex", "dispatch"), ("cursor", "dispatch")])
def test_b2_codex_cursor_validation_keeps_the_model_out_of_locals(target, entry):
    from apu.harness import HarnessError
    from apu import ritma_targets
    # A partial adds no Python frame: a lambda here would hold the config in the test's own frame.
    call = {"check": {"codex": ritma_targets.check_codex, "cursor": ritma_targets.check_cursor}[target],
            "dispatch": functools.partial(ritma_targets.target_harness, target)}[entry]
    refusal = refusal_of(lambda: call(json.loads(build_output(target, model=[CANARY]))))
    refused = bool(isinstance(refusal, HarnessError))
    assert refused, "the malformed model was not refused with a HarnessError"
    places = leaks(refusal, CANARY)
    assert places == [], "a codex/cursor validation frame rendered the rejected model"
    named = bool(f"ritma {target} config model" in str(refusal))
    assert named, "the refusal does not name the model field"


@pytest.mark.parametrize("target", ["codex", "cursor"])
def test_b2_control_valid_config_passes_validation(target):
    from apu import ritma_targets
    ritma_targets.target_harness(target, base_config(target))


# --- B3: Ritma build refusals ------------------------------------------------------------------

B3_CASES = {
    "nonzero_exit": dict(returncode=3, stdout=json.dumps({"echo": CANARY}), stderr="manifest: synthetic refusal"),
    "invalid_json": dict(returncode=0, stdout="not json " + CANARY),
    "wrong_header": dict(returncode=0, stdout=build_output("claude-code", ritma=2, model=[CANARY])),
    "late_field": dict(returncode=0, stdout=build_output("claude-code", limits={"max_seconds": CANARY})),
    "late_field_codex": dict(returncode=0, stdout=build_output("codex", sandbox_mode=CANARY), target="codex"),
}


@pytest.mark.parametrize("case", sorted(B3_CASES))
def test_b3_ritma_build_refusals_keep_raw_build_out_of_locals(tmp_path, monkeypatch, case):
    from apu.harness import HarnessError
    fields = dict(B3_CASES[case])
    target = fields.pop("target", "claude-code")
    fake_build(monkeypatch, **fields)
    refusal = refusal_of(lambda: prepare(target, tmp_path))
    refused = bool(isinstance(refusal, HarnessError))
    assert refused, "the build was not refused with a HarnessError"
    places = leaks(refusal, CANARY)
    assert places == [], "a ritma build refusal rendered raw build data"
    if case == "nonzero_exit":
        forwarded = bool(str(refusal) == "harness.manifest: manifest: synthetic refusal")
        assert forwarded, "ritma's own refusal line was not forwarded"


def test_b3_control_valid_build_prepares(tmp_path, monkeypatch):
    fake_build(monkeypatch, 0, build_output("claude-code"))
    harness = prepare("claude-code", tmp_path)
    assert harness.config["model"] == "claude-haiku-4-5"


def test_b3_failed_reprepare_keeps_no_earlier_config(tmp_path, monkeypatch):
    from apu.harness import HarnessError
    fake_build(monkeypatch, 0, build_output("claude-code"))
    harness = prepare("claude-code", tmp_path)
    fake_build(monkeypatch, 0, "not json")
    with pytest.raises(HarnessError):
        harness.prepare({"harness": {"manifest": "fake.yaml"}}, tmp_path)
    cleared = bool(harness.config == {} and harness.delegate is None)
    assert cleared, "a failed prepare kept the earlier build"


@pytest.mark.parametrize("case", ["manifest_path", "command_missing"])
def test_b3_ritma_start_refusal_names_its_real_cause(tmp_path, monkeypatch, case):
    """peer NIT-2 (r3): a path preflight refusal must not send the user to APU_RITMA."""
    from apu.harness import HarnessError, RitmaHarness
    fake_build(monkeypatch, 0, build_output("claude-code"))
    manifest = "fake.yaml"
    if case == "manifest_path":
        manifest = "fake\0" + CANARY + ".yaml"
    else:
        def missing(args, **kw):
            raise FileNotFoundError(2, "synthetic missing binary")
        monkeypatch.setattr(subprocess, "run", missing)
    held = [manifest]   # popped by the call: the test's own frame must not hold the manifest path
    del manifest
    refusal = refusal_of(lambda: RitmaHarness().prepare({"harness": {"manifest": held.pop()}}, tmp_path))
    refused = bool(isinstance(refusal, HarnessError))
    assert refused, "the start was not refused with a HarnessError"
    assert leaks(refusal, CANARY) == [], "the start refusal rendered the manifest path"
    text = str(refusal)
    if case == "manifest_path":
        named = bool("the manifest path cannot be used to start ritma (ValueError)" in text and "APU_RITMA" not in text)
        assert named, "a manifest path refusal did not name the manifest path"
    else:
        named = bool("could not start (FileNotFoundError); check APU_RITMA" in text)
        assert named, "a missing ritma binary no longer points at APU_RITMA"


# --- B4: a model the child start would refuse is refused at prepare -----------------------------

@pytest.mark.parametrize("target", ["claude-code", "codex", "cursor"])
@pytest.mark.parametrize("model", ["fake-model\0" + CANARY, "fake-model\ud800" + CANARY])
def test_b4_unstartable_model_refused_at_prepare_field_only(tmp_path, monkeypatch, target, model):
    from apu.harness import HarnessError
    fake_build(monkeypatch, 0, build_output(target, model=model))
    refusal = refusal_of(lambda: prepare(target, tmp_path))
    refused = bool(isinstance(refusal, HarnessError))
    assert refused, "the unstartable model was not refused at prepare"
    places = leaks(refusal, CANARY)
    assert places == [], "the model refusal rendered the model"
    named = bool(f"ritma {target} config model" in str(refusal))
    assert named, "the refusal does not name the model field"


@pytest.mark.parametrize("target", ["claude-code", "codex", "cursor"])
def test_b4_control_plain_model_prepares(tmp_path, monkeypatch, target):
    fake_build(monkeypatch, 0, build_output(target, model="fake-model-é"))
    prepare(target, tmp_path)


# --- B5: the APU_RITMA override ---------------------------------------------------------------

@pytest.mark.parametrize("case", ["quoting", "missing", "launch"])
def test_b5_apu_ritma_failures_name_only_the_variable(tmp_path, monkeypatch, case):
    from apu.harness import HarnessError
    if case == "quoting":
        monkeypatch.setenv("APU_RITMA", "'" + CANARY)
    elif case == "missing":
        monkeypatch.setenv("APU_RITMA", "/nonexistent/" + CANARY)
    else:
        bad = tmp_path / "ritma-not-an-executable"
        bad.write_bytes(b"\x00\x01 not an executable format\n")
        bad.chmod(0o755)
        monkeypatch.setenv("APU_RITMA", f"{bad} {CANARY}")
    refusal = refusal_of(lambda: prepare("claude-code", tmp_path))
    refused = bool(isinstance(refusal, HarnessError))
    assert refused, "the APU_RITMA failure was not refused with a HarnessError"
    places = leaks(refusal, CANARY)
    assert places == [], "an APU_RITMA failure rendered the variable's value"
    named = bool("APU_RITMA" in str(refusal))
    assert named, "the refusal does not name APU_RITMA"
    if case == "missing":
        kept = bool("is not on PATH (install ritma, or set APU_RITMA)" in str(refusal))
        assert kept, "the missing-executable advice changed"


def test_b5_control_unset_override_names_ritma(tmp_path, monkeypatch):
    from apu.harness import HarnessError
    monkeypatch.delenv("APU_RITMA", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(HarnessError, match=r"`ritma` is not on PATH \(install ritma, or set APU_RITMA\)"):
        prepare("claude-code", tmp_path)


# --- B6: undecodable child output is an output failure, not an environment one ---------------------

UNDECODABLE = f"import sys; sys.stdout.buffer.write(b'\\xff\\xfe' + {CANARY!r}.encode()); sys.stdout.flush()"


def test_b6_ritma_undecodable_output_reported_as_output(tmp_path, monkeypatch):
    from apu.harness import HarnessError
    monkeypatch.setenv("APU_RITMA", str(script(tmp_path / "ritma", UNDECODABLE)))
    refusal = refusal_of(lambda: prepare("claude-code", tmp_path))
    refused = bool(isinstance(refusal, HarnessError))
    assert refused, "undecodable ritma output was not refused with a HarnessError"
    places = leaks(refusal, CANARY)
    assert places == [], "undecodable ritma output stayed in the exception chain"
    text = str(refusal)
    reported = bool("child environment" not in text and "not text" in text)
    assert reported, "undecodable ritma output was not reported as an output failure"


@pytest.fixture
def gcloud_only(tmp_path, monkeypatch):
    """ambient_token with no google-auth and no anonymous switch: only the fake gcloud answers."""
    monkeypatch.setitem(sys.modules, "google.auth", None)
    monkeypatch.delenv("APU_GCS_ANONYMOUS", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    return tmp_path


def test_b6_gcloud_undecodable_output_reported_as_output(gcloud_only, monkeypatch, capsys):
    from apu import sources
    script(gcloud_only / "gcloud", UNDECODABLE)
    answers = []
    refusal = refusal_of(lambda: answers.append(sources.ambient_token()))
    escaped = bool(refusal is None)
    assert escaped, "undecodable gcloud output escaped as an exception"
    answer = answers[0]
    anonymous = bool(answer == (None, "anonymous"))
    assert anonymous, "undecodable gcloud output must fall back to anonymous"
    notice = capsys.readouterr().err
    reported = bool("gcloud auth print-access-token" in notice and "not text" in notice and CANARY not in notice)
    assert reported, "undecodable gcloud output was not reported as an output failure"


def test_b6_control_gcloud_token_is_used(gcloud_only):
    from apu import sources
    script(gcloud_only / "gcloud", "print('fake-access-value')")
    source = sources.ambient_token()
    used = bool(source == ("fake-access-value", "gcloud auth print-access-token"))
    assert used, "a decodable gcloud answer was not used"
