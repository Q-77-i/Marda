"""协调层单测（P4-E4）：会话锁 / per-user 限流 / 全局 LLM 槽。

两个实现（memory / redis）跑**同一套断言**——它们语义必须一致，
否则「切后端 = 换行为」，多 worker 形态就不可信。

Redis 侧用假客户端（不连真 Redis）：这里验的是**协议用法**（SET NX PX / INCR+EXPIRE /
Lua 比对释放），真 Redis 的连通性由 tests/integration 覆盖。
"""

from __future__ import annotations

import time

import pytest

from app.coordination import (
    CoordinationUnavailable,
    MemoryCoordinator,
    RedisCoordinator,
    SlotLease,
)


# ---------- 共享语义（两个实现都跑）----------


@pytest.fixture(params=["memory", "redis"])
async def coordinator(request):
    # 两个实现的槽位容量必须一致（否则“同一套断言”名不副实）
    slots = {"flash": 2, "pro": 1}
    if request.param == "memory":
        yield MemoryCoordinator(slots=slots)
    else:
        yield RedisCoordinator(_FakeRedis(), slots=slots)


async def test_同一场只能有一个持有者(coordinator):
    token = await coordinator.acquire_session("iv-1")
    assert token
    assert await coordinator.acquire_session("iv-1") is None  # 第二个拿不到


async def test_释放后能再拿到锁(coordinator):
    token = await coordinator.acquire_session("iv-1")
    await coordinator.release_session("iv-1", token)
    assert await coordinator.acquire_session("iv-1") is not None


async def test_释放时token不匹配就不删锁(coordinator):
    """A 的锁过期后 B 拿到锁，A 来释放**不能**把 B 的锁删掉。"""
    token_a = await coordinator.acquire_session("iv-1")
    await coordinator.release_session("iv-1", "别人的token")
    assert await coordinator.acquire_session("iv-1") is None  # 锁还在
    await coordinator.release_session("iv-1", token_a)
    assert await coordinator.acquire_session("iv-1") is not None


async def test_锁可以续租且token必须匹配(coordinator):
    """心跳用：token 匹配才续；释放后 / 别人的 token 都不能续。"""
    token = await coordinator.acquire_session("iv-1")
    assert await coordinator.renew_session("iv-1", token) is True
    assert await coordinator.renew_session("iv-1", "别人的token") is False
    await coordinator.release_session("iv-1", token)
    assert await coordinator.renew_session("iv-1", token) is False


async def test_限流超限返回False(coordinator):
    assert await coordinator.allow_request("u1", limit=2) is True
    assert await coordinator.allow_request("u1", limit=2) is True
    assert await coordinator.allow_request("u1", limit=2) is False


async def test_限流按用户隔离(coordinator):
    assert await coordinator.allow_request("u1", limit=1) is True
    assert await coordinator.allow_request("u2", limit=1) is True


async def test_tts票据写入后可读(coordinator):
    await coordinator.put_tts_ticket("t-1", "你好", ttl_s=60)
    assert await coordinator.get_tts_ticket("t-1") == "你好"
    assert await coordinator.get_tts_ticket("不存在") is None


async def test_tts票据按实例隔离_memory_单进程语义():
    """memory 后端本来就不跨进程；跨 worker 共享由 Redis 后端负责。"""
    a = MemoryCoordinator(slots={"flash": 1, "pro": 1})
    b = MemoryCoordinator(slots={"flash": 1, "pro": 1})
    await a.put_tts_ticket("t-1", "你好", ttl_s=60)
    assert await b.get_tts_ticket("t-1") is None


async def test_槽位用满后取不到(coordinator):
    first = await coordinator.acquire_slot("flash", timeout=0.2)
    second = await coordinator.acquire_slot("flash", timeout=0.2)
    assert first and second
    assert await coordinator.acquire_slot("flash", timeout=0.2) is None


