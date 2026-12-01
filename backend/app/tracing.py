"""OpenTelemetry 追踪（P5-J8-B）。

口径：

- **默认关闭**：只有 `OTEL_EXPORTER_OTLP_ENDPOINT` 设置且 `OTEL_SDK_DISABLED` 不为 true
  才初始化——本地 / 测试零网络依赖、零额外开销；
- **应用侧全采样**（SDK 默认 parentbased_always_on），由 collector 做 tail sampling
  （错误 100% / 正常 10%）；应用侧不丢错误样本；
- 只做 HTTP（FastAPI）/ httpx / psycopg / redis 的自动化 instrumentation，
  外加 LangGraph **轮次**的手工 span——没有官方 LangGraph instrumentor，
  包内部节点只会产生噪音；
- Langfuse 的 trace_id 由场次派生，与 OTel trace_id **不同源**；在轮次 span 上写
  `langfuse.trace_id` attribute 做显式关联，不宣称同一个 id。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_configured = False

# Langfuse 的私有 TracerProvider 会在 turn_span 内把「当前 span」换成自己的 span；
# 失败标记必须回到 OTel 的 interview.turn 上，否则 collector 的错误采样看不到
# （P5-J9 审计：错误可能被当成功样本丢掉）。
_turn_span: ContextVar[object | None] = ContextVar("marda_turn_span", default=None)

# 会话 JWT / 票据可能出现在 WS 的 query 里（浏览器 WebSocket 不能带 Authorization 头）。
# OTel ASGI middleware 会把 query 拼进 http.url / http.target / url.query；默认的
# redact_url 只处理 AWS/Signature 四类参数，不含 token。这里在导出前统一打码。
SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "id_token", "refresh_token", "jwt", "ticket",
})
REDACTED = "[REDACTED]"


def redact_query(query: str) -> str:
    """把 query 里的敏感参数值替换成 [REDACTED]；没有敏感参数时原样返回。"""
    if not query:
        return query
    pairs = parse_qsl(query, keep_blank_values=True)
    changed = False
    redacted: list[tuple[str, str]] = []
    for key, value in pairs:
        if key.lower() in SENSITIVE_QUERY_KEYS:
            redacted.append((key, REDACTED))
            changed = True
        else:
            redacted.append((key, value))
    return urlencode(redacted, doseq=True) if changed else query


def redact_url(value: str) -> str:
    """抹掉 URL/路径中的敏感 query 参数；不改变其他部分。"""
    parts = urlsplit(value)
    if not parts.query:
        return value
    query = redact_query(parts.query)
    if query == parts.query:
        return value
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def redact_span_url_attributes(span) -> None:
    """导出前清洗 span 上的 URL / 认证头属性（SpanProcessor.on_start 调用）。"""
    attributes = getattr(span, "attributes", None) or {}
    for key in ("http.url", "url.full", "http.target"):
        value = attributes.get(key)
        if isinstance(value, str):
            span.set_attribute(key, redact_url(value))
    value = attributes.get("url.query")
    if isinstance(value, str):
        span.set_attribute("url.query", redact_query(value))
    # 若部署开启 header capture，Authorization/Cookie 同样不能进 trace。
    for key in list(attributes):
        lower = key.lower()
        if lower.startswith("http.request.header.") and (
            "authorization" in lower or "cookie" in lower or "token" in lower
        ):
            span.set_attribute(key, REDACTED)


def enabled() -> bool:
    """Endpoint 配了且没有被显式禁用才启用。"""
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        return False
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))


def configure(app) -> bool:
    """给 FastAPI app 装 instrumentation；返回是否真的启用。"""
    global _configured
    if _configured or not enabled():
        return False
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    service_name = os.environ.get("OTEL_SERVICE_NAME", "marda-api")
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    endpoint = os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/")
    if not endpoint.endswith("/v1/traces"):
        endpoint += "/v1/traces"
    # 先清洗 URL 属性，再交给批量导出器；ASR 的 JWT 在 query 里，不能进 Jaeger。
    from opentelemetry.sdk.trace import SpanProcessor

    class _RedactUrlProcessor(SpanProcessor):
        def on_start(self, span, parent_context=None):
            redact_span_url_attributes(span)

        def on_end(self, span):
            pass

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=30_000):
            return True

    provider.add_span_processor(_RedactUrlProcessor())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)

    # **用通用 ASGI middleware，不用 FastAPIInstrumentor**：FastAPI 0.141 / Starlette 1.6
    # 下 FastAPIInstrumentor 静默不产生 HTTP span（实测 Jaeger 只有 psycopg span）；
    # ASGI 协议稳定，OpenTelemetryMiddleware 不依赖框架内部 hook。
    # exclude_spans：默认每个 send/receive 消息一个 INTERNAL span——SSE 的每个 delta、
    # /api/asr 的每个音频帧都会生成，长面试可上万 span；只保留 server span。
    app.add_middleware(
        OpenTelemetryMiddleware,
        excluded_urls="healthz,readyz,metrics",
        exclude_spans=["receive", "send"],
    )
    HTTPXClientInstrumentor().instrument()
    PsycopgInstrumentor().instrument()
    RedisInstrumentor().instrument()
    _configured = True
    return True


def langfuse_trace_id(interview_id: str) -> str:
    """场次 → Langfuse trace_id；未配置 Langfuse 时为空（不建客户端）。"""
    from app import observability

    if not observability.enabled():
        return ""
    try:
        return observability.get_client().create_trace_id(seed=interview_id)
    except Exception:  # noqa: BLE001 —— 关联失败不该影响面试
        return ""


def mark_error(exc: BaseException) -> None:
    """把当前 span 标成 ERROR（供吞掉异常后发 SSE error 的分支调用）。

    `_run` 捕获 LLMError / GraphRecursionError / PersistFailedError 后不再抛出；
    不显式标记的话 collector 的 errors 100% 策略会把失败轮次当成功样本丢掉。
    """
    if not enabled():
        return
    from opentelemetry import trace as otel_trace
    from opentelemetry.trace import Status, StatusCode

    span = _turn_span.get() or otel_trace.get_current_span()
    if span.is_recording():
        span.set_status(Status(StatusCode.ERROR, str(exc)))


@contextmanager
def turn_span(interview_id: str, interview_type: str) -> Iterator[object | None]:
    """一轮问答的 span（未启用时为空操作，调用点不必分支）。"""
    if not enabled():
        yield None
        return
    from opentelemetry import trace as otel_trace

    attributes: dict[str, str] = {
        "interview.id": interview_id,
        "interview.type": interview_type,
    }
    langfuse_id = langfuse_trace_id(interview_id)
    if langfuse_id:
        attributes["langfuse.trace_id"] = langfuse_id
    span = otel_trace.get_tracer("marda").start_span("interview.turn", attributes=attributes)
    token = _turn_span.set(span)
    try:
        with otel_trace.use_span(span, end_on_exit=True):
            yield span
    finally:
        _turn_span.reset(token)
