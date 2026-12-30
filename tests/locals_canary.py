"""The shared capture_locals canary scan for refusal paths (apu #142 r3).

A refusal may show its own field-only message. No frame local, no chained exception and no
value-bearing exception attribute may carry the rejected value: a traceback printed with
locals (pytest -l, TracebackException(capture_locals=True), a crash logger) shows all three.
This is the third finding of the class (apu #142 B1/B2, bagent #299 B3), so every refusal
test of the class goes through this one scanner (D-2026-10-29-conclude).
"""
from __future__ import annotations

import traceback

# Attributes that builtin exceptions keep in C slots, outside vars().
VALUE_ATTRIBUTES = ("object", "filename", "filename2", "stdout", "stderr", "output", "cmd")


def chain(error: BaseException) -> list[BaseException]:
    """The error and every exception reachable through __cause__ and __context__, suppressed or not."""
    seen: list[BaseException] = []
    pending = [error]
    while pending:
        item = pending.pop()
        if item is None or any(item is known for known in seen):
            continue
        seen.append(item)
        pending += [item.__cause__, item.__context__]
    return seen


def _shows(value, canary: str) -> bool:
    if isinstance(value, (bytes, bytearray)):
        return canary.encode() in value or canary in bytes(value).decode("latin-1")
    try:
        text = repr(value)
    except Exception:   # an unrepresentable value hides nothing
        return False
    return canary in text or canary in str(value)


def leaks(error: BaseException, canary: str, *, message: bool = True) -> list[str]:
    """Where ``canary`` shows: frame locals, chained exceptions, value attributes, and (with
    ``message``) the top-level message. An empty list means the refusal is clean."""
    places = []
    for depth, item in enumerate(chain(error)):
        rendered = traceback.TracebackException(type(item), item, item.__traceback__,
                                                capture_locals=True, compact=True)
        for frame in rendered.stack:
            for name, shown in (frame.locals or {}).items():
                if canary in shown:
                    places.append(f"chain[{depth}] {frame.name} local {name}")
        if (depth or message) and any(_shows(arg, canary) for arg in item.args):
            places.append(f"chain[{depth}] {type(item).__name__} message")
        for attr in VALUE_ATTRIBUTES:
            if _shows(getattr(item, attr, None), canary):
                places.append(f"chain[{depth}] {type(item).__name__}.{attr}")
        for attr, value in vars(item).items():
            if not attr.startswith("__") and _shows(value, canary):
                places.append(f"chain[{depth}] {type(item).__name__}.{attr}")
    return places


def refusal_of(action) -> BaseException | None:
    """Run ``action()`` and return what it raised, caught here: the traceback starts in this
    frame, so the calling test's own locals (which hold the canary it planted) are not scanned."""
    try:
        action()
    except BaseException as error:
        return error
    return None
