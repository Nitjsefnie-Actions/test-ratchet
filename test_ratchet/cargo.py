"""Runner cargo: the tests of a shard's packages, each named by its Cargo.toml, run by the
repository's own cargo and read from what cargo prints."""
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Sequence, Set, Tuple

from test_ratchet import ConfigError, ccov, cobertura, junit, paths

WRAPPER = Path(__file__).with_name('rustc_wrapper.sh')
INSTRUMENT = '-Cinstrument-coverage'
SELECTS = re.compile(r'-p.*|--(package|workspace|all|exclude|manifest-path)(=.*)?')
RESOLVES = ('--all-features', '--no-default-features', '--locked', '--offline', '--frozen')
# Shows and keeps a command's output, each line after the second it came. It leaves input
# deadline's interrupt to the command.
TEE = r"""import signal, subprocess, sys, time
signal.signal(signal.SIGINT, lambda *_: None)
with open(sys.argv[1], 'w', encoding='utf-8', newline='\n') as kept, subprocess.Popen(
        sys.argv[2:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
    for line in child.stdout:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        text = line.decode('utf-8', 'replace').rstrip('\r\n')
        print(time.monotonic(), text, file=kept, flush=True)
    print(time.monotonic(), file=kept)
raise SystemExit(child.returncode and 1)
"""
COLOUR = re.compile(r'\x1b\[[0-9;]*m')
RUNNING = re.compile(r'\s*Running (?:.*\()?(.+?)\)?')
DOCTESTS = re.compile(r'\s*Doc-tests (\S+)')
# Not anchored: a test's child process can write before it on its line.
CASE = re.compile(r'test (\S.*?)(?: - (?:should panic|compile fail|compile))? \.\.\. ?(.*)')
RESULT = re.compile(r'test result: \S+ (\d+) passed; (\d+) failed; (\d+) ignored')
FAILED = re.compile(r'error: (?:doc)?test failed')
ENDED = re.compile(r'error: \d+ targets? failed')
Run = Callable[..., int]


class Workspace(NamedTuple):
    root: str
    packages: Dict[str, str]  # Cargo.toml -> what --package takes
    features: List[str]  # what the whole workspace turns on in them, as --features takes it
    documented: Dict[str, str]  # library crate -> Cargo.toml
    tools: str  # the directory of its toolchain's LLVM tools, '' for PATH


class Section(NamedTuple):
    """What cargo printed while one test executable, or one crate's doctests, ran."""
    manifest: str
    target: str
    seconds: float
    lines: List[str]
    last: bool


def output(command: Sequence[str], where: str) -> str:
    """The standard output of a command of the toolchain `where` selects."""
    try:
        done = subprocess.run(command, cwd=where, capture_output=True, text=True, check=False)
    except OSError as error:
        raise ConfigError(f'input runner cargo needs {command[0]} on PATH: {error}') from None
    if done.returncode:
        raise ConfigError(f'{" ".join(command)} exited {done.returncode} in {where}:'
                          f' {done.stderr.strip()[-300:]!r}')
    return done.stdout


def version(repo: Path) -> str:
    return output(['rustc', '--version'], str(repo)).split()[1]


