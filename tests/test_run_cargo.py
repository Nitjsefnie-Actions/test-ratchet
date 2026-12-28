"""The run sub-action for cargo, run through its action.yml on fixture workspaces."""
import json
import os
import shutil
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from test_ratchet import ConfigError, cargo, collect, junit
from test_run import OS, Fixtures

TOOLS = ('bash', 'cargo', 'rustc', 'rustdoc', 'cc', 'sh', 'kill')
CARGO = all(map(shutil.which, ('cargo', 'rustc')))


def llvm_tools():
    try:
        return CARGO and bool(cargo._tools('.') or True)  # pylint: disable=protected-access
    except ConfigError:
        return False


LIB = b'''//! ```
//! assert_eq!(a_x::by_doctest(), 3);
//! ```
pub fn f(x: i32) -> i32 {
    if x > 0 {
        1
    } else {
        2
    }
}
pub fn by_doctest() -> i32 {
    3
}
pub fn by_b() -> i32 {
    4
}
pub fn never() -> i32 {
    5
}
/// ```compile_fail
/// let x: u8 = "";
/// ```
pub struct S;
pub const FROM_B: bool = cfg!(feature = "from-b");
#[cfg(test)]
mod tests {
    #[test]
    fn unit() {
        std::process::Command::new("sh").args(["-c", "printf 'noise\\r0/0'"]).status().unwrap();
        assert_eq!(super::f(1), 1);
    }
    #[test]
    #[ignore = "slow, very"]
    fn later() {}
    #[test]
    #[should_panic]
    fn panics() {
        panic!()
    }
}
'''


def package(name, more=''):
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{more}'.encode()


def fns(**bodies):
    return ''.join(f'#[test]\nfn {name}() {{ {body} }}\n' for name, body in bodies.items()).encode()


WORKSPACE = {
    'rust/Cargo.toml': b'[workspace]\nresolver = "2"\nmembers = ["a", "b", "broken"]\n',
    'rust/a/Cargo.toml': package('a-x', '[features]\nfrom-b = []\n'), 'rust/a/src/lib.rs': LIB,
    'rust/a/tests/it.rs': fns(
        outer='assert!(a_x::f(0) == 2 && a_x::FROM_B);'),
    'rust/b/Cargo.toml': package('b', '[dependencies.a-x]\npath = "../a"\nfeatures = ["from-b"]\n'
                                 '[[test]]\nname = "own"\nharness = false\n'),
    'rust/b/src/lib.rs': b'pub fn g() -> i32 {\n    a_x::by_b()\n}\n',
    'rust/b/tests/own.rs': b'fn main() {\n    assert_eq!(b::g(), 4);\n}\n',
    'rust/broken/Cargo.toml': package('broken'), 'rust/broken/src/lib.rs': b'fn f( {}\n',
    'alone/Cargo.toml': package('alone', '[workspace]\n'),
    'alone/src/main.rs': b'fn main() {}\n' + fns(single='')}
MANIFESTS = '**/Cargo.toml\n!rust/Cargo.toml\n!rust/broken/*'


def cases(report):
    """Per package, each case but the build's: its target, name and what it holds."""
    found = {}
    for case in ET.parse(report).iter('testcase'):
        target = case.get('classname', '').rsplit(' ', 1)[-1]
        if target != 'build':
            found.setdefault(case.get('file'), []).append(
                (target, case.get('name'), *[part.tag for part in case]))
    return {name: sorted(held) for name, held in found.items()}