async def test_释放槽位后又能取到(coordinator):
    lease = await coordinator.acquire_slot("flash", timeout=0.2)
    assert lease is not None
    await coordinator.release_slot(lease)
    assert await coordinator.acquire_slot("flash", timeout=0.2) is not None


async def test_槽位可续租_释放后不可续(coordinator):
    lease = await coordinator.acquire_slot("flash", timeout=0.2)
    assert lease is not None
    assert await coordinator.renew_slot(lease) is True
    await coordinator.release_slot(lease)
    assert await coordinator.renew_slot(lease) is False


async def test_槽位按档位隔离(coordinator):
    flash = await coordinator.acquire_slot("flash", timeout=0.2)
    pro = await coordinator.acquire_slot("pro", timeout=0.2)
    assert flash is not None and pro is not None
    assert flash.tier == "flash" and pro.tier == "pro"


# ---------- Redis 特有语义 ----------


async def test_redis挂掉时会话锁fail_closed():
    """锁是正确性闸门：Redis 不可用必须拒绝（503），不能放行。"""
    broken = RedisCoordinator(_BrokenRedis(), slots={"flash": 1, "pro": 1})
    with pytest.raises(CoordinationUnavailable):
        await broken.acquire_session("iv-1")


async def test_redis取锁要求从库确认_不足则fail_closed():
    """Sentinel 切换可能提升没收到锁的副本：WAIT 不足必须释放并拒绝。"""
    fake = _FakeRedis(wait_ack=1)
    coordinator = RedisCoordinator(
        fake, slots={"flash": 1, "pro": 1}, replica_acks=2
    )
    with pytest.raises(CoordinationUnavailable):
        await coordinator.acquire_session("iv-wait")
    assert "interview:iv-wait:lock" not in fake.store, "确认不足时必须把锁删掉"


async def test_会话锁走独立连接池():
    """SET 与 WAIT 必须在同一连接；锁操作走独立的单连接池。

    redis-py 的 execute_command 每次从池里取连接。高并发下 WAIT 若落在
    另一条连接上，只能证明那条连接自己的写偏移——Sentinel 切换的复制
    保证就是假的。
    """
    main = _FakeRedis()
    lock = _FakeRedis()
    coordinator = RedisCoordinator(
        main, lock_client=lock, slots={"flash": 1, "pro": 1}
    )
    token = await coordinator.acquire_session("iv-lock")
    assert token
    assert "interview:iv-lock:lock" in lock.store
    assert "interview:iv-lock:lock" not in main.store

    assert await coordinator.renew_session("iv-lock", token) is True
    await coordinator.release_session("iv-lock", token)
    assert "interview:iv-lock:lock" not in lock.store


async def test_redis取锁从库确认足够时成功():
    fake = _FakeRedis(wait_ack=2)
    coordinator = RedisCoordinator(
        fake, slots={"flash": 1, "pro": 1}, replica_acks=2
    )
    token = await coordinator.acquire_session("iv-wait-ok")
    assert token
    assert await coordinator.renew_session("iv-wait-ok", token) is True


async def test_续租遇Redis异常不能伪装成token失效():
    """心跳按 False 判「锁已被接管」；Redis 抖动绝不能走这个分支。

    否则一次瞬时错误会让心跳永久停止，锁 TTL 到期后第二个请求可以 resume
    同一条 thread。后端异常必须抛给心跳层，由它继续重试。
    """
    class _FlakyRedis(_FakeRedis):
        async def eval(self, *args, **kwargs):
            raise ConnectionError("redis blip")

    coordinator = RedisCoordinator(_FlakyRedis(), slots={"flash": 1, "pro": 1})
    token = await coordinator.acquire_session("iv-blip")
    assert token
    with pytest.raises(CoordinationUnavailable):
        await coordinator.renew_session("iv-blip", token)


async def test_redis挂掉时限流fail_open():
    """限流是保护不是正确性：Redis 不可用要放行。"""
    broken = RedisCoordinator(_BrokenRedis(), slots={"flash": 1, "pro": 1})
    assert await broken.allow_request("u1", limit=1) is True


