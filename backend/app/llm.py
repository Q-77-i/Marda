"""DeepSeek LLM 统一封装（全项目唯一的 LLM 调用入口）。

设计要点（理由见 CLAUDE.md 坑位清单 / SPEC §3）：

- 官方 `openai` SDK + base_url 直连，不经 langchain-deepseek（坑位 2：
  思考模式下 reasoning_content 回传缺陷）；
- **阶段 1 所有调用显式关 thinking**（坑位 1：思考模式与结构化输出冲突会 400）；
- 结构化输出走 `json_object` 模式 + Pydantic 校验（实测 `json_schema` 返回
  400 "This response_format type is unavailable now"，见踩坑记录 T3）；
- 两层重试语义分开：网络层（429/5xx/超时）tenacity 指数退避，
  内容层（空输出 / JSON 校验失败）重请求 1 次；
- 失败统一抛 `LLMError`，`retryable` 供 API 层映射 SSE error 事件；
- **文案类（`chat`）内部走流式**（P2-M4）：逐块回调 `on_delta`，由节点侧透传成 SSE；
  结构化类（`chat_json`）保持非流式（json_object + 整段 Pydantic 校验，无增量语义）；
- **上游保护（P2-M9）**：每次调用都过 `reliability.UpstreamGuard`（按模型分组的
  并发闸门 + 断路器）——闸门持有期 = 整条上游调用的生命周期（流式是整流，不是建连）；
  **只有「上游不可用」类失败计入熔断**（内容类失败按定义就是上游活着时出的错）。
  换模型档位（pro → flash）与换兜底内容**不在这里**——那是调用方（节点）的降级语义。
- **成本归因（P2-M10）**：每次调用可带 `purpose`（出题/评分/报告…），映射成 Langfuse
  generation 的 `name`，云端即可按环节读成本；**只在 Langfuse 启用时传**——原生 openai
  SDK 会把 `name` 当未知参数塞进请求体（DeepSeek 侧 400）。

用法：
    text = await chat([{"role": "user", "content": "出个题"}])
    text = await chat(messages, on_delta=piece => ...)   # 流式：边生成边拿增量
    score = await chat_json(messages, schema=ScoreItem)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from functools import lru_cache
from typing import Any, TypeVar

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI
from pydantic import BaseModel, ValidationError
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from app import coordination, metrics, observability, reliability
from app.config import get_settings
from app.reliability import UpstreamBusy

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

NETWORK_RETRY_ATTEMPTS = 3  # 交互场景延迟敏感，比批处理的 4 次少（SPEC §3）
JSON_REASK_ATTEMPTS = 1  # 内容层重请求次数（SPEC §3 "失败重试 1 次"）
REQUEST_TIMEOUT = 60.0
SCHEMA_HINT = """你必须只输出一个 JSON 对象：不要 markdown 代码块、不要任何解释，且符合以下 JSON Schema：
{schema}"""
REASK_HINT = "上次输出不是合法的 JSON。请只输出符合给定 schema 的 JSON 对象，不要任何解释或代码块标记。"


class LLMError(Exception):
    """LLM 调用统一异常。retryable=True 表示可重试（限流/网络），API 层据此提示用户。"""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def _is_retryable(exc: BaseException) -> bool:
    """429 / 5xx / 连接与超时可重试；400/401 等客户端错误重试无意义。"""
    if isinstance(exc, (APIConnectionError, APITimeoutError)):
        return True
    if isinstance(exc, APIStatusError):
        return exc.status_code == 429 or exc.status_code >= 500
    return False


def _build_client(settings) -> Any:
    """按配置构造 LLM 客户端（纯函数，便于单测；`_get_client` 负责缓存）。

    `LLM_MODE=fake` 只用于故障演练 / 压测（J6/J7）：确定性输出、可配分片延迟，
    不调用真实模型、不烧 token。默认 real；显式开启才生效，并打一条启动告警。
    测试仍通过 monkeypatch `_get_client` 注入，不受这里影响。
    """
    if settings.llm_mode == "fake":
        from app.llm_fake import FakeLLMClient

        logger.warning(
            "LLM_MODE=fake：使用确定性 FakeLLM（不调用真实模型）；"
            "调用前延迟 %.2fs、分片延迟 %.2fs。仅用于演练 / 压测",
            settings.llm_fake_call_delay_s,
            settings.llm_fake_delay_s,
        )
        return FakeLLMClient(
            delay_s=settings.llm_fake_delay_s,
            call_delay_s=settings.llm_fake_call_delay_s,
        )
    kwargs = {
        "api_key": settings.deepseek_api_key,
        "base_url": settings.deepseek_base_url,
        "timeout": REQUEST_TIMEOUT,
    }
    if observability.enabled():
        from langfuse.openai import AsyncOpenAI as TracingAsyncOpenAI

        return TracingAsyncOpenAI(**kwargs)
    return AsyncOpenAI(**kwargs)


@lru_cache
def _get_client() -> Any:
    """单例复用连接池；测试通过 monkeypatch 此函数注入 fake。

    配了 Langfuse key 时换 drop-in 客户端（LLM 调用自动成为 generation，带 usage →
    token 成本可统计，P1-M4）；未配置时用原生 SDK，零额外开销。
    """
    return _build_client(get_settings())


_guards: dict[str, reliability.UpstreamGuard] = {}


def _slot_tier(model: str | None) -> str:
    """模型档位 → LLM 槽位分组（flash / pro）。

    槽位是**全局**的（跨 worker 共享）：DeepSeek 的限流维度是账户级并发数，
    每 worker 各算 16 个槽 = 2 个 worker 就 32 个并发打上去（P4-E4 的核心动机）。
    """
    settings = get_settings()
    name = model or settings.deepseek_model
    return "pro" if name == settings.deepseek_pro_model else "flash"


async def _acquire_global_slot(tier: str) -> coordination.SlotLease | None:
    """取一个全局 LLM 槽。

    返回 None 只表示「Redis 模式但全局槽已满」——调用方必须按可重试错误
    拒绝，不能回落本地闸门（否则并发上限变成全局槽 + 每 worker 本地槽）。
    协调层基础设施不可用抛 CoordinationUnavailable，由调用方决定是否回退
    本地闸门（Redis 故障时的既有兜底）。

    **只有 Redis 模式才用全局槽**：memory 模式下进程内闸门（reliability.ConcurrencyGate）
    已经够用，再加一层就是双重限流。
    """
    settings = get_settings()
    if settings.coordination_backend != "redis":
        return None
    try:
        coordinator = coordination.get_coordinator(settings)
    except Exception as exc:  # noqa: BLE001 —— 协调层不可用 ≠ 槽位已满
        raise coordination.CoordinationUnavailable(
            f"协调层不可用：{exc}"
        ) from exc
    try:
        return await coordinator.acquire_slot(tier, timeout=settings.llm_acquire_timeout_s)
    except coordination.CoordinationUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 —— 未知故障按协调层不可用处理
        raise coordination.CoordinationUnavailable(
            f"获取全局 LLM 槽失败：{exc}"
        ) from exc


async def _release_global_slot(lease: coordination.SlotLease) -> None:
    """释放全局槽（失败不抛——TTL 会兜底）。"""
    try:
        await coordination.get_coordinator().release_slot(lease)
    except Exception as exc:  # noqa: BLE001
        logger.warning("释放全局 LLM 槽失败：%s", exc)


async def _renew_slot_loop(lease: coordination.SlotLease, interval_s: float) -> None:
    """长调用的槽位续租：每 interval 续一次，直到调用结束被 cancel。

    租约 TTL（默认 120s）短于一次长的报告/评分调用时，没有续租会让第二个
    worker 拿到同一个槽，全局并发上限被突破（P5-J9 审计）。
    """
    coordinator = coordination.get_coordinator()
    while True:
        await asyncio.sleep(interval_s)
        try:
            renewed = await coordinator.renew_slot(lease)
        except Exception as exc:  # noqa: BLE001 —— Redis 抖动不能终止续租
            logger.warning("LLM 槽续租异常（继续重试）：%s", exc)
            continue
        if not renewed:
            logger.warning("LLM 槽已不属于本请求（token 不匹配），停止续租")
            return


@asynccontextmanager
async def _upstream_slot(guard: reliability.UpstreamGuard, model: str | None, purpose: str | None = None):
    """上游并发保护：Redis 模式用全局槽，memory 模式用进程内闸门。

    两种模式的**断路器语义一致**（都走 guard.breaker），记账责任也一样
    （成功/失败由调用方调 record_success / record_failure）。

    J8：这里同时记录槽等待（按 tier）与调用结果（tier/purpose/outcome）；
    断路器状态在调用前后各刷新一次——record_failure 造成的开路也能被下一次采样看到。
    """
    tier = _slot_tier(model)
    started = time.monotonic()
    settings = get_settings()
    local_gate = settings.coordination_backend != "redis"
    lease: coordination.SlotLease | None = None
    renew_task: asyncio.Task[None] | None = None
    if not local_gate:
        try:
            lease = await _acquire_global_slot(tier)
        except coordination.CoordinationUnavailable as exc:
            # Redis 故障：允许回退本地闸门（上游保护不能因为 Redis 挂了就没了）。
            logger.warning("全局 LLM 槽不可用（回退本地闸门）：%s", exc)
            local_gate = True
    if lease is not None:
        # 槽租约短于长调用时会被第二个 worker 抢走；调用期间持续续租。
        renew_task = asyncio.create_task(
            _renew_slot_loop(lease, max(5.0, settings.llm_slot_lease_s / 3))
        )
    metrics.record_llm_slot_wait(tier, time.monotonic() - started)
    metrics.set_breaker_open(tier, guard.breaker.state is reliability.BreakerState.OPEN)
    try:
        if local_gate:
            async with guard.acquire():
                yield
        elif lease is None:
            # Redis 健康但全局槽全满：拒绝，不回落本地闸门（P4-E4 全局并发上限）。
            raise UpstreamBusy(f"{tier} 全局 LLM 槽已满，排队超时")
        else:
            async with guard.acquire_breaker():
                yield
    except UpstreamBusy:
        metrics.record_llm_call(tier, purpose, "busy")
        raise
    except Exception:
        metrics.record_llm_call(tier, purpose, "error")
        raise
    else:
        metrics.record_llm_call(tier, purpose, "ok")
    finally:
        metrics.set_breaker_open(tier, guard.breaker.state is reliability.BreakerState.OPEN)
        if renew_task is not None:
            renew_task.cancel()
            with suppress(asyncio.CancelledError):
                await renew_task
        if lease is not None:
            await _release_global_slot(lease)


def _guard_for(model: str | None) -> reliability.UpstreamGuard:
    """按模型名取（惰性建）保护器：flash / pro 各一组闸门 + 断路器（P2-M9）。

    进程内单例——多 worker 不共享保护状态（SPEC §11 已写明，demo 单进程形态成立）。
    """
    settings = get_settings()
    name = model or settings.deepseek_model
    guard = _guards.get(name)
    if guard is None:
        pro = name == settings.deepseek_pro_model
        guard = reliability.UpstreamGuard(
            name,
            limit=settings.llm_max_concurrency_pro if pro else settings.llm_max_concurrency_flash,
            acquire_timeout=settings.llm_acquire_timeout_s,
            threshold=settings.llm_breaker_threshold,
            cooldown=settings.llm_breaker_cooldown_s,
            counts_as_failure=_is_retryable,  # 只统计上游类失败，内容类不碰熔断
        )
        _guards[name] = guard
    return guard


def reset_reliability() -> None:
    """清空保护器（测试隔离用：单例状态跨用例会串味）。"""
    _guards.clear()


def _observation_kwargs(purpose: str | None) -> dict[str, Any]:
    """调用用途 → drop-in 的 `name`（成本按环节归因，P2-M10）。

    **只在 Langfuse 启用时给**：drop-in 的 `OpenAiArgsExtractor` 会把 `name` 摘掉，
    而原生 openai SDK 会把它当未知参数塞进请求体（DeepSeek 侧即 400）。
    """
    return {"name": purpose} if purpose and observability.enabled() else {}


@retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(NETWORK_RETRY_ATTEMPTS),
    wait=wait_exponential_jitter(initial=1, max=10),
    reraise=True,
)
async def _create(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    temperature: float,
    response_format: dict | None = None,
    model: str | None = None,
    purpose: str | None = None,
) -> Any:
    kwargs: dict[str, Any] = dict(_observation_kwargs(purpose))
    if response_format is not None:
        kwargs["response_format"] = response_format
    return await _get_client().chat.completions.create(
        model=model or get_settings().deepseek_model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
        extra_body={"thinking": {"type": "disabled"}},  # 坑位 1/2：阶段 1 全部关 thinking
        **kwargs,
    )


@retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(NETWORK_RETRY_ATTEMPTS),
    wait=wait_exponential_jitter(initial=1, max=10),
    reraise=True,
)
async def _create_stream(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    temperature: float,
    model: str | None = None,
    purpose: str | None = None,
) -> Any:
    """建立流式请求。**重试只覆盖这一步**（建连 + 响应头）——一旦开始吐字，重试就会
    把同一段话说两遍，中途断流交给上层抛错（用户侧「重试」= 重跑失败节点，语义已有）。

    `stream_options.include_usage`：usage 随最后一帧单独回来（choices 为空）。少了它，
    Langfuse 里的流式 generation 没有 token 数、成本读回恒为 0（P1-M4 的验收物）。
    """
    return await _get_client().chat.completions.create(
        model=model or get_settings().deepseek_model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
        extra_body={"thinking": {"type": "disabled"}},  # 坑位 1/2：流式下同样关 thinking
        stream=True,
        stream_options={"include_usage": True},
        **_observation_kwargs(purpose),
    )


async def stream_chat(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 2048,
    temperature: float = 0.7,
    model: str | None = None,
    purpose: str | None = None,
) -> AsyncIterator[str]:
    """流式文案调用：逐块产出正文增量（usage 块与空块不产出）。

    异常语义：建连失败已由 `_create_stream` 重试；**中途断流不重试**，
    统一抛 `LLMError`（`retryable` 反映错误性质，供前端提示）。
    闸门/断路器不通过（`UpstreamBusy`）→ 同抛可重试的 `LLMError`，调用方按降级处置。
    """
    guard = _guard_for(model)
    try:
        # 闸门持有期 = 整条流：流式响应体是长连接，只包住建连段等于没限流（P2-M9）
        async with _upstream_slot(guard, model, purpose):
            try:
                response = await _create_stream(
                    messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    model=model,
                    purpose=purpose,
                )
                async for chunk in response:
                    if not chunk.choices:
                        continue  # usage 块（choices 为空是正常形态，不是空响应）
                    content = chunk.choices[0].delta.content
                    if content:
                        yield content
            except Exception as exc:
                guard.record_failure(exc)
                raise LLMError(f"LLM 请求失败：{exc}", retryable=_is_retryable(exc)) from exc
            else:
                guard.record_success()
    except UpstreamBusy as exc:
        raise LLMError(f"LLM 暂时不可用：{exc}", retryable=True) from exc


async def _request(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    temperature: float,
    response_format: dict | None = None,
    model: str | None = None,
    purpose: str | None = None,
) -> str:
    """发一次请求并取正文；网络层异常统一转 LLMError，并过保护器（P2-M9）。"""
    guard = _guard_for(model)
    try:
        async with _upstream_slot(guard, model, purpose):
            try:
                response = await _create(
                    messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    response_format=response_format,
                    model=model,
                    purpose=purpose,
                )
            except Exception as exc:
                guard.record_failure(exc)
                raise LLMError(f"LLM 请求失败：{exc}", retryable=_is_retryable(exc)) from exc
            guard.record_success()
    except UpstreamBusy as exc:
        raise LLMError(f"LLM 暂时不可用：{exc}", retryable=True) from exc
    choices = response.choices
    if not choices:
        return ""
    return (choices[0].message.content or "").strip()


async def chat(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 2048,
    temperature: float = 0.7,
    model: str | None = None,
    on_delta: Callable[[str], None] | None = None,
    purpose: str | None = None,
) -> str:
    """文案类调用（开场/出题/追问/结束语）。**内部走流式**，逐块回调 `on_delta`。

    - 单实现纪律：展示类文案只有这一条路径（结构化另有 `chat_json`），流式与非流式
      若各写一套，关 thinking / 空输出重请求 / 错误映射就会各自漂移；
    - 空输出重请求 1 次（与既有语义一致）：**只在一个字都没吐时重试**——已吐字的
      重试会把同一段话说两遍，那种情况按空内容报错；
    - `on_delta` 缺省 None = 不做增量回调（evals / 脚本 / 单测调用不受影响）。

    model 缺省走 flash；深度档（v4-pro）由调用方显式传入（SPEC §3）。
    """
    current = messages
    for attempt in range(2):  # 首次 + 空输出重请求 1 次
        parts: list[str] = []
        async for piece in stream_chat(
            current, max_tokens=max_tokens, temperature=temperature, model=model, purpose=purpose
        ):
            parts.append(piece)
            if on_delta is not None:
                on_delta(piece)
        text = "".join(parts).strip()
        if text:
            return text
        if parts:
            break  # 只吐了空白：重发会重复已发出的块，按空内容处理
        if attempt == 0:
            current = [*messages, {"role": "user", "content": "（请继续输出）"}]
    raise LLMError("LLM 返回空内容", retryable=False)


def _with_schema_hint(messages: list[dict[str, Any]], schema: type[BaseModel]) -> list[dict[str, Any]]:
    """把目标 JSON Schema 注入上下文。

    DeepSeek 的 json_object 模式只保证"输出是 JSON"，字段约束得靠 prompt 说明；
    有 system 消息就追加在其末尾，否则新插一条——不改变原有对话轮次，也不就地改入参。
    """
    hint = SCHEMA_HINT.format(schema=json.dumps(schema.model_json_schema(), ensure_ascii=False))
    if messages and messages[0].get("role") == "system":
        return [{**messages[0], "content": f"{messages[0]['content']}\n\n{hint}"}, *messages[1:]]
    return [{"role": "system", "content": hint}, *messages]


async def chat_json(
    messages: list[dict[str, Any]],
    *,
    schema: type[T],
    max_tokens: int = 2048,
    temperature: float = 0.3,
    model: str | None = None,
    purpose: str | None = None,
) -> T:
    """结构化类调用（评分/提炼/报告）。json_object 模式 + Pydantic 校验，失败重请求 1 次。

    model 缺省走 flash；深度档（v4-pro）由调用方显式传入（SPEC §3）。
    """
    response_format = {"type": "json_object"}
    current = _with_schema_hint(messages, schema)
    last_error = ""
    for attempt in range(JSON_REASK_ATTEMPTS + 1):
        content = await _request(
            current,
            max_tokens=max_tokens,
            temperature=temperature,
            response_format=response_format,
            model=model,
            purpose=purpose,
        )
        try:
            return schema.model_validate_json(content)
        except ValidationError as exc:
            last_error = str(exc)
            logger.warning("chat_json 第 %d 次输出不合法（%s）：%s", attempt + 1, schema.__name__, last_error)
            current = [*current, {"role": "user", "content": REASK_HINT}]
    raise LLMError(f"结构化输出校验失败（重请求 {JSON_REASK_ATTEMPTS} 次后）：{last_error}", retryable=False)