@unittest.skipUnless(CARGO, 'needs cargo and rustc on PATH')
class CargoRunTest(Fixtures):
    def run_cargo(self, repo, **inputs):
        return self.run_in(repo, **{'runner': 'cargo', 'tests': '**/Cargo.toml', 'tools': TOOLS,
                                    **inputs})

    @unittest.skipUnless(llvm_tools(), "needs the toolchain's llvm-tools component")
    def test_every_test_runs_in_exactly_one_shard_and_the_shards_merge_into_one_coverage(self):
        repo = self.project(WORKSPACE)
        release = subprocess.run(['rustc', '--version'], cwd=repo, capture_output=True, text=True,
                                 check=True).stdout.split()[1]
        cell = f'{OS}-{".".join(release.split(".")[:2])}'
        found, files = {}, []
        for index in (1, 2):
            result = self.run_cargo(repo, tests=MANIFESTS, shard=f'{index}/2', rust='**/src/*.rs')
            self.assertEqual(result.outputs, {'name': f'test-ratchet-{cell}-{index}_2',
                                              'passed': 'true'}, result.stdout + result.stderr)
            artifact = self.artifact(result)
            files += json.loads((artifact / 'manifest.json').read_text(encoding='utf-8'))['files']
            held = cases(artifact / 'junit.xml')
            self.assertFalse(set(held) & set(found))
            found.update(held)
            seconds = junit.seconds_per_file(artifact / 'junit.xml')
            self.assertTrue(all(seconds[name] > 0 for name in held), seconds)
        self.assertEqual(sorted(files), ['alone/Cargo.toml', 'rust/a/Cargo.toml',
                                         'rust/b/Cargo.toml'])
        self.assertEqual(found, {
            'alone/Cargo.toml': [('alone', 'single')],
            'rust/a/Cargo.toml': [('a_x', 'tests::later', 'skipped'), ('a_x', 'tests::panics'),
                                  ('a_x', 'tests::unit'), ('doctests', 'a/src/lib.rs - (line 1)'),
                                  ('doctests', 'a/src/lib.rs - S (line 20)'), ('it', 'outer')],
            'rust/b/Cargo.toml': [('own', 'own')]})
        merged = collect.merge(collect.read(self.scratch / 'uploads'), cell, repo)
        self.assertEqual(sorted(merged), ['rust'])
        hits = {name: {number: bool(count) for number, count in lines.items()}
                for name, lines in merged['rust'].items()}
        self.assertEqual(hits['rust/b/src/lib.rs'], {1: True, 2: True, 3: True})
        self.assertEqual(sorted(hits), ['alone/src/main.rs', 'rust/a/src/lib.rs',
                                        'rust/b/src/lib.rs'])
        library = hits['rust/a/src/lib.rs']
        self.assertEqual({number: library.get(number) for number in (6, 8, 12, 15, 18, 20)},
                         {6: True, 8: True, 12: True, 15: True, 18: False, 20: None})
        self.assertEqual(list(repo.rglob('*.profraw')), [])

    def test_failures_and_a_dead_test_executable_are_reported_beside_the_tests_that_ran(self):
        repo = self.project({
            'Cargo.toml': b'[workspace]\nresolver = "2"\nmembers = ["a", "b"]\n',
            'a/Cargo.toml': package('a', '[[test]]\nname = "own"\nharness = false\n'),
            'a/src/lib.rs': b'//! ```\n//! panic!();\n//! ```\n' + fns(bad='panic!()', good=''),
            'a/tests/dead.rs': fns(dies='std::process::abort()'),
            'a/tests/own.rs': b'fn main() {\n    panic!()\n}\n',
            'b/Cargo.toml': package('b'), 'b/src/lib.rs': fns(good='')})
        result = self.run_cargo(repo, tests='*/Cargo.toml')
        self.assertEqual((result.returncode, result.outputs['passed']), (1, 'false'))
        self.assertIn('::error::the tests failed', result.stdout)
        artifact = self.artifact(result)
        self.assertEqual(sorted(path.name for path in artifact.iterdir()),
                         ['junit.xml', 'manifest.json'])
        self.assertEqual(cases(artifact / 'junit.xml'), {
            'a/Cargo.toml': [('a', 'bad', 'failure'), ('a', 'good'), ('dead', 'dead', 'failure'),
                             ('doctests', 'a/src/lib.rs - (line 1)', 'failure'),
                             ('own', 'own', 'failure')],
            'b/Cargo.toml': [('b', 'good')]})

    def test_tests_that_do_not_build_fail_the_shard(self):
        result = self.run_cargo(self.project(WORKSPACE), tests='rust/*/Cargo.toml')
        self.assertEqual((result.returncode, result.outputs['passed']), (1, 'false'))
        self.assertRegex(result.stdout, r'::error::cargo exited 101 before the tests of \S+/rust'
                                        ' ran: they do not build, or input args is not what')
        self.assertEqual(cases(self.artifact(result) / 'junit.xml'), {})

    def test_args_reach_cargo_and_the_test_executables_and_a_wrapper_of_the_consumers_runs(self):
        body = 'assert!(cfg!(feature = "extra") && !cfg!(debug_assertions));'
        repo = self.project({'Cargo.toml': package('one', '[features]\nextra = []\n'),
                             'src/lib.rs': fns(built=body, skipped='panic!()')})
        own = self.scratch / 'own'
        own.write_text(f'#!/bin/sh\n: > "{own}-ran"\nexec "$@"\n', encoding='utf-8')
        own.chmod(0o755)
        with mock.patch.dict(os.environ, RUSTC_WORKSPACE_WRAPPER=str(own)):
            result = self.run_cargo(repo, args='--release --features extra -- --skip skipped')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(cases(self.artifact(result) / 'junit.xml'),
                         {'Cargo.toml': [('one', 'built')]})
        self.assertTrue(Path(f'{own}-ran').exists())
        result = self.run_cargo(repo, args='--release --features extra --quiet -- --skip skipped',
                                name='quiet')
        self.assertEqual((result.returncode, result.outputs['passed']), (1, 'false'))
        self.assertIn('::error::cargo named none of the test executables it ran', result.stdout)

    def test_an_interrupted_shard_reports_the_executables_it_ran_and_the_one_cut(self):
        # deadline gives cargo its own group; the test sends that group the interrupt itself.
        hang = ('std::process::Command::new("sh").args(["-c", "kill -INT 0"]).status().unwrap();'
                ' std::thread::sleep(std::time::Duration::from_secs(60));')
        result = self.run_cargo(self.project({
            'Cargo.toml': package('one'), 'src/lib.rs': fns(first=''),
            'tests/late.rs': fns(hangs=hang)}), deadline='9')
        self.assertEqual((result.returncode, result.outputs['passed']), (1, 'false'))
        self.assertEqual(cases(self.artifact(result) / 'junit.xml'), {
            'Cargo.toml': [('late', 'late', 'failure'), ('one', 'first')]})

    def test_what_runner_cargo_cannot_take_or_find_fails_before_anything_is_built(self):
        repo = self.project(WORKSPACE)
        for inputs, line in (
                ({'source': 'rust'}, 'input source is not taken by runner cargo: input rust names'),
                ({'runner': 'pytest', 'rust': '**/*.rs'}, 'input rust needs runner cargo'),
                ({'rust': 'none/*.rs'}, 'input rust matched no file git tracks: none/*.rs'),
                ({'rust': '**/*.rs', 'c': '**/*.rs', 'c-binaries': 'rust/Cargo.toml'},
                 'input rust and input c-binaries both set where LLVM raw profiles go'),
                ({'args': '--release -pa'}, 'input args holds -pa, but the shard chooses the'),
                ({'args': "'"}, 'input args cannot be split as shell words'),
                ({'tests': 'rust/Cargo.toml'}, 'input tests matches rust/Cargo.toml, which holds no'
                                               ' package: leave it out with !rust/Cargo.toml'),
                ({'tools': ('bash',)}, 'input runner cargo needs rustc on PATH: ')):
            with self.subTest(inputs=inputs):
                result = self.run_cargo(repo, **{'tests': MANIFESTS, **inputs})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('\ntest-ratchet run: ' + line, '\n' + result.stderr)
                self.assertEqual((result.outputs, self.uploads), ({'name': '', 'passed': ''}, {}))
                self.assertEqual(list(repo.rglob('target')), [])


