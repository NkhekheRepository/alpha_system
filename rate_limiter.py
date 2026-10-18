import fcntl
import json
import os
import tempfile
import time
from pathlib import Path

import requests

DEFAULT_BUDGET_PER_MINUTE = 600
STATE_PATH = Path(os.environ.get('BINANCE_RATE_LIMIT_STATE', '/tmp/alpha_system_binance_rate_limit.json'))


class SharedRateLimiter:
    def __init__(self, path, capacity=DEFAULT_BUDGET_PER_MINUTE):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + '.lock')
        self.capacity = float(capacity)
        self.refill_per_second = self.capacity / 60.0
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read_state(self):
        try:
            with self.path.open() as fh:
                state = json.load(fh)
            return float(state.get('tokens', self.capacity)), float(state.get('updated', time.time()))
        except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
            return self.capacity, time.time()

    def _write_state(self, tokens):
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=self.path.name + '.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w') as fh:
                json.dump({'tokens': tokens, 'updated': time.time()}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    def acquire(self, weight=1, timeout=30):
        weight = float(weight)
        if weight <= 0:
            return
        if weight > self.capacity:
            raise ValueError(f'weight {weight} exceeds capacity {self.capacity}')
        deadline = time.monotonic() + timeout
        while True:
            with self.lock_path.open('a+') as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    tokens, updated = self._read_state()
                    now = time.time()
                    tokens = min(self.capacity, tokens + max(0.0, now - updated) * self.refill_per_second)
                    if tokens >= weight:
                        self._write_state(tokens - weight)
                        return
                    wait = (weight - tokens) / self.refill_per_second
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            if time.monotonic() >= deadline:
                raise TimeoutError(f'rate limiter timeout waiting for {weight} weight')
            time.sleep(max(0.01, min(1.0, wait)))


_LIMITER = SharedRateLimiter(STATE_PATH)


def rate_limited_request(method, url, *, weight=1, timeout=10, max_retries=2, **kwargs):
    method = method.upper()
    for attempt in range(max_retries + 1):
        _LIMITER.acquire(weight=weight, timeout=max(timeout, 30))
        response = requests.request(method, url, timeout=timeout, **kwargs)
        if response.status_code not in (418, 429) or attempt == max_retries:
            return response
        retry_after = response.headers.get('Retry-After')
        try:
            wait = float(retry_after) if retry_after else 0.0
        except ValueError:
            wait = 0.0
        time.sleep(max(1.0, min(60.0, wait or 2.0 ** attempt)))
    return response
