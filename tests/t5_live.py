"""T5 plain-pod live helpers; no supervision or trusted-chain bypass."""
from urllib.parse import quote
from t4_harness import owner_call, ok


def release(ref, reason, note, local=lambda: ''):
    """local: what else to say when it is another one (the worker's own record of its end)."""
    events = owner_call('/goals/' + quote(ref, safe='') + '/log')['log']
    releases = [e for e in events if e.get('event') == 'release']
    ok(len(releases) == 1, 'one release per failed/stopped claim')
    detail = releases[0]['detail']
    got = detail.get('reason_code'), detail.get('note')
    right = got == (reason, note)
    ok(right, '' if right else f'release must carry the fixed per-origin reason and note, not {got} {local()}')
    return events, detail