class OutputTest(unittest.TestCase):
    def section(self, *lines, last=False):
        return cargo.Section('a/Cargo.toml', 'it', 1.0, list(lines), last)

    def test_a_status_apart_from_its_name_is_taken_from_the_list_of_failures(self):
        noisy = ('test a ... noise', 'ok', 'halftest b ... noise', 'FAILED',
                 'test c ... ignored, x', 'failures:', '    b',
                 'test result: FAILED. 1 passed; 1 failed; 1 ignored; 0 m',
                 'error: test failed, to rerun pass `--test it`')
        self.assertEqual(cargo.cases(self.section(*noisy), True),
                         [('a', 'passed'), ('b', 'failed'), ('c', 'ignored')])

    def test_an_executable_naming_no_test_is_one_case_unless_it_held_none(self):
        for lines, last, expected in (
                (('hello',), False, [('it', 'passed')]),
                (('test result: ok. 2 passed; 0 failed; 0 ignored',), True, [('it', 'passed')]),
                (('test result: ok. 0 passed; 0 failed; 0 ignored',), False, []),
                (('test a ... ok', 'test b ... '), True, [('a', 'passed'), ('b', 'failed')])):
            with self.subTest(lines=lines):
                cut = last and len(lines) > 1
                self.assertEqual(cargo.cases(self.section(*lines, last=last), cut), expected)

    def test_tools_are_the_toolchains_else_paths_else_named_missing(self):
        with mock.patch.object(cargo, 'output', return_value='/none/lib\n'):
            for held, expected in ((True, ''), (False, None)):
                with mock.patch.object(shutil, 'which', return_value=held):
                    if expected is None:
                        with self.assertRaisesRegex(ConfigError, '^input rust needs the LLVM tools'
                                                                 ' .*rustup component add'):
                            cargo._tools('/r')  # pylint: disable=protected-access
                    else:
                        self.assertEqual(cargo._tools('/r'), expected)  # pylint: disable=W0212

    def test_a_toolchain_command_that_fails_is_refused_with_what_it_said(self):
        with self.assertRaisesRegex(ConfigError, "^sh -c echo no >&2; exit 3 exited 3 in .: 'no'"):
            cargo.output(['sh', '-c', 'echo no >&2; exit 3'], '.')


if __name__ == '__main__':
    unittest.main()
