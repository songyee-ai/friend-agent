"""Langfuse 계측 테스트. 실제 Langfuse로 보내지 않고, 보낼 기록을 메모리에 받아서 본다."""
import json

import pytest
from fastapi.testclient import TestClient

from app import tracing
from app.main import app


def test_mask_hides_personal_info():
    text = ("내 번호는 010-1234-5678, 메일은 me@example.com, 카드는 1234-5678-9012-3456, "
            "주민번호 900101-1234567, 계좌 110-123-456789, 비밀번호는 abc123!")
    masked = tracing.mask(data={"messages": [{"content": text}]})["messages"][0]["content"]
    for secret in ["010-1234-5678", "me@example.com", "1234-5678-9012-3456", "900101-1234567",
                   "110-123-456789", "abc123!"]:
        assert secret not in masked
    for label in ["[전화번호]", "[이메일]", "[카드번호]", "[주민등록번호]", "[계좌번호]", "[비밀번호]"]:
        assert label in masked


def test_mask_keeps_other_values():
    assert tracing.mask(data="내일 서울 날씨 어때?") == "내일 서울 날씨 어때?"
    # 날짜와 시각은 계좌 번호처럼 보여도 가리지 않는다. 도구에 넘긴 날짜가 맞았는지 봐야 한다
    assert tracing.mask(data={"date": "2026-12-16"}) == {"date": "2026-12-16"}
    assert tracing.mask(data="2026-12-16T08:00:00+09:00") == "2026-12-16T08:00:00+09:00"
    assert tracing.mask(data=3) == 3


def test_tracing_is_off_without_keys():
    assert not tracing.enabled()  # conftest 가 키를 비워 둔다


@pytest.fixture
def exported(monkeypatch):
    from langfuse import Langfuse, is_langfuse_span
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    client = Langfuse(public_key="pk-lf-test", secret_key="sk-lf-test", base_url="http://localhost:9",
                      mask=tracing.mask, should_export_span=is_langfuse_span, span_exporter=exporter)
    monkeypatch.setattr(tracing, "_client", client)
    yield exporter
    monkeypatch.setattr(tracing, "_client", None)


def test_one_chat_turn_is_one_trace(exported):
    r = TestClient(app).post("/api/chat", json={"message": "내일 서울 날씨 어때? 내 번호는 010-1234-5678"})
    assert r.status_code == 200
    spans = exported.get_finished_spans()
    names = [s.name for s in spans]
    for name in ["chat-turn", "safety", "choose-tools", "tool:get_weather", "reply", "memory-update"]:
        assert name in names, names
    # 스트리밍 중간에 컨텍스트가 끊기면 단계가 다른 트레이스로 갈라진다. 모두 같은 트레이스여야 한다.
    assert len({s.context.trace_id for s in spans}) == 1
    root = next(s for s in spans if s.name == "chat-turn")
    assert all(s.parent is not None for s in spans if s is not root)
    # 보내는 기록에 전화번호 원문이 없어야 한다
    dumped = json.dumps([dict(s.attributes) for s in spans], ensure_ascii=False)
    assert "010-1234-5678" not in dumped and "[전화번호]" in dumped