async def test_redis挂掉时LLM槽回退进程内():
    """上游保护不能因为 Redis 挂了就没了——回退进程内槽位。"""
    broken = RedisCoordinator(_BrokenRedis(), slots={"flash": 1, "pro": 1})
    lease = await broken.acquire_slot("flash", timeout=0.2)
    assert isinstance(lease, SlotLease)
    assert lease.backend == "memory"


async def test_redis回退槽位要原路释放():
    """fallback lease 必须还给 MemoryCoordinator，不能拿它去删 Redis 的键。

    否则 Redis 每次抖动都会泄漏进程内槽位，累计满后回退路径恒等超时。
    """
    broken = RedisCoordinator(
        _BrokenRedis(),
        slots={"flash": 1, "pro": 1},
        fallback=MemoryCoordinator(slots={"flash": 1, "pro": 1}),
    )
    first = await broken.acquire_slot("flash", timeout=0.2)
    assert first is not None
    await broken.release_slot(first)
    second = await broken.acquire_slot("flash", timeout=0.2)
    assert second is not None


async def test_redis_tts票据跨worker共享():
    """两个协调器实例 = 两个 worker；票据必须在共享存储里，不能各存各的。"""
    fake = _FakeRedis()
    a = RedisCoordinator(fake, slots={"flash": 1, "pro": 1})
    b = RedisCoordinator(fake, slots={"flash": 1, "pro": 1})
    await a.put_tts_ticket("t-1", "你好", ttl_s=60)
    assert await b.get_tts_ticket("t-1") == "你好"


async def test_redis挂掉时tts票据回退进程内():
    """播报是可选能力：Redis 挂了也不能让签发票据直接 500。"""
    broken = RedisCoordinator(_BrokenRedis(), slots={"flash": 1, "pro": 1})
    await broken.put_tts_ticket("t-1", "你好", ttl_s=60)
    assert await broken.get_tts_ticket("t-1") == "你好"


# ---------- 假 Redis ----------


class _FakeRedis:
    """够用的假 Redis：SET NX EX / INCR / EXPIRE / EVAL（释放 + 续租）/ WAIT。"""

    def __init__(self, *, wait_ack: int = 2) -> None:
        self.store: dict[str, str] = {}
        self.expiry: dict[str, float] = {}
        self.wait_ack = wait_ack
        self.waits: list[tuple[int, int]] = []

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value if isinstance(value, str) else value.decode()
        if ex is not None:
            self.expiry[key] = time.monotonic() + ex
        return True

    async def get(self, key):
        if key in self.expiry and self.expiry[key] <= time.monotonic():
            self.store.pop(key, None)
            self.expiry.pop(key, None)
        return self.store.get(key)

    async def incr(self, key):
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])

    async def expire(self, key, seconds):
        self.expiry[key] = time.monotonic() + seconds
        return True

    async def eval(self, script, numkeys, key, *args):
        token = args[0] if args else None
        if self.store.get(key) != token:
            return 0
        if len(args) >= 2:  # 续租：token + ttl_ms
            self.expiry[key] = time.monotonic() + int(args[1]) / 1000
            return 1
        del self.store[key]  # 释放
        self.expiry.pop(key, None)
        return 1

    async def execute_command(self, command, *args):
        assert command == "WAIT"
        self.waits.append((int(args[0]), int(args[1])))
        return self.wait_ack

    async def aclose(self):
        return None


class _BrokenRedis:
    async def set(self, *args, **kwargs):
        raise ConnectionError("redis down")

    async def get(self, *args, **kwargs):
        raise ConnectionError("redis down")

    async def incr(self, *args, **kwargs):
        raise ConnectionError("redis down")

    async def expire(self, *args, **kwargs):
        raise ConnectionError("redis down")

    async def eval(self, *args, **kwargs):
        raise ConnectionError("redis down")

    async def execute_command(self, *args, **kwargs):
        raise ConnectionError("redis down")

    async def aclose(self):
        return None
