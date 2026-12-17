"""C and C++ coverage: gcov's data for the tracked sources the c globs match."""
import glob
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_ratchet import ConfigError, ccov, cobertura, collect
from test_run import CELL, Fixtures


def _gcov_reads_json():
    try:
        done = subprocess.run(['gcov', '--help'], capture_output=True, text=True, check=False)
    except OSError:
        return False
    return '--json-format' in done.stdout and subprocess.run(
        ['gcc', '--version'], capture_output=True, check=False).returncode == 0


GCOV = _gcov_reads_json()
# A directory holding clang with the LLVM tools of its version, such as llvm-18's.
LLVM = next((where for where in [os.path.dirname(shutil.which('llvm-profdata') or '/-')]
             + sorted(glob.glob('/usr/lib/llvm-*/bin'), reverse=True)
             if all(os.path.isfile(os.path.join(where, tool))
                    for tool in ('clang', 'llvm-profdata', 'llvm-cov'))), '')
HEADER = b'static inline int twice(int x) {\n  return 2 * x;\n}\n'
MAIN = (b'#include "h.h"\nint g(void);\nint f(int x) {\n  if (x > 0)\n    return twice(x);\n'
        b'  return 0;\n}\nint main(void) {\n  return f(1) + g() - 2;\n}\n')
OTHER = b'#include "h.h"\nint g(void) {\n  return twice(1) - 2;\n}\n'
TEST = (b'import os\nimport subprocess\n\n\ndef test_m():\n'
        b"    open('profile', 'w').write(os.environ.get('LLVM_PROFILE_FILE', 'unset'))\n"
        b"    assert subprocess.run(['build/obj/m'], check=False).returncode == 0\n")


def unit(*files, cwd='/r'):
    return json.dumps({'current_working_directory': cwd, 'files': [
        {'file': name, 'lines': [{'line_number': n, 'count': c} for n, c in hits]}
        for name, hits in files]})


