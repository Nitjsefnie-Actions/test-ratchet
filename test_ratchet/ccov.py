"""Line hits from gcov's .gcno and .gcda files, or llvm-cov's binaries and .profraw."""
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Sequence, Set, Union

from test_ratchet import ConfigError, ghio, paths
from test_ratchet.cobertura import Lines, merge


def reset(profiles: Union[str, Path], binaries: Sequence[str] = ()) -> None:
    """Remove the counts written before the tests."""
    for counts in sorted(Path(profiles).rglob('*.profraw' if binaries else '*.gcda')):
        try:
            counts.unlink()
        except OSError as error:
            raise ConfigError(f'cannot remove {counts} before the tests run: {error}') from None


def _reports(output: str, profiles: Union[str, Path], repo: str,
             wanted: Set[str]) -> List[Lines]:
    """Per unit, the hits of the `wanted` files; a line repeated takes its most hits."""
    reports = []
    try:
        for unit in (json.loads(line) for line in output.splitlines() if line.strip()):
            where = str(unit.get('current_working_directory') or profiles)
            report: Lines = {}
            for source in unit['files']:
                name = paths.repo_relative(os.path.realpath(os.path.join(where, source['file'])),
                                           repo)
                hits = report.setdefault(name, {}) if name in wanted else {}
                for line in source['lines']:
                    number, count = int(line['line_number']), int(line['count'])
                    hits[number] = max(count, hits.get(number, 0))
            reports.append(report)
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise ConfigError(f'gcov wrote output that is not a --json-format report: {error!r}') \
            from None
    return reports


def _tool(command: List[str], where: Union[str, Path], reading: str, needs: str = 'c') -> str:
    """The output of `command`, which input `needs` needs, run in `where`."""
    try:
        done = subprocess.run(command, cwd=where, capture_output=True, text=True, check=False)
    except OSError as error:
        raise ConfigError(f'input {needs} needs {command[0]} on PATH: {error}') from None
    if done.returncode:
        said = done.stderr.strip()[-300:]
        raise ConfigError(f'{command[0]} exited {done.returncode} reading {reading}: {said!r}')
    return done.stdout


def _lcov(output: str, profiles: Union[str, Path], repo: str, wanted: Set[str]) -> Lines:
    """Hits of the `wanted` files in lcov; a line repeated takes its most hits."""
    report: Lines = {}
    hits: Dict[int, int] = {}
    try:
        for line in output.splitlines():
            if line.startswith('SF:'):
                name = paths.repo_relative(os.path.realpath(os.path.join(profiles, line[3:])),
                                           repo)
                hits = report.setdefault(name, {}) if name in wanted else {}
            elif line.startswith('DA:'):
                number, count = (int(field) for field in line[3:].split(',')[:2])
                hits[number] = max(count, hits.get(number, 0))
    except ValueError as error:
        raise ConfigError(f'llvm-cov wrote output that is not an lcov report: {error!r}') \
            from None
    return report


def llvm(repo: str, where: Union[str, Path], wanted: Set[str], binaries: Sequence[str],
         profiles: Union[str, Path], needs: str = 'c', tools: str = '') -> Lines:
    """Hits of the `wanted` files the coverage mapping of `binaries` measures, a relative source
    read from `where`; `tools` is the directory of the LLVM tools, '' for PATH."""
    raw = sorted(str(path.resolve()) for path in Path(profiles).rglob('*.profraw'))
    with tempfile.TemporaryDirectory() as scratch:
        # Without a .profraw, this one alone makes every line 0.
        empty, merged = Path(scratch, 'empty.proftext'), Path(scratch, 'merged.profdata')
        empty.write_text('', encoding='utf-8')
        _tool([os.path.join(tools, 'llvm-profdata'), 'merge', '-sparse', '-o', str(merged),
               str(empty), *raw], where, f'the raw profiles under {profiles}', needs)
        output = _tool([os.path.join(tools, 'llvm-cov'), 'export', '-format=lcov',
                        f'-instr-profile={merged}', binaries[0],
                        *(f'-object={binary}' for binary in binaries[1:])], where,
                       'the binaries ' + ('input c-binaries names' if needs == 'c'
                                          else 'cargo built'), needs)
    return _lcov(output, where, repo, wanted)


def collect(repo: Union[str, Path], profiles: Union[str, Path], files: Sequence[str],
            binaries: Sequence[str] = ()) -> Lines:
    """Hits of `files` the .gcno under `profiles`, or the coverage mapping of `binaries`,
    measure; a unit no test ran counts 0."""
    wanted = set(files)
    if binaries:
        lines = llvm(str(repo), profiles, wanted, binaries, profiles)
        measures = 'no binary c-binaries names'
    else:
        notes = sorted(str(path.resolve()) for path in Path(profiles).rglob('*.gcno'))
        if not notes:
            raise ConfigError(f'input c-profiles {profiles} holds no .gcno file: build the'
                              ' sources with gcc --coverage before the tests run')
        output = _tool(['gcov', '--json-format', '--stdout', *notes], profiles,
                       f'the .gcno files under {profiles}')
        lines = merge(_reports(output, profiles, str(repo), wanted))
        measures = 'no .gcno under c-profiles'
    missed = sorted(wanted - set(lines))
    if missed:
        ghio.warning(f'input c matches files {measures} measures: ' + ', '.join(missed))
    return lines
