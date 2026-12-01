import time
import asyncio
import time
import threading
import pytest
import fakeredis
import httpx
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import bucket, main
from app.database import Base
from app.models import Company, Policy


@pytest.fixture()
def redis_conn():
    return fakeredis.FakeStrictRedis(decode_responses=True)


def test_allows_requests_up_to_capacity(redis_conn):
    results = [bucket.is_allowed(redis_conn, 1, "clientA", capacity=5, refill_tokens=5, refill_seconds=60) for _ in range(5)]
    assert results == [True, True, True, True, True]


def test_rejects_once_bucket_is_empty(redis_conn):
    for _ in range(5):
        bucket.is_allowed(redis_conn, 1, "clientB", capacity=5, refill_tokens=5, refill_seconds=60)

    sixth = bucket.is_allowed(redis_conn, 1, "clientB", capacity=5, refill_tokens=5, refill_seconds=60)
    assert sixth is False


def test_different_clients_have_separate_buckets(redis_conn):
    for _ in range(5):
        bucket.is_allowed(redis_conn, 1, "clientC", capacity=5, refill_tokens=5, refill_seconds=60)

    still_allowed_for_new_client = bucket.is_allowed(redis_conn, 1, "clientD", capacity=5, refill_tokens=5, refill_seconds=60)
    assert still_allowed_for_new_client is True


def test_bucket_refills_over_time(redis_conn):
    for _ in range(5):
        bucket.is_allowed(redis_conn, 1, "clientE", capacity=5, refill_tokens=5, refill_seconds=1)

    assert bucket.is_allowed(redis_conn, 1, "clientE", capacity=5, refill_tokens=5, refill_seconds=1) is False

    time.sleep(1.1)

    assert bucket.is_allowed(redis_conn, 1, "clientE", capacity=5, refill_tokens=5, refill_seconds=1) is True


def test_bucket_refills_only_at_configured_interval(redis_conn, monkeypatch):
    current_time = [100.0]
    monkeypatch.setattr(bucket.time, "time", lambda: current_time[0])

    assert bucket.is_allowed(redis_conn, 1, "interval-client", 2, 1, 10) is True
    assert bucket.is_allowed(redis_conn, 1, "interval-client", 2, 1, 10) is True
    assert bucket.is_allowed(redis_conn, 1, "interval-client", 2, 1, 10) is False

    current_time[0] = 109.9
    assert bucket.is_allowed(redis_conn, 1, "interval-client", 2, 1, 10) is False

    current_time[0] = 110.0
    assert bucket.is_allowed(redis_conn, 1, "interval-client", 2, 1, 10) is True


def test_concurrent_requests_never_exceed_capacity(redis_conn):
    """Fires 50 requests at the exact same time from 50 threads,
    against a bucket with capacity 10. Proves the Lua script prevents
    a race condition under real concurrency."""
    capacity = 10
    results = []
    lock = threading.Lock()

    def make_request():
        allowed = bucket.is_allowed(redis_conn, 1, "clientF", capacity=capacity, refill_tokens=0, refill_seconds=60)
        with lock:
            results.append(allowed)

    threads = [threading.Thread(target=make_request) for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    allowed_count = sum(1 for r in results if r is True)
    assert allowed_count == capacity, f"expected exactly {capacity} allowed, got {allowed_count}"


def test_redis_failure_uses_rate_limited_memory_fallback():
    class UnavailableRedis:
        def eval(self, *args):
            raise RedisConnectionError("Redis unavailable")

    results = [
        bucket.is_allowed(
            UnavailableRedis(),
            1,
            "fallback-client",
            capacity=5,
            refill_tokens=0,
            refill_seconds=60,
            company_id=999,
        )
        for _ in range(10)
    ]

    assert results == [True] * 5 + [False] * 5


@pytest.mark.asyncio
async def test_concurrent_requests_use_memory_fallback_when_redis_is_unavailable(
    monkeypatch, tmp_path
):
    database_path = str(tmp_path / "fallback.db").replace("\\", "/")
    engine = create_engine(f"sqlite:///{database_path}")
    Base.metadata.create_all(bind=engine)
    test_session_local = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with test_session_local() as db:
        company = Company(name="Fallback Test Company", api_key="fallback-test-key")
        db.add(company)
        db.flush()
        db.add(
            Policy(
                company_id=company.id,
                name="Fallback Test Policy",
                endpoint="/demo/login",
                method="POST",
                capacity=5,
                refill_tokens=0,
                refill_seconds=60,
                enabled=True,
            )
        )
        db.commit()

    class SlowUnavailableRedis:
        def eval(self, *args):
            time.sleep(0.25)
            raise RedisConnectionError("Redis unavailable")

    monkeypatch.setattr(main, "SessionLocal", test_session_local)
    monkeypatch.setattr(main, "redis_conn", SlowUnavailableRedis())
    monkeypatch.setattr(bucket, "_memory_buckets", {})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app),
        base_url="http://testserver",
    ) as client:
        started = time.monotonic()
        responses = await asyncio.wait_for(
            asyncio.gather(
                *[
                    client.post(
                        "/demo/login",
                        headers={"X-Company-Key": "fallback-test-key"},
                        json={"username": "demo", "password": "demo123"},
                    )
                    for _ in range(10)
                ]
            ),
            timeout=5,
        )
        elapsed = time.monotonic() - started

    assert sum(response.status_code == 200 for response in responses) == 5
    assert sum(response.status_code == 429 for response in responses) == 5
    assert elapsed < 2