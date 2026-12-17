"""The `run` sub-action: one shard's tests under coverage, written as the artifact `report`
reads."""
import contextlib
import json
import math
import os
import platform
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePath
from typing import Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

from test_ratchet import ConfigError, ccov, cobertura, ghio, junit, shellcov, split, v8
from test_ratchet.plan import repository_root
from test_ratchet.report import flag

MEASURERS = ('COVERAGE_PROCESS_START', 'COVERAGE_FILE')
PLUGIN = Path(__file__).with_name('plugin')
# Only the pytest process imports the plugin: no environment variable carries it.
# Like -m, the absolute directory leads the path; -c would put '' there, which follows chdir.
BOOT = ('import os, sys; sys.path[0] = sys.path[0] or os.getcwd();'
        ' sys.path.append(sys.argv.pop(1)); import pytest; raise SystemExit(pytest.main())')
# _exit saves a multiprocessing child's data (it ends in os._exit); a fork keeps measuring.
PATCH = '[run]\npatch = subprocess, _exit\n'
VITEST_CONFIGS = [name + ext for name in ('vitest.config', 'vite.config')
                  for ext in ('.ts', '.mts', '.cts', '.js', '.mjs', '.cjs')]
# Wraps the repository's config, `base`: each shard file, exact (vitest's path filters match
# substrings), takes every mode vitest 5.1.0's globs give it (index.Di8au7q4.js:3653, 6333,
# 6622), typecheck even when off, else runs as a test. The floor is report's. vitest globs
# from the root left once args (:3741) and plugins are laid over the config (:8796).
VITEST_CONFIG = r"""import { readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
const vitest = createRequire(%(vitest)s);
const root = %(root)s;
const files = %(files)s;
export default async (env) => {
  const config = { ...(await (typeof base === 'function' ? base(env) : base)) };
  const test = config.test ?? {};
  const refuse = (why) => {
    writeFileSync(%(refused)s, why);
    throw new Error(`test-ratchet run: ${why}`);
  };
  if (test.projects || test.workspace) {
    refuse("the repository's vitest config sets test.projects, whose own include a shard"
      + ' cannot cut to its files');
  }
  const stated = resolve(test.root || config.root || '');
  const check = (final) => {
    if (resolve(final.root) !== stated) {
      refuse(`vitest's root is ${final.root}, moved by input args or a plugin from the ${stated}`
        + " its config states, which each shard file's mode was read from: set root in the"
        + " repository's vitest config instead");
    }
    const dir = resolve(final.test.dir || final.root);
    if (dir !== resolve(root)) {
      refuse(`vitest's test dir is ${dir}, moved by a plugin from the ${resolve(root)}`
        + " the action sets, which the shard's files are named from");
    }
  };
  config.plugins = [...(config.plugins ?? []), { name: 'test-ratchet-run', enforce: 'post',
    configResolved: { order: 'post', handler: check } }];
  const { glob, escapePath } = vitest('tinyglobby');
  const defaults = vitest('vitest/config').configDefaults;
  const checker = { ...defaults.typecheck, ...test.typecheck };
  const exclude = test.exclude ?? defaults.exclude;
  const cwd = resolve(root, test.dir || test.root || config.root || '');
  const held = async (include, ignore) => new Set((await glob(include, {
    dot: true, cwd, ignore, expandDirectories: false,
  })).map((file) => resolve(cwd, file).replaceAll('\\', '/')));
  const [run, source, typed] = await Promise.all([held(test.include ?? defaults.include, exclude),
    held(test.includeSource ?? [], exclude), held(checker.include, checker.exclude)]);
  const modes = files.map((file) => {
    const path = `${root}/${file}`;
    const found = [run.has(path), source.has(path)
      && readFileSync(path, 'utf-8').includes('import.meta.vitest'), typed.has(path)];
    return found.some(Boolean) ? found : [true, false, false];
  });
  const escape = %(escape)s;
  const exact = (mode) => files.filter((_, at) => modes[at][mode]).map(escape);
  config.test = { ...test, include: exact(0), includeSource: exact(1),
                  typecheck: { ...test.typecheck, include: exact(2) },
                  coverage: { ...test.coverage, thresholds: {} } };
  return config;
};
"""
# vitest's package.json and bin, then @vitest/coverage-v8's package.json, from the repository.
NODE = ("const r = p => { try { return require.resolve(p, { paths: [process.argv[1]] }); }"
        " catch { return ''; } };"
        " const v = r('vitest/package.json');"
        " console.log(JSON.stringify([process.versions.node, v, v && require('path').join(v, '..',"
        " require(v).bin.vitest), r('@vitest/coverage-v8/package.json')]));")
