import json
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from supervisor import ATTENTION_DELAY, MAX_STARTS, WINDOW, main, read_status, restart_decision, supervise


class FakeChild:
    pid = 12345

    def __init__(self, code):
        self.returncode = code
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired('fake', timeout)
        return self.returncode


class SupervisorTests(unittest.TestCase):
    def run_fake(self, path, *, code=75, stop_after=2, launch_error=False, stop_at=None):
        clock = [10000.0]
        handlers, launches, children = {}, [], []

        def handler(sig, callback):
            previous = handlers.get(sig)
            handlers[sig] = callback
            return previous

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            clock[0] += seconds
            if stop_at is not None and clock[0] >= stop_at:
                handlers[signal.SIGTERM](signal.SIGTERM, None)

        def spawn(command):
            launches.append(clock[0])
            if len(launches) >= stop_after:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
            if launch_error:
                raise OSError('fake failure')
            child = FakeChild(code)
            children.append(child)
            return child

        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
                patch('supervisor.time.sleep', side_effect=sleep), \
                patch('supervisor.signal.signal', side_effect=handler), \
                patch('supervisor.subprocess.Popen', side_effect=spawn):
            supervise(['unused'], path, base_delay=1)
        return launches, children, json.loads(path.read_text())

    def test_all_worker_exits_recover_but_access_checks_wait_an_hour(self):
        for code in (0, 2, 130, 75, -9):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as folder:
                launches, _, state = self.run_fake(Path(folder) / 'status.json', code=code)
                self.assertEqual(len(launches), 2)
                self.assertGreaterEqual(launches[1] - launches[0], ATTENTION_DELAY if code == 2 else 1)
                self.assertEqual(state['status'], 'idle')  # Only our explicit SIGTERM stopped it.

    def test_restart_budget_cools_down_then_recovers(self):
        with tempfile.TemporaryDirectory() as folder:
            launches, _, state = self.run_fake(Path(folder) / 'status.json', stop_after=MAX_STARTS + 2)
            self.assertEqual(len(launches), MAX_STARTS + 2)
            self.assertGreaterEqual(launches[MAX_STARTS] - launches[0], WINDOW)
            self.assertEqual(state['status'], 'idle')

    def test_existing_latches_migrate_to_durable_cooldown(self):
        for old in ('blocked', 'stopped'):
            with self.subTest(old=old), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'status.json'
                path.write_text(json.dumps({'status': old, 'starts': []}))
                launches, _, _ = self.run_fake(path, stop_after=1)
                self.assertEqual(launches, [10000 + ATTENTION_DELAY])

    def test_deadline_survives_supervisor_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'status.json'
            path.write_text(json.dumps({'status': 'waiting', 'starts': [], 'retry_at': 14000}))
            launches, _, _ = self.run_fake(path, stop_after=1)
            self.assertEqual(launches, [14000])

    def test_launch_failure_retries_and_persists_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            launches, _, state = self.run_fake(Path(folder) / 'status.json', launch_error=True)
            self.assertEqual(launches, [10000, 10001])
            self.assertGreater(state['retry_at'], launches[-1])

    def test_signal_during_cooldown_does_not_spawn(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'status.json'
            path.write_text(json.dumps({'status': 'waiting', 'starts': [], 'retry_at': 14000}))
            launches, _, state = self.run_fake(path, stop_at=10002)
            self.assertEqual(launches, [])
            self.assertEqual(state['retry_at'], 14000)

    def test_signal_cleans_up_only_own_child(self):
        with tempfile.TemporaryDirectory() as folder:
            _, children, state = self.run_fake(Path(folder) / 'status.json', code=None, stop_after=1)
            self.assertTrue(children[0].terminated)
            self.assertTrue(children[0].killed)
            self.assertIsNone(state['worker_pid'])

    def test_invalid_state_fails_closed_without_overwrite(self):
        for contents in ('{broken', '{"status":"waiting","starts":[],"retry_at":NaN}',
                         '{"status":"waiting","starts":[true]}', '{"status":"unknown","starts":[]}'):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'status.json'
                path.write_text(contents)
                with patch('supervisor.subprocess.Popen') as spawn:
                    with self.assertRaises(ValueError):
                        supervise(['unused'], path)
                    spawn.assert_not_called()
                self.assertEqual(path.read_text(), contents)

    def test_supervisor_state_or_lock_failure_requests_launchd_recovery(self):
        for error in (ValueError('invalid state'), OSError('lock unavailable')):
            with self.subTest(error=type(error).__name__), \
                    patch('supervisor.sys.argv', ['supervisor.py']), \
                    patch('supervisor.supervise', side_effect=error):
                self.assertEqual(main(), 75)

    def test_decisions_never_permanently_stop(self):
        for code in (0, 130, 75, -9):
            self.assertEqual(restart_decision(code), 'restart')
        self.assertEqual(restart_decision(2), 'waiting')


if __name__ == '__main__':
    unittest.main()
