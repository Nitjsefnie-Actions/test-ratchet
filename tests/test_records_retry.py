"""report's records push and its git calls tried again after a failure."""
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from test_ratchet import ghio, ratchet, rise
from test_records import RecordsCase


class PushRetryTest(RecordsCase):
    def test_a_failed_push_is_tried_again_while_the_branch_stands_still(self):
        self.shards()
        hook = self.remote / 'hooks' / 'pre-receive'
        # Refuses the first two pushes, counting each.
        hook.write_bytes(f'#!/bin/sh\necho >> "{self.scratch}/pushes"\n'
                         f'[ "$(wc -l < "{self.scratch}/pushes")" -gt 2 ]\n'.encode())
        hook.chmod(0o755)
        for waits, code, pushes in (('0', 1, 2), ('0 0', 0, 3)):
            with self.subTest(waits=waits):
                (self.scratch / 'pushes').write_text('', encoding='utf-8')
                result, _ = self.report(pauses=waits)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                self.assertEqual(len((self.scratch / 'pushes').read_text().splitlines()), pushes)
                self.assertEqual(result.stderr.count('the records push to main failed, trying'
                                                     ' again in 0 s'), pushes - 1)
                self.assertEqual(self.rev(self.remote, 'main') != self.head, bool(code == 0))

    def test_a_push_that_landed_though_its_answer_was_lost_passes(self):
        self.shards()
        self.lost.touch()
        result, _ = self.report(pauses='0')
        self.assertFalse(self.lost.exists())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('pushed the records commit', result.stdout)
        self.assertNotIn('trying again', result.stderr)
        self.assertEqual(self.rev(self.remote, 'main^'), self.head)

    def test_a_failed_fetch_of_the_branch_or_the_pull_request_head_is_tried_again(self):
        self.shards()
        (self.scratch / 'fail-fetch').touch()
        result, _ = self.report(pauses='0')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('fetching main failed, trying again in 0 s', result.stderr)
        self.assertNotEqual(self.rev(self.remote, 'main'), self.head)
        failed, fetched = (subprocess.CompletedProcess([], code, b'', b'') for code in (1, 0))
        with mock.patch.object(ratchet, '_git', side_effect=[failed, fetched]) as git, \
                mock.patch.object(rise.report, 'find_commit', side_effect=[None, 'a' * 40]), \
                mock.patch('time.sleep'), mock.patch.dict(os.environ, {'TEST_RATCHET_PAUSES': '0'}):
            head = rise._head(Path(), 'a' * 40, 7, 'tok')  # pylint: disable=protected-access
            self.assertEqual(head, 'a' * 40)
        self.assertEqual([call.args[1] for call in git.call_args_list], ['fetch', 'fetch'])

    def test_a_git_call_that_fails_is_tried_again_after_each_pause(self):
        failed, done = (subprocess.CompletedProcess([], code, b'', b'reset\n') for code in (1, 0))
        for results, slept in (([failed, done], [1.0]), ([failed] * 3, [1.0, 2.0])):
            with mock.patch.object(ratchet, '_git', side_effect=results), \
                    mock.patch('time.sleep') as sleep, \
                    mock.patch.dict(os.environ, {'TEST_RATCHET_PAUSES': '1 2'}):
                self.assertIs(ratchet.retried('fetching x', 'fetch', repo=Path()), results[-1])
            self.assertEqual([call.args[0] for call in sleep.call_args_list], slept)
        with mock.patch.dict(os.environ):
            os.environ.pop('TEST_RATCHET_PAUSES', None)
            self.assertEqual(ghio.pauses(), [5, 10, 20, 40, None])


if __name__ == '__main__':
    unittest.main()
