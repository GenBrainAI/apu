"""CSO B1: shared agent mapping keys cannot control the terminal."""
import pytest
from apu import cli


@pytest.mark.parametrize('key,shown', [('bad\x1b[31mkey\x07', 'bad?[31mkey?'),
                                      ('printable_unknown_key', 'printable_unknown_key')])
def test_worker_agent_schema_diagnostic_escapes_controls(tmp_path, capsys, key, shown):
    import yaml
    agent = tmp_path / 'agent.yaml'
    agent.write_text(yaml.safe_dump({'name':'fixture', 'model':{'provider':'echo', 'id':'echo'},
        'harness':{'name':'echo'}, 'repos':[{'url':'https://example.invalid/repo.git'}], key: True}))
    code = cli.main(['worker', 'start', '--queue', 'stocks', '--agent', str(agent)])
    captured = capsys.readouterr()
    diagnostic_ok = bool(code == 2 and not captured.out)
    assert diagnostic_ok, 'invalid schema must be refused without stdout'
    diagnostic_ok = bool('\x1b' not in captured.err and '\x07' not in captured.err)
    assert diagnostic_ok, 'schema diagnostic must exclude terminal controls'
    diagnostic_ok = bool('because:' in captured.err and shown + ': unknown key' in captured.err)
    assert diagnostic_ok, 'schema diagnostic must retain the escaped unknown key'
