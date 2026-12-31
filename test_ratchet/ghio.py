"""Step outputs, step summaries and log annotations for every entry point."""
import os
import re
import sys
import time
import uuid
from typing import List, Optional, TextIO

from test_ratchet import ConfigError


def _append(variable: str, text: str) -> None:
    path = os.environ.get(variable)
    if not path:
        raise ConfigError(f'{variable} is not set: run this inside a GitHub Actions step')
    with open(path, 'a', encoding='utf-8') as handle:
        handle.write(text)


def set_output(name: str, value: str) -> None:
    if '\n' in value or '\r' in value:
        delimiter = f'ghadelimiter_{uuid.uuid4()}'
        _append('GITHUB_OUTPUT', f'{name}<<{delimiter}\n{value}\n{delimiter}\n')
    else:
        _append('GITHUB_OUTPUT', f'{name}={value}\n')


def add_summary(markdown: str) -> None:
    _append('GITHUB_STEP_SUMMARY', markdown if markdown.endswith('\n') else markdown + '\n')


def escape(message: str) -> str:
    """`message` as one workflow command's text: a line break cannot start another."""
    return message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def _annotate(kind: str, message: str) -> None:
    print(f'::{kind}::{escape(message)}', flush=True)


def notice(message: str) -> None:
    _annotate('notice', message)


def warning(message: str) -> None:
    _annotate('warning', message)


def log(message: str, file: Optional[TextIO] = None) -> None:
    """The runner runs `::` opening a line and `##[` anywhere."""
    print(re.sub(r'[\r\n]', ' ', message).replace('##[', '## ['), file=file, flush=True)


def pauses() -> List[Optional[float]]:
    """Seconds before each further try, then None for the last."""
    found = os.environ.get('TEST_RATCHET_PAUSES')
    return [*map(float, (found if found is not None else '5 10 20 40').split()), None]


def wait(pause: float, what: str, why: str) -> None:
    log(f'test-ratchet: {what} failed, trying again in {pause:g} s: {why}', sys.stderr)
    time.sleep(pause)
