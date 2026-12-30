"""Create a small, valid agent project without replacing existing files."""
from __future__ import annotations

from pathlib import Path
import sys

import yaml

from apu.schema import validate


def init(name: str | None, repo: str | None, harness: str | None) -> int:
    paths = [Path(filename) for filename in ('agent.yaml', 'TASK.md', 'checks.yaml')]
    # Check all three before writing even one; dangling symlinks count as conflicts.
    for path in paths:
        if path.exists() or path.is_symlink():
            print(f'{path}: already exists', file=sys.stderr)
            return 5
    if not repo:
        if not sys.stdin.isatty():
            print('--repo: required when stdin is not a TTY', file=sys.stderr)
            return 2
        try:
            repo = input('Repository URL (--repo): ').strip()
        except EOFError:
            repo = ''
        if not repo:
            print('--repo: required', file=sys.stderr)
            return 2
    if not harness:
        if sys.stdin.isatty():
            try:
                harness = input('Harness (--harness) [claude-code]: ').strip()
            except EOFError:
                harness = ''
        harness = harness or 'claude-code'
    spec = {
        'name': name or Path.cwd().name,
        'model': {'provider': 'anthropic', 'id': 'claude-opus-5-5'},
        'harness': {'name': harness},
        'repos': [{'url': repo}],
    }
    errors = validate(spec)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 2
    bodies = [
        yaml.safe_dump(spec, sort_keys=False),
        '# Task\n\nDescribe the result to produce and how to verify it.\n',
        yaml.safe_dump([
            {'check': 'The answer satisfies the task.'},
            {'check': 'An empty answer is refused.', 'known_negative': True},
        ], sort_keys=False),
    ]
    for path, body in zip(paths, bodies):
        try:
            with path.open('x', encoding='utf-8') as stream:
                stream.write(body)
        except FileExistsError:
            print(f'{path}: already exists', file=sys.stderr)
            return 5
        except OSError:
            print(f'{path}: cannot write', file=sys.stderr)
            return 2
    print('Created agent.yaml, TASK.md, checks.yaml')
    return 0
