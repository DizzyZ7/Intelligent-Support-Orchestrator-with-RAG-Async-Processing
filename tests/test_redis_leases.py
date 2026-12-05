"""Real Redis integration: only a disposable instance, no external API calls."""
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.core.config import settings
from app.services.idempotency import TicketLease, LEASE_SECONDS


@pytest.fixture
def leases(monkeypatch):
    # Explicit test endpoint; never silently use the application's Redis URL.
    url = os.environ["TEST_REDIS_URL"]
    monkeypatch.setattr(settings, "REDIS_URL", url)
    ticket = uuid.uuid4().int
    a, b = TicketLease(ticket, "synthetic question"), TicketLease(ticket, "synthetic question")
    a.redis.ping()
    try:
        yield a, b
    finally:
        a.redis.delete(a.lock_key, a.done_key)
        a.close()
        b.close()


def test_single_owner_concurrent_acquisition(leases):
    a, b = leases
    barrier = Barrier(2)
    def acquire(lease):
        barrier.wait(timeout=5)
        return lease.acquire()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(acquire, (a, b)))
    assert sorted(results) == ["acquired", "busy"]
    winner, loser = (a, b) if results[0] == "acquired" else (b, a)
    assert winner.redis.get(winner.lock_key) == winner.token
    loser.release()
    assert winner.redis.get(winner.lock_key) == winner.token


def test_completion_prevents_reprocessing(leases):
    a, b = leases
    assert a.acquire() == "acquired"
    a.complete()
    assert b.acquire() == "completed"
    assert a.redis.exists(a.done_key)
    assert not a.redis.exists(a.lock_key)


def test_expired_owner_cannot_renew_release_or_complete(leases):
    a, b = leases
    assert a.acquire() == "acquired"
    a.redis.pexpire(a.lock_key, 1)
    deadline = time.monotonic() + 2
    while a.redis.exists(a.lock_key):
        assert time.monotonic() < deadline, "test lease did not expire"
        time.sleep(0.01)
    assert b.acquire() == "acquired"
    with pytest.raises(RuntimeError, match="lost"):
        a.renew()
    with pytest.raises(RuntimeError, match="expired"):
        a.complete()
    a.release()
    assert b.redis.get(b.lock_key) == b.token
    assert not b.redis.exists(b.done_key)
    b.complete()
    assert a.acquire() == "completed"


def test_renewal_extends_existing_lease(leases):
    a, b = leases
    assert a.acquire() == "acquired"
    a.redis.expire(a.lock_key, 10)
    a.renew()
    assert LEASE_SECONDS - 2 <= a.redis.ttl(a.lock_key) <= LEASE_SECONDS
    assert b.acquire() == "busy"


def test_retry_delay_tracks_lease_ttl_and_bounds(leases):
    a, b = leases
    assert a.acquire() == "acquired"
    assert 1 <= b.retry_after() <= LEASE_SECONDS + 1
    a.redis.expire(a.lock_key, 10)
    assert 1 <= b.retry_after() <= 11
    a.redis.persist(a.lock_key)
    assert b.retry_after() == 1
    a.release()
    assert b.retry_after() == 1
