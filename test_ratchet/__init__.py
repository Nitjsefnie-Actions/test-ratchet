import os
import sys
import time
from typing import List, Optional


class ConfigError(Exception):
    pass


def pauses() -> List[Optional[float]]:
    """Seconds before each further try, then None for the last."""
    found = os.environ.get('TEST_RATCHET_PAUSES')
    return [*map(float, (found if found is not None else '5 10 20 40').split()), None]


def wait(pause: float, what: str, why: str) -> None:
    print(f'test-ratchet: {what} failed, trying again in {pause:g} s: {why}', file=sys.stderr,
          flush=True)
    time.sleep(pause)