# run() takes each file as a path, where `node --test <path>` reads it as a glob. Node 22's junit
# reporter names no case's file, so this one writes it from the events. A test child inherits
# the driver's own node options, -e among them, so the driver is a file.
NODE_TEST = r"""import { createWriteStream, readFileSync } from 'node:fs';
import { run } from 'node:test';
import { spec } from 'node:test/reporters';
const [list, report] = process.argv.slice(2);
const text = (value) => String(value)
  .replace(/[^\t\n\r\x20-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]/gu, '')
  .replace(/[&<>"\t\n\r]/g, (c) => `&#${c.charCodeAt(0)};`);
async function* junit(events) {
  yield '<?xml version="1.0" encoding="utf-8"?>\n<testsuites>\n';
  // A test's children report before it: had[n], the test at nesting n reported one.
  const had = [];
  for await (const { type, data } of events) {
    if (type !== 'test:pass' && type !== 'test:fail') continue;
    const parent = had[data.nesting];
    [had[data.nesting], had[data.nesting - 1]] = [false, true];
    // A case is a leaf test, or a suite that failed with no test inside to say so.
    if (!parent && (data.details.type !== 'suite' || type === 'test:fail')) {
      const end = data.skip !== undefined || data.todo !== undefined ? '<skipped/>'
        : type === 'test:fail' ? `<failure message="${text(data.details.error.message)}"/>` : '';
      yield `<testcase name="${text(data.name)}" file="${text(data.file)}"`
        + ` time="${data.details.duration_ms / 1000}">${end}</testcase>\n`;
    }
  }
  yield '</testsuites>\n';
}
// Failed until a summary says otherwise, so a Node without test:summary fails closed.
process.exitCode = 1;
// Input deadline's interrupt ends the run as a whole, so the report is still complete XML.
const stop = new AbortController();
for (const name of ['SIGINT', 'SIGBREAK']) process.once(name, () => stop.abort());
const stream = run({ files: JSON.parse(readFileSync(list, 'utf-8')), signal: stop.signal });
// node --test's status, from the last summary, the whole run's: a failing todo test fires
// test:fail and fails nothing.
stream.on('test:summary', (summary) => { process.exitCode = summary.success ? 0 : 1; });
stream.compose(spec).pipe(process.stdout);
stream.compose(junit).pipe(createWriteStream(report));
"""
RUNNERS = ('pytest', 'vitest', 'node')
REFUSED = {'source': 'input javascript narrows its coverage report',
           'args': "it takes no options and runs exactly the shard's files"}


GRACE = 30  # seconds interrupted tests get to write their reports before they are killed


class Missing(Exception):
    """A package the runner needs is not installed: the run fails (exit 1) naming it."""


def _input(name: str) -> str:
    return os.environ.get(f'TEST_RATCHET_{name}', '').strip()


