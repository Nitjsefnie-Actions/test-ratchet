"""The run sub-action's deadline input: tests cut before the step limit, what they wrote kept."""
import contextlib
import io
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from test_ratchet import run
from test_run import Fixtures, suite_names


class DeadlineTest(Fixtures):
    def test_a_deadline_that_is_no_positive_number_of_minutes_fails_before_the_tests(self):
        repo = self.project({'tests/test_x.py': b"def test_x():\n    open('ran', 'w').close()\n"})
        for value in ('soon', '0', 'inf'):
            with self.subTest(value=value):
                result = self.run_in(repo, deadline=value)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stderr.splitlines()[-1], 'test-ratchet run: input deadline'
                                 f' must be a positive number of minutes, got {value!r}')
                self.assertEqual((result.outputs, self.uploads), ({'name': '', 'passed': ''}, {}))
                self.assertFalse((repo / 'ran').exists())

    def test_a_deadline_cuts_the_tests_and_the_shard_uploads_what_they_wrote(self):
        repo = self.project({'tests/test_a.py': b"def test_a():\n    open('ran', 'w').close()\n",
                             'tests/test_b.py': b'import time\n\n\ndef test_b():\n'
                                                b'    time.sleep(120)\n'})
        for deadline, written in (('0.0001', ['manifest.json']),
                                  ('0.5', ['junit.xml', 'manifest.json'])):
            with self.subTest(deadline=deadline):
                result = self.run_in(repo, deadline=deadline, args='-n 0', name=deadline)
                self.assertEqual((result.returncode, result.outputs['passed']), (1, 'false'),
                                 result.stdout + result.stderr)
                self.assertIn(f'::error::the shard was cut at input deadline {deadline} minutes,'
                              ' its tests unfinished: the reports they wrote by then are in the'
                              ' uploaded artifact', result.stdout)
                artifact = self.artifact(result)
                self.assertEqual(sorted(path.name for path in artifact.iterdir()), written)
                # One already past when the tests would start runs none.
                self.assertEqual((repo / 'ran').exists(), deadline == '0.5')
        # pytest records the interrupted test as a case with no name.
        self.assertEqual(suite_names(self.uploads['test-ratchet-0.5'] / 'junit.xml'),
                         [('', ''), ('tests/test_a.py', 'test_a')])
        self.assertIn('input deadline 0.5 reached, interrupting the tests', result.stdout)

    @unittest.skipIf(os.name == 'nt', 'POSIX process groups')
    def test_tests_that_outlast_the_interrupt_are_killed_with_their_children(self):
        pid = self.scratch / 'pid'
        ignore = 'import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); '
        spawn = ('import subprocess, sys, time; open(sys.argv[2], "w").write(str(subprocess.Popen('
                 '[sys.executable, "-c", sys.argv[1]]).pid)); time.sleep(60)')
        # A runner that ignores the interrupt is killed; one that ends leaves its child behind.
        # The grace a runner that ends on the interrupt gets is long: it returns when that ends.
        for leader, code, grace in ((ignore + spawn, -9, 0.5), (spawn, -2, 30)):
            with self.subTest(code=code), mock.patch.dict(os.environ, {
                    'TEST_RATCHET_DEADLINE': '0.02'}), mock.patch.object(run, 'GRACE', grace), \
                    contextlib.redirect_stdout(io.StringIO()):
                pid.unlink(missing_ok=True)
                deadline = run.Deadline()
                command = [sys.executable, '-c', leader, ignore + 'time.sleep(60)', str(pid)]
                self.assertEqual(deadline.run(command, self.scratch, os.environ), code)
                self.assertTrue(deadline.cut and pid.exists())
                state = 'running'
                for _ in range(50):
                    state = subprocess.run(['ps', '-o', 'stat=', '-p', pid.read_text()],
                                           capture_output=True, text=True,
                                           check=False).stdout.strip()
                    if state[:1] in ('', 'Z'):
                        break
                    time.sleep(0.1)
                self.assertIn(state[:1], ('', 'Z'))

    def test_the_deadline_counts_from_the_steps_start_and_stays_out_of_the_tests(self):
        command = ['sh', '-c', 'trap "" INT; sleep 5']
        for elapsed, code, cut in (('60', 1, True), ('0', 0, False)):
            with self.subTest(elapsed=elapsed), mock.patch.dict(os.environ, {
                    'TEST_RATCHET_DEADLINE': '1', 'TEST_RATCHET_ELAPSED': elapsed}):
                deadline = run.Deadline()
                started = time.monotonic()
                self.assertEqual(deadline.run(command[:2] + ['true'] if code == 0 else command,
                                              self.scratch, os.environ), code)
                self.assertEqual(deadline.cut, cut)
                self.assertLess(time.monotonic() - started, 4)  # one already past starts nothing
                self.assertNotIn('TEST_RATCHET_ELAPSED', run.child_env({}))


if __name__ == '__main__':
    unittest.main()
