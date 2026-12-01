"""面试服务层（SPEC §7）：单例图生命周期 + 会话流编排 + SSE 事件映射。

- 图/saver 由 app lifespan 管理（start/close），路由层保持薄；
- start_interview / send_message 返回事件异步生成器，api 层直接包 EventSourceResponse；
- 结束落库（answers/report/interviews 收尾）在流内完成（SPEC §8「结束后一次写入」）；
- 心跳 ping 交给 EventSourceResponse 自带机制（15s，SPEC §7），本层不重复实现。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from enum import Enum
from typing import Any, AsyncIterator

import httpx

from langgraph.errors import GraphRecursionError
from langgraph.types import Command
from opentelemetry.instrumentation.utils import suppress_instrumentation
from pydantic import BaseModel

from app import cache, coordination, db, llm, metrics, observability, tracing
from app.config import Settings
from app.outbox.events import build_interview_finalized
from app.pg_retry import retry_on_conflict
from app.domain import INTERVIEW_TECH
from app.graph.checkpointer import create_checkpointer
from app.graph.graph import build_graph, run_config
from app.graph.rules.aggregate import dims_payload
from app.graph.rules.capacity import ADAPTIVE, base_difficulty
from app.graph.rules.timeline import node_timeline
from app.graph.rules.transition import reconnect_line
from app.graph.state import InterviewState
from app.tools import images, profile

logger = logging.getLogger(__name__)

# P5-J4 缓存 TTL：档案 5m（报告变化时主动删）；报告不可变 1h；空报告 30s 防穿透。
PROFILE_CACHE_TTL_S = 300
REPORT_CACHE_TTL_S = 3600
REPORT_NULL_TTL_S = 30


async def _assets_ready(settings: Settings) -> None:
    """readiness 的检索资产检查：题库 SQLite 可读 + Qdrant/embedding 可达。

    只查「能不能用」，不做业务查询；失败直接抛，由 is_ready 统一转 503。
    """
    bank = settings.db_path
    if not bank.exists():
        raise RuntimeError(f"题库文件不存在：{bank}")

    def check_bank() -> None:
        # 只读连接：不创建空库（文件已在上面的 exists 检查里确认）。
        uri = f"file:{bank}?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            conn.execute("SELECT 1 FROM questions LIMIT 1").fetchone()

    await asyncio.to_thread(check_bank)
    async with httpx.AsyncClient(timeout=2.0) as client:
        for name, base in (("qdrant", settings.qdrant_url), ("embedding", settings.embedding_url)):
            response = await client.get(f"{base.rstrip('/')}/healthz")
            if response.status_code != 200:
                raise RuntimeError(f"{name} 未就绪：HTTP {response.status_code}")


class InterviewNotFoundError(Exception):
    """场次不存在（404）。"""


class InterviewFinishedError(Exception):
    """场次已结束仍尝试发消息（409）。"""


class InterviewNotFinishedError(Exception):
    """场次还没结束（重试落库这类操作不适用）。"""


class PersistFailedError(RuntimeError):
    """**落库彻底失败**（重试 3 次仍失败）：图跑完了，但业务库没写进去。

    这会留下一场**半成品场次**：checkpoint 里状态是 finished、图也跑完了，
    但 `answers` / `reports` 没落库、`interviews.status` 还停在 running。

    **为什么单独一个异常类**：`_run` 要把它转成 SSE error 事件，
    而 `except RuntimeError` 太宽——会把无关的 RuntimeError 也当成「落库失败」，
    错误码与排查方向全错。

    **半成品场次怎么修**（不靠用户手动改库）：
    `resume` 同一场 → 图从 checkpoint 继续 → 再次走 finalize（幂等：
    先删本场旧 answers 再插）→ 业务库补齐。失败时会话锁会挡住并发重试，
    TTL 到期后可再试。
    """


class InterviewLockedError(Exception):
    """同一场已有请求在跑（409）：会话锁拿不到。

    多 worker 形态下这是**必要的**：两个 worker 同时 resume 同一场会各自推进状态，
    轻则重复计分，重则状态互相覆盖。
    """


def _plain(value: Any) -> Any:
    """递归归一化为纯 Python 对象（流更新/checkpoint 反序列化会带回 Pydantic 模型与枚举）。"""
    if isinstance(value, BaseModel):
        return _plain(value.model_dump())
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _event(name: str, data: dict) -> dict:
    """SSE 事件：data 预序列化为 JSON 字符串（sse-starlette 对 dict 只做 str() 编码）。"""
    return {"event": name, "data": json.dumps(data, ensure_ascii=False)}


# custom 流事件（graph/rules/stream.py 的领域形状）→ SSE 事件名（P2-M4）。
# 映射放在 transport 层：节点不认识 SSE 事件名，M5 的语音事件在这里登记即可。
# degraded（P2-M9）：降级提示，与 message_* 同族（都来自 rules/stream.py 的出口）。
CUSTOM_EVENTS = {
    "message_start": "delta_start",
    "message_delta": "delta_chunk",
    "degraded": "degraded",
}


def map_custom(payload: Any) -> dict | None:
    """custom 流块 → SSE 事件；未知类型返回 None（丢弃，前后兼容）。"""
    if not isinstance(payload, dict):
        return None
    name = CUSTOM_EVENTS.get(payload.get("type"))
    if name is None:
        return None
    return _event(name, {k: v for k, v in payload.items() if k != "type"})


def engine_stalled(snapshot: Any) -> bool:
    """引擎是否卡在失败节点上（P1-M4.7 后续，前端「重试」的判据）。

    节点抛异常后 checkpoint 停在「待执行失败节点」上：`next` 指向那个节点、**没有中断载荷**；
    正常停在 pause（唯一中断点）时 `next == ("pause",)` 且 tasks 带 interrupts。
    实测两态（2026-09-27）：healthy `('pause',)/interrupt=True`，stalled `('ask',)/interrupt=False`。

    为什么不让前端猜：前端只能从「末条消息是不是 assistant」之类的外部特征推断引擎死活，
    而报告节点失败恰恰也表现为「末条是 assistant」——猜错就是面试永久卡死。
    这个判据由服务端给，确定性、可单测。

    已知盲区：**正在跑**的那一轮读到的形状与 stalled 相同（checkpoint 停在待执行节点上）。
    只有客户端先断、服务端还在跑的那几秒窗口会撞上（重试是用户手动点的，窗口极小）；
    真要根治得让服务端登记在跑的场次，单进程内可行、多 worker 就不成立，暂不设防。
    """
    if not snapshot.next:  # 已结束（next 为空）不是 stalled
        return False
    return not any(task.interrupts for task in snapshot.tasks)


def map_updates(
    chunk: dict, snapshot: dict, *, interview_id: str | None = None
) -> tuple[list[dict], dict]:
    """一次 astream updates chunk → (SSE 事件列表, 新 snapshot)（纯函数，SPEC §7 事件表）。

    chunk = {node: updates}，updates 是该节点本次返回的字段（全量值，无 reducer）；
    interview_id 传入时随 meta 事件携带（创建流首事件已带，恢复 UI 用）。
    """
    events: list[dict] = []
    for node, updates in chunk.items():
        if node == "__interrupt__":
            continue  # langgraph 1.x 暂停标记（interrupt 载荷），不是业务状态更新
        updates = _plain(updates)
        # delta：chat_history 新增的面试官消息（用户消息/旧消息不发）
        if "chat_history" in updates:
            old_len = len(snapshot.get("chat_history", []))
            for entry in updates["chat_history"][old_len:]:
                if entry.get("role") == "assistant":
                    events.append(_event("delta", {"text": entry["content"]}))
        # question：新题提示（生成题无 question_id 不发；追问/评分重传同题不发）
        question = updates.get("current_question")
        if question and question.get("question_id"):
            prev_id = (snapshot.get("current_question") or {}).get("question_id")
            if question["question_id"] != prev_id:
                events.append(_event("question", {
                    "index": snapshot.get("answered_count", 0) + 1,
                    "question_id": question["question_id"],
                    "domain": question["domain"],
                    "difficulty": question["difficulty"],
                }))
        # meta：阶段/进度变化（interview_id 由 service 注入）
        if {"phase", "answered_count", "question_count"} & updates.keys():
            merged = {**snapshot, **updates}
            data = {
                "phase": merged.get("phase"),
                "answered_count": merged.get("answered_count", 0),
                "question_count": merged.get("question_count", 0),
            }
            if interview_id is not None:
                data["interview_id"] = interview_id
            events.append(_event("meta", data))
        snapshot.update(updates)
    return events, snapshot


def _timeline_step(snapshot: Any, writes_by_id: dict[str, list[str]]) -> dict:
    """一次 checkpoint 存档 + 它记录的写入通道 → node_timeline 的入参（纯数据）。

    写入通道来自 `CheckpointTuple.pending_writes`（该存档上记录的实际写入），**不是值 diff**：
    节点会把没真变的字段（`degraded_reasons` / 未变的 `difficulty`）原样回传，值 diff 分不出
    「写了但没变」与「没写」；而原地变更在**改 sync 之前落的历史存档**里会渗进上一步的存储值
    （探针结论见 rules/timeline.py 顶部）。两路数据按 checkpoint_id 对齐。
    """
    checkpoint_id = ((snapshot.config or {}).get("configurable") or {}).get("checkpoint_id")
    return {
        "ts": snapshot.created_at,
        "next": list(snapshot.next or []),
        "writes": writes_by_id.get(checkpoint_id, []),
        "values": _plain(snapshot.values or {}),
    }


def _answers_row(record: Any) -> dict:
    """QuestionRecord（或 plain dict）→ answers 行（SPEC §8 列映射）。"""
    q = _plain(record)
    score = q.get("score")
    return {
        "question_id": q.get("question_id"),  # 生成题为 None
        "domain": q.get("domain", ""),
        "difficulty": q.get("difficulty", ""),
        "candidate_answer": q.get("answer"),
        "followup_count": q.get("follow_up_count", 0),
        "skipped": 1 if q.get("skipped") else 0,
        "score_json": json.dumps(score, ensure_ascii=False) if score else None,
    }


class Service:
    """单场服务：持有一个编译图 + saver 连接，业务库走同步 db（to_thread）。"""

    def __init__(self, settings: Settings, cache_client: cache.Cache | None = None) -> None:
        self._settings = settings
        self._graph = None
        self._conn: aiosqlite.Connection | None = None
        self._close_checkpointer: Callable[[], Awaitable[None]] | None = None
        self._checkpoint_ping: Callable[[], Awaitable[None]] | None = None
        self._coordinator: coordination.Coordinator | None = None
        self._cache: cache.Cache | None = cache_client

    async def start(self) -> None:
        """lifespan 启动：业务库 schema + checkpointer 连接 + 编译图 + 协调器 + 缓存。"""
        await self._ensure_schema_with_retry()
        handle = await create_checkpointer(self._settings)
        self._conn = None  # SQLite 连接已由 checkpointer 句柄持有
        self._close_checkpointer = handle.close
        self._checkpoint_ping = handle.ping
        self._graph = build_graph(checkpointer=handle.saver)
        self._coordinator = coordination.get_coordinator(self._settings)
        if self._cache is None:
            try:
                self._cache = cache.create_cache(self._settings)
            except Exception as exc:  # noqa: BLE001 —— 缓存是可选依赖，配置坏了也不能拖垮启动
                logger.warning("缓存初始化失败（本次禁用缓存）：%s", exc)
                self._cache = cache.NoopCache()
        await self._apply_retention(handle)

    async def _ensure_schema_with_retry(self, attempts: int = 5) -> None:
        """建 schema，**遇到死锁/序列化失败就退避重试**。

        **为什么需要**：`--workers 2` 时两个 worker **同时**启动、同时跑
        `ensure_schema`（里面是一串 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`）。
        两个事务同时拿同一批表的锁 → **PG 判定死锁**（`DeadlockDetected`），
        启动直接失败、worker 反复重启（实测容器里就是这个症状）。

        `IF NOT EXISTS` 只保证幂等，**不保证并发安全**（见 `app/pg_retry.py`）。
        """
        await retry_on_conflict(
            lambda: asyncio.to_thread(db.ensure_schema, self._settings.business_db),
            attempts=attempts,
            label="业务库 schema",
        )

    async def _apply_retention(self, handle) -> None:
        """启动时执行一次**保留策略**（P4-E3）：每场只留最近 N 张 + 最终一张。

        **为什么在这里跑**：保留策略以前只活在 `scripts/checkpoint_retention.py` 里，
        `CHECKPOINT_RETENTION` 这个配置项**代码根本不读**——设了也没用，
        而快照只增不减（实测 15 题场 134 张 / 11.5MB）。接上之后：
        - 配置真正生效（`CHECKPOINT_RETENTION` 调大 = 留更多，调小 = 删更早的）；
        - 不需要人工记得跑脚本。

        **启动时跑一次**而不是每场结束时：省掉每场一次全表扫描的开销，
        且多 worker 形态下启动时跑足够（快照增速有限）。

        **失败不阻断启动**：保留是「省空间」的优化，不是正确性前提——
        删不掉只是库继续涨，不该让整个服务起不来。
        """
        keep = self._settings.checkpoint_retention
        if keep <= 0 or handle.prune is None:
            return
        try:
            results = await handle.prune(keep)
        except Exception as exc:  # noqa: BLE001 —— 保留失败不该阻断启动
            logger.warning("checkpoint 保留策略执行失败（不影响启动）：%s", exc)
            return
        deleted = sum(r.deleted_checkpoints for r in results)
        if deleted:
            logger.info(
                "checkpoint 保留：%d 场，删了 %d 张快照（每场留最近 %d 张 + 最终一张）",
                len(results), deleted, keep,
            )

    async def close(self) -> None:
        if self._close_checkpointer is not None:
            await self._close_checkpointer()
            self._close_checkpointer = None
        self._checkpoint_ping = None
        if self._coordinator is not None:
            await self._coordinator.close()
            coordination.reset_coordinator()
        if self._cache is not None:
            await self._cache.close()
            self._cache = None
        observability.flush()  # 冲刷 Langfuse 缓冲（未配置时为空操作）

    @property
    def coordinator(self) -> coordination.Coordinator:
        """协调器（会话锁 / 限流 / LLM 槽）。"""
        if self._coordinator is None:
            raise RuntimeError("service 未启动（lifespan）")
        return self._coordinator

    async def is_ready(self) -> bool:
        """readiness（J6-A）：业务库 + checkpoint 库都通才算 ready。

        **只查 PG，不查 Redis**：Redis 挂了会让面试锁 fail closed（503），
        但题库/档案等读接口仍可用；把它算进 readiness 会让编排层摘掉整个 API，
        与「缓存/协调故障时尽量降级」的语义相反。

        `READINESS_CHECK_ASSETS=true`（HA api）时再核对题库 SQLite / Qdrant /
        embedding：这三样坏了面试链路不可用，只查 PG 会假 ready（P5-J9 审计）。
        """
        if self._graph is None:
            return False
        # J8 审查：readiness 的 DB ping 不产生独立 trace（否则 Jaeger 被 SELECT 1 根 trace 淹没）。
        with suppress_instrumentation():
            checks = [asyncio.to_thread(db.ping, self._settings.business_db)]
            if self._checkpoint_ping is not None:
                checks.append(self._checkpoint_ping())
            if self._settings.readiness_check_assets:
                checks.append(_assets_ready(self._settings))
            try:
                await asyncio.wait_for(asyncio.gather(*checks), timeout=2.0)
            except Exception as exc:  # noqa: BLE001 —— readiness 失败是状态，不是异常
                logger.warning("readiness 检查失败：%s", exc)
                return False
        return True

    @property
    def cache(self) -> cache.Cache:
        """缓存（P5-J4）：不可用时自行回源，不抛给调用方。"""
        if self._cache is None:
            raise RuntimeError("service 未启动（lifespan）")
        return self._cache

    # ---------- 会话锁（P4-E4）----------

    async def acquire_session(self, interview_id: str) -> str:
        """取本场的会话锁；拿不到抛 InterviewLockedError（→ 409）。

        协调后端不可用时抛 CoordinationUnavailable（→ 503，**fail closed**）：
        宁可拒绝一次请求，也不能让两个 worker 同时 resume 同一场。
        """
        try:
            token = await self.coordinator.acquire_session(interview_id)
        except coordination.CoordinationUnavailable:
            raise
        if token is None:
            raise InterviewLockedError(interview_id)
        return token

    async def release_session(self, interview_id: str, token: str) -> None:
        """释放会话锁（token 不匹配不删）。"""
        await self.coordinator.release_session(interview_id, token)

    async def renew_session(self, interview_id: str, token: str) -> bool:
        """续租会话锁（J6-B）：活跃 SSE 流靠它把 TTL 续下去。

        token 不匹配返回 False（心跳停止续租）；Redis 异常抛
        CoordinationUnavailable（心跳记录后继续重试）。锁的最终释放仍由
        `finally` 或 TTL 兜底。
        """
        return await self.coordinator.renew_session(interview_id, token)

    @property
    def _g(self):
        if self._graph is None:
            raise RuntimeError("service 未启动（lifespan）")
        return self._graph

    async def _snapshot(self, interview_id: str):
        """checkpoint 当前 StateSnapshot（线程不存在时 next/values 皆空）。"""
        return await self._g.aget_state({"configurable": {"thread_id": interview_id}})

    async def _current_values(self, interview_id: str) -> dict:
        """checkpoint 当前 state（plain dict）；无此线程时为空 dict。"""
        return _plain((await self._snapshot(interview_id)).values)

    async def _require_owner(self, interview_id: str, user_id: str) -> None:
        """归属校验（FR-23）：业务库 interviews.user_id 为权威。

        不存在与非本人一律按「不存在」抛出——不泄露场次存在性（与 SPEC §7 的 404 口径一致）。
        """
        row = await asyncio.to_thread(db.get_interview, self._settings.business_db, interview_id)
        if row is None or row["user_id"] != user_id:
            raise InterviewNotFoundError(interview_id)

    async def require_owner(self, interview_id: str, user_id: str) -> None:
        """归属校验的公开入口（图片取回这类「只需归属、不限进行中」的端点用）。"""
        await self._require_owner(interview_id, user_id)

    async def check_can_send(self, interview_id: str, user_id: str) -> None:
        """发消息前置校验（route 层调用，保证 4xx 在流开始前返回）。"""
        await self._require_owner(interview_id, user_id)
        values = await self._current_values(interview_id)
        if not values:
            raise InterviewNotFoundError(interview_id)
        if values.get("status") == "finished":
            raise InterviewFinishedError(interview_id)

    async def start_interview(
        self,
        interview_id: str,
        position: str,
        question_count: int,
        user_id: str = "",
        difficulty: str = ADAPTIVE,
        interview_type: str = INTERVIEW_TECH,
        candidate_profile: str = "",
        resume_id: str = "",
    ) -> AsyncIterator[dict]:
        """创建场次后立即执行开场（SPEC §7）：首事件 meta 携带 interview_id。

        difficulty（P1-M6 FR-14）：adaptive = 从 L1 起自适应升降；L1/L2/L3 = 全场锁定该档。
        interview_type（P1-M11 FR-22）：tech / behavioral——只换题源与能力模型，
        图结构与阶段推进复用（行为面走 BEHAVIORAL 单段）。
        candidate_profile / resume_id（P2-M11 FR-28）：简历解析结果预填候选人插槽；
        空值 = 没传简历，出题侧消息构造与接入前逐字一致。
        """
        metrics.record_interview_started(interview_type)
        state = InterviewState(
            interview_id=interview_id,
            position=position,
            interview_type=interview_type,
            user_id=user_id,  # 出题时并入本人私有题（P1-M7 FR-13）
            question_count=question_count,
            difficulty=base_difficulty(difficulty),
            difficulty_locked=difficulty != ADAPTIVE,
            candidate_profile=candidate_profile,
            resume_id=resume_id,
        )
        config = run_config(interview_id, question_count)
        yield _event("meta", {
            "interview_id": interview_id, "phase": "intro",
            "answered_count": 0, "question_count": question_count,
        })
        # J8-B：轮次 span 覆盖整轮（OTel 未启用时为空操作）。
        with tracing.turn_span(interview_id, interview_type):
            async for event in self._run(state, config, state.model_dump(), user_id=user_id):
                yield event

    async def send_message(
        self,
        interview_id: str,
        content: str,
        user_id: str,
        images: list[str] | None = None,
        speech: dict | None = None,
        client_message_id: str = "",
    ) -> AsyncIterator[dict]:
        """resume 图到下一 interrupt 或结束；防御性复查（route 已查过）。

        图片通道（P2-M6）：带图时 resume 载荷是 `{content, images}`；无图仍是裸字符串
        （parse_resume 两种都接）。

        语音指标（M16）/ 客户端轮次 id（P5-J9）：与图同款按需加键；三者都没有时
        仍是裸字符串（旧客户端形状不变）。
        """
        await self._require_owner(interview_id, user_id)
        values = await self._current_values(interview_id)
        if not values:
            raise InterviewNotFoundError(interview_id)
        if values.get("status") == "finished":
            raise InterviewFinishedError(interview_id)
        config = run_config(interview_id, values["question_count"])
        payload: Any = content
        if images or speech or client_message_id:
            payload = {"content": content}
            if images:
                payload["images"] = list(images)
            if speech:
                payload["speech"] = dict(speech)
            if client_message_id:
                payload["client_message_id"] = client_message_id
        interview_type = values.get("interview_type") or INTERVIEW_TECH
        with tracing.turn_span(interview_id, interview_type):
            async for event in self._run(Command(resume=payload), config, values, user_id=user_id):
                yield event

    async def _run(
        self, input_value: Any, config: dict, initial_values: dict, *, user_id: str = ""
    ) -> AsyncIterator[dict]:
        """跑图至 interrupt/END，翻译 updates 为 SSE 事件；结束时落库并发 done。

        整轮包在 Langfuse trace 上下文里（P1-M4）：trace_id 由场次派生，多轮 resume 同 trace。
        """
        interview_id = config["configurable"]["thread_id"]
        snapshot = _plain(initial_values)
        with observability.turn_span(interview_id, user_id=user_id):
            try:
                # langgraph 1.2 多 stream_mode 时每次产出 (mode, chunk) 二元组：
                # custom 一路是节点运行中的文案分片（P2-M4），updates 一路是节点结束后的状态。
                #
                # durability="sync"（P2-M12 修复）：节点时间线用「相邻存档的值 diff」判断
                # 这一步改了什么，而默认的 async 是**异步落盘**——节点对 Pydantic 对象的原地
                # 变更（judge 把回答并进 current_question）可能被刷进**相邻那一个**存档，
                # diff 因此少认或多认一个通道。实测同一个 commit 在不同机器上稳定地落在
                # 不同一侧（本机绿、容器红、CI 的 PR 绿而 push 红），是竞态不是抖动。
                # 每步一次 SQLite 写，单机形态开销可忽略；换来的是时间线如实。
                async for mode, chunk in self._g.astream(
                    input_value, config=config, stream_mode=["updates", "custom"],
                    durability="sync",
                ):
                    if mode == "custom":
                        event = map_custom(chunk)
                        if event is not None:
                            yield event
                        continue
                    events, snapshot = map_updates(chunk, snapshot, interview_id=interview_id)
                    for event in events:
                        yield event
                values = _plain((await self._g.aget_state(config)).values)
                if values.get("status") == "finished":
                    await self._persist(interview_id, values)
                    yield _event("done", {"interview_id": interview_id, "report_ready": True})
            except llm.LLMError as exc:
                tracing.mark_error(exc)
                yield _event("error", {
                    "code": "llm_error", "message": str(exc), "retryable": exc.retryable,
                })
            except GraphRecursionError as exc:
                tracing.mark_error(exc)
                yield _event("error", {
                    "code": "recursion_error", "message": "面试流程超出步数上限，请稍后重试",
                })
            except PersistFailedError as exc:
                # **落库彻底失败**（`_persist` 重试 3 次仍失败）：图已经跑完、业务库没写进去。
                # 不接住的话异常会逃出流——SSE 连接直接断开，**客户端拿不到任何 error 事件**，
                # 只能看着一个「永远转圈」的界面（文档写的「仍失败回 SSE error」就不成立）。
                # 所以显式接住并发 error 事件，并带上「怎么修」的指引。
                tracing.mark_error(exc)
                yield _event("error", {
                    "code": "persist_error",
                    "message": "面试已结束但结果保存失败，请稍后重试或查看面试记录",
                    "retryable": True,
                    "detail": str(exc),
                })

    async def _persist(self, interview_id: str, values: dict) -> None:
        """结束后**单事务**落库（P4-E2）：answers + report + interviews 收尾。

        旧实现是三次独立写，中途失败会留下「图 finished、业务 running、报告缺失」的
        半成品场次，用户还不能重试。现在三步在同一个事务里：要么全成，要么全不成。
        仍失败则重试 2 次（多为瞬时连接问题），最终失败由上层发 SSE error 事件。
        """
        records = [_answers_row(q) for q in values.get("answered_questions") or []]
        report = values.get("report") or {}
        # 事件只构建一次（确定性 event_id；重试沿用同一份，不会算出两个事件）
        event = self._finalize_event(interview_id, values)
        last_error: Exception | None = None
        for attempt in range(3):  # 首次 + 2 次重试
            try:
                await asyncio.to_thread(
                    db.finalize_interview,
                    self._settings.business_db,
                    interview_id,
                    records,
                    report,
                    event=event,
                )
                await self._evict_user_caches(values.get("user_id", ""), interview_id)
                metrics.record_interview_completed(
                    values.get("interview_type") or INTERVIEW_TECH
                )
                return
            except Exception as exc:  # noqa: BLE001 —— 落库失败要兜住，别把流打断
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(0.2 * (attempt + 1))
        raise PersistFailedError(f"落库失败（重试 3 次仍失败）：{last_error}")

    def _finalize_event(self, interview_id: str, values: dict) -> dict | None:
        """构建 `interview.finalized`（P5-J5）。

        **构建失败不阻断落库**：报告是主产物，一条事件不值得让用户看到「保存失败」。
        失败时记 warning，之后可用 `scripts/emit_finalized.py` 从已落库报告补发。
        """
        if not self._settings.outbox_enabled:
            return None
        try:
            return build_interview_finalized(
                interview_id=interview_id,
                user_id=values.get("user_id") or "",
                report=values.get("report") or {},
                finished_at=datetime.now(timezone.utc),
            )
        except Exception as exc:  # noqa: BLE001 —— 事件是旁路，不能拖垮落库
            logger.warning("收尾事件构建失败（报告照常落库，可 backfill 补发）：%s", exc)
            return None

    async def _evict_user_caches(self, user_id: str, interview_id: str | None = None) -> None:
        """写/删成功后失效缓存；缓存故障只记日志，TTL 是最终边界。"""
        if not user_id:
            return
        try:
            # invalidate 与单飞 loader 互斥：只 delete 的话，飞行中的 GET 会把
            # 「无报告」空值写回去，刚生成的报告 404 到空值 TTL 结束（P5-J9 审计）。
            await self.cache.invalidate(f"profile:{user_id}")
            if interview_id:
                await self.cache.invalidate(f"report:{user_id}:{interview_id}")
        except Exception as exc:  # noqa: BLE001 —— 缓存失效失败不该影响写路径
            logger.warning("缓存失效失败（等 TTL 过期）：%s", exc)

    async def retry_persist(self, interview_id: str, user_id: str) -> dict:
        """**重试落库**：修「图 finished、业务库没写」的半成品场次。

        背景：`_persist` 重试 3 次仍失败时，图已经跑完、checkpoint 里状态是 finished，
        但 `answers` / `reports` 没落库、`interviews.status` 还停在 running。
        而 `resume` 路径会因为「图已 finished」直接抛 `InterviewFinishedError`（409）——
        **用户没有任何办法自己修复**，只能等运维手工改库。

        这里提供一条显式修复路径：**不重跑图**，只拿 checkpoint 里已有的答案与报告
        重新走一次 finalize（幂等：先删本场旧 answers 再插）→ 业务库补齐。

        前提：图必须真的 finished（否则说明还在进行中，不该走这条路），
        且业务库确实缺报告（已经落库了就返回「无需修复」，不重复写）。

        **拿会话锁**（与消息端点 / 删除端点同一把锁）：修的就是业务库里的
        `answers` / `reports` 行，而 `delete_interview` 删的也是这些行——
        不锁的话「修复正在写」撞上「删除正在清」，可能留下孤儿数据
        （报告插进去了、场次行被删了，或反之）。拿不到锁 → 409。
        """
        await self._require_owner(interview_id, user_id)
        token = await self.acquire_session(interview_id)
        try:
            values = await self._current_values(interview_id)
            if not values:
                raise InterviewNotFoundError(interview_id)
            if values.get("status") != "finished":
                raise InterviewNotFinishedError(
                    "这场面试还没结束，不需要重试落库"
                )
            existing = await asyncio.to_thread(
                db.get_report, self._settings.business_db, interview_id
            )
            if existing is not None:
                return {
                    "interview_id": interview_id,
                    "repaired": False,
                    "reason": "报告已存在",
                }
            await self._persist(interview_id, values)
            return {"interview_id": interview_id, "repaired": True}
        finally:
            await self.release_session(interview_id, token)

    async def delete_interview(self, interview_id: str, user_id: str) -> None:
        """物理删除场次（T7a-R1）：业务库三表 + checkpointer 线程 + 图片目录（P2-M6）。

        **业务库先删**（列表/归属以它为准）：反过来先删 checkpoint 时，业务库删除
        失败会留下「列表可见、点开永远 404」的场次。业务行删掉后线程即使清理失败
        也只是存储侧孤儿（用户已看不到、也 resume 不了），记 error 供运维清理，
        不把 500 抛给用户（重试只会 404）。图片清理放最后且**只记日志不抛**。

        **拿会话锁**（与消息端点同一把锁）：删的正是「正在被推进」的那场图，
        不锁的话可能出现「删线程的同时另一个 worker 正在往这条线程里写 checkpoint」
        ——轻则留下孤儿写入，重则删完又被写活（用户以为删了，结果还能继续答题）。
        拿不到锁 → 409（同消息端点口径：这一场正忙，稍后再删）。
        """
        await self._require_owner(interview_id, user_id)
        token = await self.acquire_session(interview_id)
        try:
            # **先删业务库行**：列表/归属都以它为准。反过来先删 checkpoint 时，
            # 第二步失败会留下「列表里看得见、点开永远 404」的场次（P5-J9 审计）。
            await asyncio.to_thread(
                db.delete_interview, self._settings.business_db, interview_id
            )
            try:
                await self._g.checkpointer.adelete_thread(interview_id)
            except Exception as exc:  # noqa: BLE001 —— 业务行已删，用户侧删除已成立
                # 线程成了存储侧孤儿：不把 500 抛给用户（重试只会 404），留错误日志清理。
                logger.error(
                    "删除场次 %s 的 checkpoint 失败（业务行已删，线程成为孤儿）：%s",
                    interview_id, exc,
                )
            await self._evict_user_caches(user_id, interview_id)
            await asyncio.to_thread(
                images.remove_interview_images, self._settings.upload_dir, interview_id
            )
        finally:
            await self.release_session(interview_id, token)

    async def get_session(self, interview_id: str, user_id: str, *, reconnect: bool = False) -> dict:
        """UI 恢复数据（SPEC §7）：checkpoint 为权威，归属以业务库为准。

        reconnect=true（P1-M4.7-D 重连语）：答题中的场次在响应里附一句问候（重发当前题干）。
        文案只随本次响应返回、**不落 checkpoint**——连续刷新不会堆叠，回放数据不受影响。

        `stalled`（P1-M4.7 后续）：引擎是否卡在失败节点上——前端「重试」的判据。见 `engine_stalled`。
        """
        await self._require_owner(interview_id, user_id)
        snapshot = await self._snapshot(interview_id)
        values = _plain(snapshot.values)
        if not values:
            raise InterviewNotFoundError(interview_id)
        history = list(values.get("chat_history", []))
        if reconnect:
            line = reconnect_line(InterviewState.model_validate(values))
            if line:
                history.append({"role": "assistant", "content": line})
        return {
            "interview_id": interview_id,
            "position": values.get("position", ""),
            "phase": values.get("phase", "intro"),
            "status": values.get("status", "running"),
            "answered_count": values.get("answered_count", 0),
            "question_count": values.get("question_count", 0),
            "chat_history": history,
            "report_ready": values.get("status") == "finished",
            "stalled": engine_stalled(snapshot),
            # 降级原因（P2-M9）：SSE 的 degraded 事件同因只发一次（进页面时可能已经错过），
            # 会话状态是权威——刷新/中途进入也能把横幅补上，不静默（同 stalled 的口径）
            "degraded_reasons": values.get("degraded_reasons") or [],
        }

    async def get_report(self, interview_id: str, user_id: str) -> dict | None:
        row, _ = await self.get_report_cached(interview_id, user_id)
        return row

    async def get_report_cached(
        self, interview_id: str, user_id: str
    ) -> tuple[dict | None, cache.CacheOutcome]:
        """报告读缓存：归属校验永远先走 DB（安全语义不变），命中只省报告行读取。

        `cache_null=True`：未结束/报告缺失的 404 也短缓存 30s，防穿透；
        finalize 成功后会删这个 key，所以新报告不会被空值挡住。
        """
        await self._require_owner(interview_id, user_id)

        async def load() -> dict | None:
            return await asyncio.to_thread(
                db.get_report, self._settings.business_db, interview_id
            )

        lookup = await self.cache.get_or_load(
            f"report:{user_id}:{interview_id}",
            load,
            ttl_s=REPORT_CACHE_TTL_S,
            null_ttl_s=REPORT_NULL_TTL_S,
            cache_null=True,
        )
        return lookup.value, lookup.outcome

    async def _node_timeline(self, interview_id: str) -> list[dict]:
        """节点时间线（P2-M12 / SPEC §4.7）：checkpoint 历史零写入派生。

        两路数据按 checkpoint_id 对齐：`aget_state_history` 给 ts / next / 状态，
        checkpointer 的 `alist` 给该存档上记录的写入通道（理由见 `_timeline_step`）。
        `aget_state_history` 是**倒序**（最新在前），反转让派生函数吃时间升序。
        """
        config = {"configurable": {"thread_id": interview_id}}
        history = [snap async for snap in self._g.aget_state_history(config)]
        writes_by_id = {
            ((tuple_.config or {}).get("configurable") or {}).get("checkpoint_id"): [
                write[1] for write in (tuple_.pending_writes or [])
            ]
            async for tuple_ in self._g.checkpointer.alist(config)
        }
        return node_timeline([_timeline_step(snap, writes_by_id) for snap in reversed(history)])

    async def get_trace(self, interview_id: str, user_id: str) -> dict:
        """决策回放数据（FR-21）：checkpoint 是权威，逐场取事件流。

        未结束的场次同样可看（实时决策视图）；旧场次（P1-M4 之前的线程）无 trace_log
        → 空列表，前端提示「该场次未记录决策」。

        `nodes`（P2-M12）：节点时间线——同样来自 checkpoint（每步的执行记录：节点、
        时长、状态变化），补上 trace_log 没有的 intro/profile/pause 等节点。
        """
        await self._require_owner(interview_id, user_id)
        values = await self._current_values(interview_id)
        if not values:
            raise InterviewNotFoundError(interview_id)
        interview_type = values.get("interview_type") or INTERVIEW_TECH
        return {
            "interview_id": interview_id,
            "position": values.get("position", ""),
            # 维度表（P1-M11）：回放页按它渲染评分事件里的各维得分——judge 事件的 detail
            # 是评分模型的裸 dump，键随会话类型变（技术面/行为面五维），标签不能靠前端猜
            "dims": dims_payload(interview_type),
            "status": values.get("status", "running"),
            "answered_count": values.get("answered_count", 0),
            "question_count": values.get("question_count", 0),
            "events": values.get("trace_log", []),
            "nodes": await self._node_timeline(interview_id),
        }

    async def get_profile(self, user_id: str) -> dict:
        data, _ = await self.get_profile_cached(user_id)
        return data

    async def get_profile_cached(
        self, user_id: str
    ) -> tuple[dict, cache.CacheOutcome]:
        """能力档案（FR-19）：该用户全部已落库报告 → 曲线与短板变化。

        缓存键按 user 隔离；finalize / retry / delete 成功后主动删，
        TTL 5m 兜底。数据源与报告页同一份 payload（口径单一来源）。
        """

        async def load() -> dict:
            rows = await asyncio.to_thread(
                db.list_reports, self._settings.business_db, user_id=user_id
            )
            no_report = await asyncio.to_thread(  # 已完成但报告缺失的场次（P2-M3）
                db.count_finished_without_report, self._settings.business_db, user_id=user_id
            )
            return profile.build_profile(rows, no_report=no_report)

        lookup = await self.cache.get_or_load(
            f"profile:{user_id}", load, ttl_s=PROFILE_CACHE_TTL_S
        )
        # build_profile 永远返回 dict；缓存里的 null 值不属于这个 key。
        assert lookup.value is not None
        return lookup.value, lookup.outcome

    async def list_interviews(
        self,
        user_id: str,
        *,
        status: str | None = None,
        interview_type: str | None = None,
        since: str | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> tuple[list[dict], int, dict[str, int]]:
        rows, total, counts = await asyncio.to_thread(
            db.query_interviews,
            self._settings.business_db,
            user_id=user_id,
            status=status,
            interview_type=interview_type,
            since=since,
            page=page,
            page_size=page_size,
        )
        for row in rows:
            row["report_ready"] = row["status"] == "finished"
        return rows, total, counts