class Deadline:
    """Input deadline: the time the tests still running are interrupted, so the reports they wrote
    are uploaded before the step's own limit ends every step of the action at once."""

    def __init__(self) -> None:
        self.minutes = _input('DEADLINE')
        self.at: Optional[float] = None
        self.cut = False
        if self.minutes:
            try:
                minutes = float(self.minutes)
            except ValueError:
                minutes = math.nan
            if not 0 < minutes < math.inf:
                raise ConfigError('input deadline must be a positive number of minutes, got'
                                  f' {self.minutes!r}')
            # The step's shell counts its own seconds from when the step started.
            started = time.monotonic() - float(os.environ.get('TEST_RATCHET_ELAPSED') or 0)
            self.at = started + minutes * 60

    def run(self, command: List[str], repo: Path, env: Mapping[str, str]) -> int:
        """The tests' exit status, `command` run in its own process group when a deadline is set,
        interrupted at it and killed GRACE seconds later."""
        if self.at is None:
            return subprocess.run(command, cwd=repo, env=env, check=False).returncode
        if time.monotonic() >= self.at:
            self.cut = True
            return 1
        if sys.platform == 'win32':
            tests = subprocess.Popen(command, cwd=repo, env=env,
                                     creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        else:
            tests = subprocess.Popen(command, cwd=repo, env=env, start_new_session=True)
        with tests:
            try:
                return tests.wait(timeout=self.at - time.monotonic())
            except subprocess.TimeoutExpired:
                self.cut = True
            print(f'test-ratchet run: input deadline {self.minutes} reached, interrupting the'
                  ' tests', flush=True)
            if sys.platform == 'win32':
                tests.send_signal(signal.CTRL_BREAK_EVENT)  # pylint: disable=no-member
            else:
                os.killpg(tests.pid, signal.SIGINT)
            try:
                returncode = tests.wait(timeout=GRACE)
            except subprocess.TimeoutExpired:
                # shortcut: on Windows this ends the runner's process alone, not its children.
                tests.kill()
                returncode = tests.wait()
        if sys.platform != 'win32':
            # Children that outlived the runner would compete with the conversion and upload.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(tests.pid, signal.SIGKILL)
        return returncode


def _cell(version: str) -> str:
    cell = _input('CELL')
    if '\n' in cell:
        raise ConfigError(f'input cell names one cell, got {cell!r}')
    runner_os = os.environ.get('RUNNER_OS') or platform.system()
    return cell or f'{runner_os}-{".".join(version.split(".")[:2])}'


def child_env(added: Mapping[str, str]) -> Dict[str, str]:
    """This step's environment without the measurers a parent armed, plus `added`."""
    env = {key: value for key, value in os.environ.items()
           if key not in (*MEASURERS, 'TEST_RATCHET_ELAPSED') and not key.startswith('COV_CORE_')}
    if os.name == 'nt':
        # Set by the step's Git Bash; with it, the <msystem>\bin git leaves Git's tools off PATH.
        env.pop('MSYSTEM', None)
    env.update(added)
    return env


FAILURES = {
    4: "pytest exited 4, a usage or configuration error: check input args, the repository's"
       ' pytest configuration and its conftest files',
    5: 'pytest exited 5, no tests were collected: check input args'}


def _args() -> List[str]:
    try:
        return shlex.split(_input('ARGS'))
    except ValueError as error:
        raise ConfigError(f'input args cannot be split as shell words: {error}') from None


def _listed(name: str) -> List[str]:
    return [item.strip() for item in _input(name).split(',') if item.strip()]


def _node(repo: Path, runner: str) -> Tuple[str, str, str]:
    """node's version and the repository's vitest package.json and entry, checked before
    anything runs; runner node needs only the version."""
    try:
        found = subprocess.run(['node', '-e', NODE, str(repo)], capture_output=True, text=True,
                               check=False)
    except OSError as error:
        raise ConfigError(f'input runner {runner} needs node on PATH: {error}') from None
    try:
        version, package, vitest, coverage = json.loads(found.stdout)
    except ValueError:
        said = (found.stderr or found.stdout).strip()[-300:]
        named = f'the vitest packages of {repo}' if runner == 'vitest' else 'its version'
        raise ConfigError(f'node exited {found.returncode} without naming {named}: {said!r}') \
            from None
    for name, path in (('vitest', package), ('@vitest/coverage-v8', coverage)):
        if not path and runner == 'vitest':
            raise Missing(f'input runner vitest needs the package {name}, which node cannot'
                          f' resolve from {repo}: install it in the repository')
    return version, package, vitest


def _uri(path: PurePath) -> str:
    """A file URL for an absolute POSIX or Windows path, whichever OS runs this."""
    posix = path.as_posix()
    return 'file://' + ('' if posix.startswith('/') else '/') + quote(posix, safe='/:')


def vitest_config(repo: PurePath, base: Optional[PurePath], package: PurePath,
                  files: List[str], refused: PurePath, windows: bool = os.name == 'nt') -> str:
    """The config vitest runs with: `base` is the repository's own config file, if any."""
    # tinyglobby's own escape on Windows, where a name holds no backslash; elsewhere every
    # glob character, and the backslash that escape leaves alone before one.
    escape = 'escapePath' if windows else r"(file) => file.replace(/[\\()[\]{}*?|!+@]/g, '\\$&')"
    return ((f'import base from {json.dumps(_uri(base))};\n' if base else 'const base = {};\n')
            + VITEST_CONFIG % {'vitest': json.dumps(_uri(package)), 'escape': escape,
                               'root': json.dumps(repo.as_posix()), 'files': json.dumps(files),
                               'refused': json.dumps(str(refused))})


def _vitest(repo: Path, files: List[str], work: Path, env: Mapping[str, str],
            node: Tuple[str, str, str], deadline: Deadline) -> Tuple[int, Path, str]:
    base = next((repo / name for name in VITEST_CONFIGS if (repo / name).is_file()), None)
    (work / 'vitest.config.mjs').write_text(
        vitest_config(repo, base, Path(node[1]), files, work / 'refused'), encoding='utf-8')
    report, extra = work / 'vitest-coverage', _args()
    command = ['node', node[2], 'run', f'--config={work / "vitest.config.mjs"}', f'--dir={repo}',
               '--coverage.enabled', '--coverage.provider=v8', '--coverage.reportOnFailure',
               *[f'--coverage.include={glob}' for glob in _listed('SOURCE')],
               '--coverage.reporter=cobertura', f'--coverage.reportsDirectory={report}',
               '--reporter=default', '--reporter=junit',
               f'--outputFile.junit={work / "junit.xml"}', *extra]
    print('test-ratchet run: ' + shlex.join(command), flush=True)
    returncode = deadline.run(command, repo, env)
    if (work / 'refused').exists():
        raise ConfigError((work / 'refused').read_text(encoding='utf-8'))
    if not (work / 'junit.xml').exists():
        # vitest refuses its command line, a repeated single-valued option among them, unstarted.
        return returncode, report / 'cobertura-coverage.xml', (
            f'vitest exited {returncode} before running: check input args, which cannot repeat'
            " --config, --dir or the coverage options the action sets, and the repository's"
            ' vitest configuration')
    if extra and '<testcase' not in (work / 'junit.xml').read_text(encoding='utf-8'):
        ghio.warning(f'input args {shlex.join(extra)} left none of the shard\'s files to run')
    return returncode, report / 'cobertura-coverage.xml', ''


def _pytest(repo: Path, files: List[str], work: Path, env: Mapping[str, str],
            deadline: Deadline) -> Tuple[int, Path, str]:
    extra = _args()
    sources = _listed('SOURCE')
    (work / 'files.txt').write_text(''.join(path + '\n' for path in files), encoding='utf-8')
    # Coverage lays this over the repository's config (config.py, COVERAGE_FORCE_CONFIG).
    # shortcut: it replaces a repository's [run] patch, reaches coverage the tests run, and is
    # all concurrency = multiprocessing children read; merge configs if a repository needs it.
    # A Pool worker ended by terminate(), the with exit too, is unmeasured (close() and join()
    # measure it): the sigterm setting that saves it can hang such a pool.
    (work / 'patch.ini').write_text(PATCH, encoding='utf-8')
    # A shard's coverage is partial, so the repository's fail_under is report's to apply.
    command = [sys.executable, '-c', BOOT, str(PLUGIN), '-p', 'test_ratchet_shard',
               f'--test-ratchet-shard={work / "files.txt"}', '-n', 'auto',
               *([f'--cov={root}' for root in sources] or ['--cov']), '--cov-fail-under=0',
               f'--cov-report=xml:{work / "coverage.xml"}', f'--junitxml={work / "junit.xml"}',
               '-o', 'junit_family=xunit1', *extra, f'@{work / "files.txt"}']
    env = dict(env, COVERAGE_FILE=str(work / '.coverage'),
               COVERAGE_FORCE_CONFIG=str(work / 'patch.ini'))
    print('test-ratchet run: ' + shlex.join(command), flush=True)
    returncode = deadline.run(command, repo, env)
    ignored = work / 'files.txt.ignored'
    if ignored.is_file():
        names = ', '.join(ignored.read_text(encoding='utf-8').splitlines())
        ghio.warning(f'input args names {names}: ignored, a shard runs exactly its files'
                     ' (-k narrows them)')
    return returncode, work / 'coverage.xml', FAILURES.get(returncode, '')


def _node_test(repo: Path, files: List[str], work: Path, env: Mapping[str, str],
               deadline: Deadline) -> Tuple[int, Path, str]:
    (work / 'files.json').write_text(json.dumps([str(repo / path) for path in files]),
                                     encoding='utf-8')
    (work / 'node-test.mjs').write_text(NODE_TEST, encoding='utf-8')
    command = ['node', str(work / 'node-test.mjs'), str(work / 'files.json'),
               str(work / 'junit.xml')]
    print('test-ratchet run: ' + shlex.join(command), flush=True)
    returncode = deadline.run(command, repo, env)
    if (work / 'junit.xml').is_file():
        return returncode, work / 'coverage.xml', ''
    # Not even the report's first line: no test ran, whatever node's status.
    return returncode or 1, work / 'coverage.xml', (
        f"node exited {returncode} before running the shard's tests: check the node on PATH,"
        " which needs node:test's run(), and NODE_OPTIONS")


def _write(path: Path, lines: cobertura.Lines) -> None:
    if lines:
        path.write_text(cobertura.dump(lines), encoding='utf-8')


def run() -> None:
    temp = os.environ.get('RUNNER_TEMP')
    if not temp:
        raise ConfigError('RUNNER_TEMP is not set: run this inside a GitHub Actions step')
    runner = _input('RUNNER')
    if runner not in RUNNERS:
        raise ConfigError(f'input runner must be {", ".join(RUNNERS[:-1])} or {RUNNERS[-1]},'
                          f' got {runner!r}')
    for name, why in REFUSED.items() if runner == 'node' else ():
        if _input(name.upper()):
            raise ConfigError(f'input {name} is not taken by runner node: {why}')
    code_only, any_character = flag('javascript-code-only'), flag('javascript-any-character')
    all_files = flag('javascript-all-files')
    pattern = _input('JAVASCRIPT_DATA_LINES')
    try:
        data = re.compile(pattern) if pattern else None
    except re.error as error:
        raise ConfigError(f'input javascript-data-lines is not a regular expression: {error}') \
            from None
    deadline = Deadline()
    repo = repository_root()
    node = _node(repo, runner) if runner != 'pytest' else None
    cell = _cell(node[0] if node else platform.python_version())
    shard: Optional[str] = None
    if _input('SHARD'):
        shard = '{}/{}'.format(*split.parse_shard(_input('SHARD')))
    files = split.shard_files(repo, os.environ.get('TEST_RATCHET_TESTS', ''),
                              _input('TIMES') or None, cell, shard or '1/1')
    include = _listed('JAVASCRIPT')
    kept = set(split.match(split.parse_patterns('\n'.join(include), 'javascript'),
                           split.tracked_files(repo), 'javascript')) if include else None
    if all_files and kept is None:
        raise ConfigError('input javascript-all-files needs input javascript to name the files')
    sources = split.match(split.parse_patterns(_input('C'), 'c'), split.tracked_files(repo),
                          'c') if _input('C') else []
    profiles = repo / _input('C_PROFILES')
    if _input('C_PROFILES') and not sources:
        raise ConfigError('input c-profiles needs input c to name the sources')
    if sources and not profiles.is_dir():
        raise ConfigError(f'input c-profiles {profiles} is not a directory')
    binaries = [str(repo / line.strip()) for line in _input('C_BINARIES').splitlines()
                if line.strip()]
    if binaries and not sources:
        raise ConfigError('input c-binaries needs input c to name the sources')
    for binary in binaries:
        if not os.path.isfile(binary):
            raise ConfigError(f'input c-binaries {binary} is not a file')
    name = _input('NAME') or f'{cell}-{shard.replace("/", "_") if shard else "all"}'
    top = Path(tempfile.mkdtemp(prefix='test-ratchet-run-', dir=temp))
    artifact, work = top / 'artifact', top / 'work'
    node_dumps, browser_dumps, shell_logs = work / 'node-v8', work / 'browser-v8', work / 'shell'
    for directory in (artifact, node_dumps, browser_dumps):
        directory.mkdir(parents=True)
    added = {'NODE_V8_COVERAGE': str(node_dumps), 'TEST_RATCHET_V8_DIR': str(browser_dumps)}
    shell = os.environ.get('TEST_RATCHET_SHELL', '')
    try:
        armed = shellcov.arm(shell_logs, os.environ) if shell.strip() else {}
        scripts = split.match(split.parse_patterns(shell, 'shell'), split.tracked_files(repo),
                              'shell') if armed else []
        added.update(armed)
        if sources:
            ccov.reset(profiles, binaries)
        if binaries:
            # %m: one profile per binary, which each process merges its counts into.
            added['LLVM_PROFILE_FILE'] = str(profiles / '%m.profraw')
        print(f'test-ratchet run: cell {cell}, shard {shard or "all"}: ' + ', '.join(files),
              flush=True)
        env = child_env(added)
        returncode, report, meaning = (
            _pytest(repo, files, work, env, deadline) if node is None
            else _vitest(repo, files, work, env, node, deadline) if runner == 'vitest'
            else _node_test(repo, files, work, env, deadline))
    finally:
        shellcov.disarm()
    unread: List[str] = []
    measured: cobertura.Lines = {}
    try:
        measured = cobertura.parse(report, repo) if report.is_file() else {}
    except ConfigError as error:
        unread.append(str(error))
    from_node = sorted(node_dumps.glob('*.json'))
    dumps = from_node + sorted(browser_dumps.glob('*.json'))
    javascript = v8.convert(dumps, repo, unread, code_only, kept, data, any_character, from_node) \
        if dumps else {}
    _write(artifact / 'coverage-python.xml', {} if node else measured)
    javascript = cobertura.merge([measured, javascript]) if node else javascript
    javascript = javascript if kept is None else \
        {path: hits for path, hits in javascript.items() if path in kept}
    if all_files and kept is not None:
        javascript.update(v8.unloaded(repo, kept - set(javascript), code_only, unread))
    _write(artifact / 'coverage-javascript.xml', javascript)
    try:
        _write(artifact / 'coverage-shell.xml', shellcov.collect(repo, shell, shell_logs, scripts))
    except ConfigError as error:
        unread.append(str(error))
    try:
        _write(artifact / 'coverage-c.xml',
               ccov.collect(repo, profiles, sources, binaries) if sources else {})
    except ConfigError as error:
        unread.append(str(error))
    # vitest creates its report as it starts, so a run that dies early leaves it empty.
    if (work / 'junit.xml').is_file() and (work / 'junit.xml').stat().st_size:
        try:
            (artifact / 'junit.xml').write_text(junit.rewrite(work / 'junit.xml', files),
                                                encoding='utf-8')
        except ConfigError as error:
            unread.append(str(error))
    passed = returncode == 0 and not unread and not deadline.cut
    failed = [f'the shard was cut at input deadline {deadline.minutes} minutes, its tests'
              ' unfinished: the reports they wrote by then are in the uploaded artifact'] \
        if deadline.cut else [] if returncode == 0 else [
            meaning or 'the tests failed: their reports are in the uploaded artifact']
    manifest = {'schema_version': 1, 'runner': runner, 'cell': cell, 'shard': shard,
                'files': files, 'passed': passed}
    (artifact / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n',
                                            encoding='utf-8')
    ghio.set_output('name', 'test-ratchet-' + re.sub(r'[^A-Za-z0-9._-]', '_', name))
    ghio.set_output('dir', str(artifact))
    ghio.set_output('passed', 'true' if passed else 'false')
    ghio.set_output('failure', ghio.escape('; '.join(failed + unread)))


def main() -> int:
    try:
        run()
    except ConfigError as error:
        print(f'test-ratchet run: {error}', file=sys.stderr)
        return 2
    except Missing as error:
        print(f'test-ratchet run: {error}', file=sys.stderr)
        return 1
    return 0
