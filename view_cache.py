"""Short-lived, session-local snapshots for read-only presentation."""
from copy import deepcopy
from time import monotonic

KEY = '_setta_view_snapshots'


def snapshot(state, key, loader, *, ttl=15, clock=monotonic):
    cache = state.setdefault(KEY, {})
    now = clock()
    prior = cache.get(key)
    if prior and now - prior[0] < ttl:
        return deepcopy(prior[1])
    value = loader()
    cache[key] = (clock(), deepcopy(value))
    return value


def invalidate(state):
    state.pop(KEY, None)
