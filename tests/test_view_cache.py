from unittest import TestCase
from unittest.mock import Mock
from view_cache import snapshot, invalidate


class ViewCacheTests(TestCase):
    def test_freshness_and_clear(self):
        session = {}
        t = [100.]
        calls = Mock(side_effect=[{"v": 1}, {"v": 2}, {"v": 3}])
        clock = lambda: t[0]
        self.assertEqual(snapshot(session, "source", calls, ttl=15, clock=clock), {"v": 1})
        t[0] = 114.
        self.assertEqual(snapshot(session, "source", calls, ttl=15, clock=clock), {"v": 1})
        t[0] = 115.
        self.assertEqual(snapshot(session, "source", calls, ttl=15, clock=clock), {"v": 2})
        invalidate(session)
        self.assertEqual(snapshot(session, "source", calls, ttl=15, clock=clock), {"v": 3})
        self.assertEqual(calls.call_count, 3)

    def test_scope_does_not_cross_sessions_or_mutation(self):
        sessions = [{}, {}]
        loader = Mock(side_effect=[{"v": 1}, {"v": 2}])
        first = snapshot(sessions[0], "sources", loader)
        first["v"] = 999
        self.assertEqual(snapshot(sessions[0], "sources", loader), {"v": 1})
        self.assertEqual(snapshot(sessions[1], "sources", loader), {"v": 2})
        self.assertEqual(loader.call_count, 2)
