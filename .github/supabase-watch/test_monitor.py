import unittest
from unittest.mock import patch
import monitor as m


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.ref = next(iter(m.PROJECTS))
        mock = patch.object(m, "api")
        self.api = mock.start()
        self.addCleanup(mock.stop)

    def project(self, state, **changes):
        return dict({"id": self.ref, "name": m.PROJECTS[self.ref],
                     "organization_id": m.ORG, "status": state}, **changes)

    def writes(self):
        return [c.args for c in self.api.call_args_list if c.args[0] != "GET"]

    def test_restore_both_and_verify(self):
        for ref in m.PROJECTS:
            self.ref = ref
            paused = self.project("INACTIVE")
            self.api.side_effect = [paused, paused, None]
            self.assertTrue(m.check(ref, True))
        self.assertEqual(self.writes(), [("POST", f"projects/{r}/restore")
                                         for r in m.PROJECTS])

    def test_no_duplicate_or_readonly_restore(self):
        for state in ("COMING_UP", "RESTORING", "ACTIVE_HEALTHY"):
            self.api.side_effect = [self.project(state)]
            m.check(self.ref, True)
            self.api.side_effect = [self.project("INACTIVE"), self.project(state)]
            m.check(self.ref, True)
        self.api.side_effect = [self.project("INACTIVE")]
        with self.assertRaises(ValueError):
            m.check(self.ref, False)
        self.assertFalse(self.writes())

    def test_fail_closed(self):
        paused = self.project("INACTIVE")
        for sequence in ([self.project("UNKNOWN")], [self.project("ACTIVE_UNHEALTHY")],
                         [self.project("INACTIVE", id="other")],
                         [self.project("INACTIVE", organization_id="other")],
                         [paused, self.project("INACTIVE", organization_id="other")],
                         [paused, self.project("INACTIVE", plan="pro")],
                         [paused, self.project("PAUSING")],
                         [paused, RuntimeError("HTTP 403")],
                         [TimeoutError()]):
            self.api.side_effect = sequence
            with self.assertRaises((ValueError, TimeoutError, RuntimeError)):
                m.check(self.ref, True)
        self.assertFalse(self.writes())

    @patch.dict(m.os.environ, ALLOW_RESTORE="false")
    def test_inspect_never_restores(self):
        other = list(m.PROJECTS)[1]
        self.api.side_effect = [self.project("INACTIVE"),
                                self.project("ACTIVE_HEALTHY", id=other, name=m.PROJECTS[other])]
        self.assertEqual(m.main(), 1)
        self.assertEqual(self.api.call_count, 2)
        self.assertFalse(self.writes())

    @patch.dict(m.os.environ, ALLOW_RESTORE="true")
    @patch.object(m.time, "sleep")
    def test_recovery_and_healthy_peer(self, sleep):
        paused = self.project("INACTIVE")
        healthy = self.project("ACTIVE_HEALTHY")
        other = list(m.PROJECTS)[1]
        self.api.side_effect = [paused, paused, None,
                                dict(healthy, id=other, name=m.PROJECTS[other]),
                                self.project("RESTORING"), healthy]
        self.assertEqual(m.main(), 0)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(sleep.call_count, 2)