def arguments(extra: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Input args as cargo test takes them: cargo's own, and after a -- the test executables'."""
    cut = extra.index('--') if '--' in extra else len(extra)
    for argument in extra[:cut]:
        if SELECTS.fullmatch(argument):
            raise ConfigError(f'input args holds {argument}, but the shard chooses the packages:'
                              ' leave one out with !<its Cargo.toml> in input tests')
    return list(extra[:cut]), list(extra[cut + 1:])


def _tools(root: str) -> str:
    """Where the toolchain's own LLVM tools are, whose version its raw profiles need."""
    beside = Path(output(['rustc', '--print', 'target-libdir'], root).strip()).with_name('bin')
    names = ('llvm-profdata', 'llvm-cov')
    if all((beside / name).is_file() for name in names):
        return str(beside)
    if all(map(shutil.which, names)):
        return ''
    raise ConfigError(f'input rust needs the LLVM tools of the toolchain {root} uses: run'
                      ' "rustup component add llvm-tools" there before this action')


def _metadata(manifest: Path, options: Sequence[str]) -> Any:
    """What cargo resolves for the workspace of `manifest` under cargo test's `options`."""
    where, kept, left = str(manifest.parent), [], iter(options)
    platform = re.findall(r'^host: (.+)$', output(['rustc', '-vV'], where), re.M)[0]
    for option in left:
        name, _, value = option.partition('=')
        if re.match('-F.', option):
            name, value = '-F', option[2:].lstrip('=')
        if name == '--target':
            platform = value or next(left, '')
        elif name in ('-F', '--features'):
            kept.append('--features=' + (value or next(left, '')))
        elif name in RESOLVES:
            kept.append(name)
    return json.loads(output(
        ['cargo', 'metadata', '--format-version=1', f'--manifest-path={manifest}',
         f'--filter-platform={platform}', *kept], where))


def workspaces(repo: Path, files: Sequence[str], options: Sequence[str],
               measured: bool) -> List[Workspace]:
    found, left = [], list(files)
    while left:
        data = _metadata(repo / left[0], options)
        members = {str(paths.repo_relative(package['manifest_path'], str(repo))): package
                   for package in data['packages'] if package['id'] in data['workspace_members']}
        mine = [name for name in left if name in members]
        if left[0] not in mine:
            raise ConfigError(f'input tests matches {left[0]}, which holds no package: leave it out'
                              f' with !{left[0]}')
        root = data['workspace_root']
        turned_on = {node['id']: node['features'] for node in data['resolve']['nodes']}
        found.append(Workspace(
            # Cargo before 1.77 takes no id as --package.
            root, {name: members[name]['id'] if '#' in members[name]['id'] else
                   members[name]['name'] for name in mine},
            # Else what a package's tests see would hang on the packages sharing its shard.
            [f'{members[name]["name"]}/{feature}' for name in mine
             for feature in turned_on[members[name]['id']]],
            {target['name'].replace('-', '_'): name for name in mine
             for target in members[name]['targets'] if target.get('doctest')},
            _tools(root) if measured else ''))
        left = [name for name in left if name not in members]
    return found


def _built(messages: Path, repo: Path, files: Mapping[str, str]) \
        -> Tuple[Dict[str, Tuple[str, str]], List[str]]:
    """Each test executable's package and target by its file name, and every file built whose
    coverage mapping counts."""
    tests, objects = {}, []
    for line in messages.read_text(encoding='utf-8').splitlines():
        message = json.loads(line) if line.startswith('{') else {}
        if message.get('reason') != 'compiler-artifact':
            continue
        name, program = paths.repo_relative(message['manifest_path'], str(repo)), \
            message['executable']
        if program and message['profile']['test']:
            tests[os.path.basename(program)] = (str(name), message['target']['name'])
        # A library only doctests call is in no executable.
        objects += [program] if program else [path for path in message['filenames']
                                              if name in files and path.endswith('.rlib')]
    return tests, objects


def _build_seconds(builds: Path, repo: Path) -> Dict[str, float]:
    """Per Cargo.toml, the CPU time its test targets took to build, spread over the cores."""
    seconds: Dict[str, float] = {}
    for path in sorted(builds.iterdir()):
        lines = path.read_text(encoding='utf-8').splitlines()
        # A directory, the shell's own times, then its children's.
        for folder, _, times in zip(lines[::3], lines[1::3], lines[2::3]):
            name = str(paths.repo_relative(f'{folder}/Cargo.toml', str(repo)))
            seconds[name] = seconds.get(name, 0.0) + sum(
                int(minutes) * 60 + float(rest) for minutes, rest in
                re.findall(r'(\d+)m([\d.]+)s', times)) / (os.cpu_count() or 1)
    return seconds


def sections(kept: Path, tests: Mapping[str, Tuple[str, str]],
             documented: Mapping[str, str]) -> List[Section]:
    found: List[Tuple[Tuple[str, str], float, List[str]]] = []
    end = 0.0
    # Not read_text, which ends a line at a carriage return a test printed.
    for line in kept.read_bytes().decode('utf-8').split('\n')[:-1]:
        stamp, _, text = line.partition(' ')
        end, text = float(stamp), COLOUR.sub('', text)
        running, documents = RUNNING.fullmatch(text), DOCTESTS.fullmatch(text)
        started = tests.get(re.split(r'[\\/]', running[1])[-1]) if running else None
        if documents and documents[1].replace('-', '_') in documented:
            started = documented[documents[1].replace('-', '_')], 'doctests'
        if started:
            found.append((started, end, []))
        elif found:
            found[-1][2].append(text)
    ends = [start for _, start, _ in found[1:]] + [end]
    return [Section(*started, stop - start, lines, index == len(found))
            for index, ((started, start, lines), stop) in enumerate(zip(found, ends), 1)]


def cases(section: Section, cut: bool) -> List[Tuple[str, str]]:
    """Each test's name and status, passed, failed or ignored; `cut` when cargo failed."""
    names: Dict[str, str] = {}
    listed: Set[str] = set()
    counts, failed, ended = None, False, not (section.last and cut)
    for line in section.lines:
        case, result = CASE.search(line), RESULT.search(line)
        if result:
            counts, ended = sum(map(int, result.groups())), True
        elif FAILED.match(line):
            failed = True
        elif ENDED.match(line):
            ended = True
        elif case:
            names[case[1]] = case[2]
        elif line.startswith('    '):
            listed.add(line.strip())
    # A child process's output can part a status from its test: libtest lists the failed at the end.
    found = [(name, 'ignored' if said.startswith('ignored') else 'passed' if said == 'ok'
              or counts is not None and name not in listed and said != 'FAILED' else 'failed')
             for name, said in names.items()]
    if (failed or not ended) and not any(status == 'failed' for _, status in found):
        return found + [(section.target, 'failed')]
    # No test named: a target with its own main, or libtest told to be quiet.
    return found or ([] if counts == 0 else [(section.target, 'passed')])


def _suite(document: ET.Element, name: str, manifest: str, seconds: float,
           found: Sequence[Tuple[str, str]]) -> None:
    suite = ET.SubElement(document, 'testsuite', {
        'name': name, 'tests': str(len(found)), 'time': f'{seconds:.6f}',
        'failures': str(sum(status == 'failed' for _, status in found))})
    ran = sum(status != 'ignored' for _, status in found)
    for test, status in found:
        # libtest gives no test's own time, so each takes an equal share.
        case = ET.SubElement(suite, 'testcase', {
            'classname': name, 'name': test, 'file': manifest,
            'time': '0' if status == 'ignored' else f'{seconds / ran:.6f}'})
        if status != 'passed':
            ET.SubElement(case, 'skipped' if status == 'ignored' else 'failure',
                          {} if status == 'ignored' else {'message': 'see the job log'})


def _environment(env: Mapping[str, str], work: Path, measured: bool) \
        -> Tuple[Dict[str, str], List[str]]:
    """The environment cargo builds and runs the tests in, and its options for doctests."""
    env, options = dict(env), []
    (work / 'builds').mkdir()
    if os.name != 'nt':
        env.update(TEST_RATCHET_RUST_BUILDS=str(work / 'builds'),
                   TEST_RATCHET_RUST_COVERAGE='1' if measured else '',
                   TEST_RATCHET_RUSTC_WRAPPER=env.get('RUSTC_WORKSPACE_WRAPPER', ''),
                   RUSTC_WORKSPACE_WRAPPER=str(WRAPPER))
    if measured:
        # %m: one profile per executable, which each process merges its counts into.
        env['LLVM_PROFILE_FILE'] = str(work / 'profiles' / '%m.profraw')
        for name, between in (('CARGO_ENCODED_RUSTDOCFLAGS', '\x1f'), ('RUSTDOCFLAGS', ' ')):
            if env.get(name):
                env[name] += between + INSTRUMENT
                break
        else:
            options = ['--config', f'build.rustdocflags=["{INSTRUMENT}"]']
    return env, options


def run(repo: Path, spaces: Sequence[Workspace], extra: Tuple[List[str], List[str]], work: Path,
        env: Mapping[str, str], runs: Run, wanted: Sequence[str]) \
        -> Tuple[int, str, List[Tuple[Workspace, Path, List[str]]]]:
    """Build and run each workspace's tests with `runs`, their JUnit report written into `work`:
    the exit status, why a shard with no failed test failed, and what `coverage` reads."""
    status, why, measures = 0, '', []
    document = ET.Element('testsuites')
    for number, space in enumerate(spaces):
        folder = work / f'cargo-{number}'
        folder.mkdir()
        command = ['cargo', 'test', *(f'--package={spec}' for spec in space.packages.values()),
                   *(['--features=' + ','.join(space.features)] if space.features else []),
                   *extra[0]]
        own, options = _environment(env, folder, bool(wanted))
        print(f'test-ratchet run: cargo test of {len(space.packages)} packages in {space.root}',
              flush=True)
        with open(folder / 'messages', 'wb') as messages:
            code = runs([*command, '--no-run', '--message-format=json-render-diagnostics'],
                        Path(space.root), own, messages)
        if code:
            status, why = code, f'cargo exited {code} before the tests of {space.root} ran: they' \
                ' do not build, or input args is not what cargo test takes'
            continue
        tests, objects = _built(folder / 'messages', repo, space.packages)
        for manifest, seconds in sorted(_build_seconds(folder / 'builds', repo).items()):
            if manifest in space.packages:
                _suite(document, junit.BUILD, manifest, seconds,
                       [("the package's test targets", 'passed')])
        code = runs([sys.executable, '-I', '-c', TEE, str(folder / 'output'), *command,
                     '--no-fail-fast', *options, *(['--', *extra[1]] if extra[1] else [])],
                    Path(space.root), own)
        if wanted:
            measures.append((space, folder / 'profiles', objects))
        ran = sections(folder / 'output', tests, space.documented) \
            if (folder / 'output').is_file() else []
        for section in ran:
            _suite(document, f'{section.manifest} {section.target}', section.manifest,
                   section.seconds, cases(section, bool(code)))
        if tests and not ran and not code:
            code, why = 1, 'cargo named none of the test executables it ran, so no test is' \
                ' reported: take --quiet out of input args and the cargo configuration'
        status = status or code
    ET.ElementTree(document).write(work / 'junit.xml', encoding='utf-8', xml_declaration=True)
    return status, why, measures


def coverage(repo: Path, measures: Sequence[Tuple[Workspace, Path, List[str]]],
             wanted: Sequence[str]) -> cobertura.Lines:
    return cobertura.merge(ccov.llvm(str(repo), space.root, set(wanted), objects, profiles,
                                     'rust', space.tools)
                           for space, profiles, objects in measures if objects)
