"""Failure codes cross the supervisor boundary; diagnostic text stays local."""
from __future__ import annotations

from datetime import datetime, timezone
import re

from apu.harness import HarnessError

REASONS = frozenset({'limit', 'harness_error', 'timeout', 'stopped'})


def iso_retry(value):
    """Accept a bounded UTC timestamp, never arbitrary harness text."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?(?:Z|\+00:00)', value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


class HarnessTimeout(HarnessError, TimeoutError):
    """Harness deadline, retaining the public HarnessError compatibility."""


class HarnessLimit(HarnessError):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = iso_retry(retry_after)


def reason_of(exc):
    if isinstance(exc, HarnessLimit):
        return 'limit'
    if isinstance(exc, KeyboardInterrupt):
        return 'stopped'
    if isinstance(exc, TimeoutError):
        return 'timeout'
    reason = getattr(exc, 'reason_code', None) or getattr(exc, 'reason', None)
    return reason if isinstance(reason, str) and reason in REASONS else 'harness_error'


def retry_after(exc):
    if reason_of(exc) != 'limit':
        return None
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        value = iso_retry(getattr(exc, 'retry_after', None))
        if value is not None:
            return value
        exc = exc.__cause__
    return None


def local_message(exc):
    from apuq.cli.out import redact
    return ''.join(ch if ch.isprintable() else '?' for ch in redact(str(exc)))[:500]
