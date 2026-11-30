"""J8-B：追踪开关与空操作的纯逻辑面（不启动 SDK、不联网）。"""

import pytest

from app import tracing


def test_disabled_without_endpoint(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    assert tracing.enabled() is False
    with tracing.turn_span("iv-1", "tech") as span:
        assert span is None


def test_explicitly_disabled(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert tracing.enabled() is False


def test_enabled_with_endpoint(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    assert tracing.enabled() is True


def test_configure_is_noop_when_disabled(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert tracing.configure(object()) is False


def test_redact_url_抹掉token但保留其他参数():
    result = tracing.redact_url("ws://host/api/asr?token=secret&x=1")

    assert "secret" not in result
    assert "token=" in result
    assert "x=1" in result


def test_redact_url_没有敏感参数时原样返回():
    value = "ws://host/api/asr?q=hello&x=1"
    assert tracing.redact_url(value) == value


def test_redact_span_url_attributes_覆盖常见属性():
    class FakeSpan:
        def __init__(self, attributes):
            self.attributes = dict(attributes)
            self.set = {}

        def set_attribute(self, key, value):
            self.set[key] = value
            self.attributes[key] = value

    span = FakeSpan({
        "http.url": "ws://host/api/asr?token=secret",
        "http.target": "/api/asr?token=secret",
        "url.full": "ws://host/api/asr?token=secret",
        "url.query": "token=secret&x=1",
        "http.request.header.authorization": "Bearer secret",
        "http.request.header.x-other": "keep",
        "other": "untouched",
    })

    tracing.redact_span_url_attributes(span)

    assert "secret" not in span.attributes["http.url"]
    assert "secret" not in span.attributes["http.target"]
    assert "secret" not in span.attributes["url.full"]
    assert "secret" not in span.attributes["url.query"]
    assert span.attributes["http.request.header.authorization"] == "[REDACTED]"
    assert span.attributes["http.request.header.x-other"] == "keep"
    assert span.attributes["other"] == "untouched"