class CcovTest(Fixtures):
    def c_project(self):
        repo = self.project({'src/m.c': MAIN, 'src/h.h': HEADER, 'src/other.c': OTHER,
                             'src/unused.c': b'int u(void) {\n  return 1;\n}\n',
                             'src/skipped.c': b'int s;\n', 'tests/test_m.py': TEST})
        (repo / 'build' / 'obj').mkdir(parents=True)
        return repo, repo / 'build' / 'obj'

    def gcc_project(self):
        repo, build = self.c_project()
        for name in ('m', 'other', 'unused'):
            subprocess.run(['gcc', '--coverage', '-c', f'../../src/{name}.c'], cwd=build,
                           check=True)
        subprocess.run(['gcc', '--coverage', 'm.o', 'other.o', '-o', 'm'], cwd=build, check=True)
        subprocess.run(['build/obj/m'], cwd=repo, check=True)  # counts reset removes
        return repo

    @unittest.skipUnless(GCOV, "needs gcc and a gcov that writes JSON")
    def test_the_sources_the_tests_run_are_measured_and_the_rest_count_zero(self):
        repo = self.gcc_project()
        (repo / 'build' / 'obj' / 'kept.profraw').write_bytes(b'')
        result = self.run_in(repo, tools=('bash', 'gcov'), args='-n 0', c='src/*.c\nsrc/*.h')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((repo / 'profile').read_text(encoding='utf-8'), 'unset')
        self.assertTrue((repo / 'build' / 'obj' / 'kept.profraw').exists())
        self.assertIn('::warning::input c matches files no .gcno under c-profiles measures:'
                      ' src/skipped.c', result.stdout)
        expected = {'src/m.c': {3: 1, 4: 1, 5: 1, 6: 0, 8: 1, 9: 1}, 'src/h.h': {1: 2, 2: 2},
                    'src/other.c': {2: 1, 3: 1}, 'src/unused.c': {1: 0, 2: 0}}
        artifact = self.artifact(result)
        self.assertEqual(cobertura.parse(artifact / 'coverage-c.xml', '/elsewhere'), expected)
        self.assertEqual(collect.merge(collect.read(artifact), CELL, repo)['c'], expected)

    @unittest.skipUnless(LLVM, 'needs clang, llvm-profdata and llvm-cov in one directory')
    def test_llvm_raw_profiles_are_measured_and_an_unrun_binary_counts_zero(self):
        repo, build = self.c_project()
        clang = [os.path.join(LLVM, 'clang'), '-fprofile-instr-generate', '-fcoverage-mapping']
        subprocess.run([*clang, '../../src/m.c', '../../src/other.c', '-o', 'm'], cwd=build,
                       check=True)
        subprocess.run([*clang, '-shared', '-fPIC', '../../src/unused.c', '-o', 'unused.so'],
                       cwd=build, check=True)
        with mock.patch.dict(os.environ, PATH=LLVM + os.pathsep + os.environ['PATH']):
            self.assertEqual(ccov.collect(repo.resolve(), build, ['src/unused.c'], ['unused.so']),
                             {'src/unused.c': {1: 0, 2: 0, 3: 0}})  # before any profile
            (build / 'stale.profraw').write_bytes(b'not a profile')  # reset removes it
            result = self.run_in(repo, tools=('bash', 'llvm-profdata', 'llvm-cov'), args='-n 0',
                                 c='src/*.c\nsrc/*.h', **{'c-profiles': 'build',
                                 'c-binaries': 'build/obj/m\n  build/obj/unused.so'})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((repo / 'profile').read_text(encoding='utf-8'),
                         str(repo.resolve() / 'build' / '%m.profraw'))
        self.assertIn('::warning::input c matches files no binary c-binaries names measures:'
                      ' src/skipped.c', result.stdout)
        expected = {'src/m.c': {3: 1, 4: 1, 5: 1, 6: 0, 7: 1, 8: 1, 9: 1, 10: 1},
                    'src/h.h': {1: 2, 2: 2, 3: 2}, 'src/other.c': {2: 1, 3: 1, 4: 1},
                    'src/unused.c': {1: 0, 2: 0, 3: 0}}
        artifact = self.artifact(result)
        self.assertEqual(cobertura.parse(artifact / 'coverage-c.xml', '/elsewhere'), expected)

    def test_a_configuration_the_c_inputs_refuse_fails_before_the_tests_run(self):
        repo = self.project({'tests/test_x.py': b"def test_x():\n    open('ran', 'w').close()\n",
                             'src/a.c': b'int a;\n', 'notes': b''})
        for inputs, named in (({'c': 'none/*.c'}, 'input c matched no file git tracks: none/*.c'),
                              ({'c-profiles': 'notes'},
                               'input c-profiles needs input c to name the sources'),
                              ({'c': 'src/*.c', 'c-profiles': 'notes'},
                               f'input c-profiles {repo.resolve() / "notes"} is not a directory'),
                              ({'c-binaries': 'notes'},
                               'input c-binaries needs input c to name the sources'),
                              ({'c': 'src/*.c', 'c-binaries': 'm'},
                               f'input c-binaries {repo.resolve() / "m"} is not a file')):
            with self.subTest(inputs=inputs):
                result = self.run_in(repo, **inputs)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stderr.splitlines()[-1], f'test-ratchet run: {named}')
                self.assertEqual((result.outputs, self.uploads), ({'name': '', 'passed': ''}, {}))
                self.assertFalse((repo / 'ran').exists())

    def test_a_build_without_notes_fails_the_run_and_the_rest_uploads(self):
        repo = self.project({'tests/test_x.py': b'def test_x():\n    pass\n',
                             'src/a.c': b'int a;\n'})
        stale = repo / 'build' / 'obj' / 'stale.gcda'
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b'')
        self.assertEqual(self.run_in(repo, args='-n 0', name='plain').returncode, 0)
        self.assertTrue(stale.exists())  # without c the counts stay
        result = self.run_in(repo, args='-n 0', c='src/*.c', **{'c-profiles': 'build'})
        self.assertEqual((result.returncode, result.outputs['passed']), (1, 'false'))
        self.assertIn(f'::error::input c-profiles {repo.resolve() / "build"} holds no .gcno'
                      ' file: build the sources with gcc --coverage before the tests run',
                      result.stdout)
        self.assertEqual(sorted(path.name for path in self.artifact(result).iterdir()),
                         ['coverage-python.xml', 'junit.xml', 'manifest.json'])
        self.assertFalse(stale.exists())


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_unit_takes_a_lines_most_hits_of_the_wanted_files_only(self):
        output = '\n'.join([unit(('a.c', [(1, 5), (1, 2), (2, 0)]), ('/usr/include/x.h', [(1, 9)])),
                            unit(('/r/a.c', [(1, 1), (3, 1)]), ('b.c', [(1, 1)]))]) + '\n'
        reports = ccov._reports(output, '/p', '/r', {'a.c'})  # pylint: disable=protected-access
        self.assertEqual(reports, [{'a.c': {1: 5, 2: 0}}, {'a.c': {1: 1, 3: 1}}])

    def test_lcov_takes_a_lines_most_hits_of_the_wanted_files_only(self):
        output = ('SF:../a.c\nDA:1,5\nDA:1,2,x\nDA:2,0\nend_of_record\nSF:/usr/include/x.h\n'
                  'DA:1,9\nSF:/r/b.c\nDA:1,1\n')
        lines = ccov._lcov(output, '/r/b', '/r', {'a.c'})  # pylint: disable=protected-access
        self.assertEqual(lines, {'a.c': {1: 5, 2: 0}})
        with self.assertRaisesRegex(ConfigError, '^llvm-cov wrote output that is not an lcov'):
            ccov._lcov('SF:a.c\nDA:1\n', '/r', '/r', {'a.c'})  # pylint: disable=protected-access

    def test_output_that_is_not_a_gcov_report_is_refused(self):
        for output in ('{"files": [', '[]', '{"files": 3}', '{"files": [{"file": "a.c"}]}',
                       '{"files": [{"file": "a.c", "lines": [{"count": 1}]}]}'):
            with self.subTest(output=output):
                with self.assertRaisesRegex(ConfigError, 'not a --json-format report'):
                    ccov._reports(output, '/p', '/r', {'a.c'})  # pylint: disable=protected-access

    def test_gcov_missing_or_failing_is_a_named_refusal(self):
        (self.root / 'a.gcno').write_bytes(b'not notes')
        with mock.patch.dict(os.environ, {'PATH': str(self.root / 'empty')}):
            with self.assertRaisesRegex(ConfigError, '^input c needs gcov on PATH: '):
                ccov.collect(self.root, self.root, ['a.c'])
            with self.assertRaisesRegex(ConfigError, '^input c needs llvm-profdata on PATH: '):
                ccov.collect(self.root, self.root, ['a.c'], ['m'])
        if LLVM:
            (self.root / 'a.profraw').write_bytes(b'not a profile')
            with mock.patch.dict(os.environ, PATH=LLVM):
                with self.assertRaisesRegex(ConfigError, r'^llvm-profdata exited 1 reading the raw'
                                                         r' profiles under \S+: .*'):
                    ccov.collect(self.root, self.root, ['a.c'], ['m'])
        if GCOV:
            with self.assertRaisesRegex(ConfigError, r'^gcov exited 2 reading the \.gcno files'
                                                     r' under \S+: .*not a gcov notes file'):
                ccov.collect(self.root, self.root, ['a.c'])

    def test_counts_that_cannot_be_removed_stop_the_run(self):
        (self.root / 'x.gcda').mkdir()
        with self.assertRaisesRegex(ConfigError, r'^cannot remove \S+x\.gcda before the tests'):
            ccov.reset(self.root)


if __name__ == '__main__':
    unittest.main()
