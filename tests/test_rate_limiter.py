import json
import time

import pytest

import rate_limiter
from rate_limiter import SharedRateLimiter, rate_limited_request


def test_shared_limiter_blocks_second_process_after_budget_exhausted(tmp_path):
    path = tmp_path / 'budget.json'
    first = SharedRateLimiter(path, capacity=1)
    second = SharedRateLimiter(path, capacity=1)
    first.acquire(weight=1, timeout=0.1)
    with pytest.raises(TimeoutError):
        second.acquire(weight=1, timeout=0.05)


def test_shared_limiter_refills_tokens(tmp_path):
    limiter = SharedRateLimiter(tmp_path / 'budget.json', capacity=60)
    limiter.acquire(weight=60, timeout=0.1)
    started = time.monotonic()
    limiter.acquire(weight=1, timeout=1.5)
    assert time.monotonic() - started >= 0.05


def test_rate_limited_request_retries_429(tmp_path, monkeypatch):
    limiter = SharedRateLimiter(tmp_path / 'budget.json', capacity=10)
    monkeypatch.setattr(rate_limiter, '_LIMITER', limiter)
    responses = [
        type('Response', (), {'status_code': 429, 'headers': {'Retry-After': '0'}})(),
        type('Response', (), {'status_code': 200, 'headers': {}})(),
    ]
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url))
        return responses.pop(0)

    monkeypatch.setattr(rate_limiter.requests, 'request', fake_request)
    monkeypatch.setattr(rate_limiter.time, 'sleep', lambda _: None)
    response = rate_limited_request('GET', 'https://example.invalid', timeout=1)
    assert response.status_code == 200
    assert len(calls) == 2
