"""Invalid worker configuration reports the validator's field diagnostics."""
import subprocess
import sys


def test_work_missing_repos_reports_same_errors_as_validate(tmp_path):
    config = tmp_path / "agent.yaml"
    config.write_text(
        "name: invalid-worker\n"
        "model: {provider: anthropic, id: test-model}\n"
        "harness: {name: claude-code}\n"
    )
    validate = subprocess.run(
        [sys.executable, "-m", "apu.cli", "validate", str(config)],
        capture_output=True, text=True, timeout=10,
    )
    assert validate.returncode == 1
    reports_missing_repos = "repos: required" in validate.stderr
    assert reports_missing_repos, "validate must report the missing repos field"

    work = subprocess.run(
        [sys.executable, "-m", "apu.cli", "work", str(config),
         "--queue", "http://127.0.0.1:1/queues/test",
         "--token-file", str(tmp_path / "nonexistent-token")],
        capture_output=True, text=True, timeout=10,
    )
    assert work.returncode == 1
    same_diagnostics = work.stderr == validate.stderr
    assert same_diagnostics, "work and validate diagnostics must match"
    empty_stdout = work.stdout == validate.stdout == ""
    assert empty_stdout, "invalid configuration must produce no stdout"
