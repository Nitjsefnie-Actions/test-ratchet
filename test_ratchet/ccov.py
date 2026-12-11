"""C and C++ line hits from gcov: the notes (.gcno) of a gcc --coverage build and the counts
(.gcda) its tests write."""
import json
import os
import subprocess
from pathlib import Path
from typing import List, Sequence, Set, Union

from test_ratchet import ConfigError, ghio, paths
from test_ratchet.cobertura import Lines, merge


def reset(profiles: Union[str, Path]) -> None:
    """Remove the counts written before the tests."""
    for counts in sorted(Path(profiles).rglob('*.gcda')):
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


def collect(repo: Union[str, Path], profiles: Union[str, Path], files: Sequence[str]) -> Lines:
    """Hits of `files` the .gcno under `profiles` measure; a unit no test ran counts 0."""
    notes = sorted(str(path.resolve()) for path in Path(profiles).rglob('*.gcno'))
    if not notes:
        raise ConfigError(f'input c-profiles {profiles} holds no .gcno file: build the sources'
                          ' with gcc --coverage before the tests run')
    try:
        done = subprocess.run(['gcov', '--json-format', '--stdout', *notes], cwd=profiles,
                              capture_output=True, text=True, check=False)
    except OSError as error:
        raise ConfigError(f'input c needs gcov on PATH: {error}') from None
    if done.returncode:
        said = done.stderr.strip()[-300:]
        raise ConfigError(f'gcov exited {done.returncode} reading the .gcno files under'
                          f' {profiles}: {said!r}')
    wanted = set(files)
    lines = merge(_reports(done.stdout, profiles, str(repo), wanted))
    missed = sorted(wanted - set(lines))
    if missed:
        ghio.warning('input c matches files no .gcno under c-profiles measures: '
                     + ', '.join(missed))
    return lines
