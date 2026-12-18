"""모델이 고른 도구를 코드가 다시 확인하는 안전장치 테스트. 모델 대신 정해진 답을 돌려주는 가짜를 쓴다."""
from datetime import datetime
from zoneinfo import ZoneInfo

from app import when
from app.router import model_choose

NOW = datetime(2026, 12, 15, 15, 52, tzinfo=ZoneInfo("Asia/Seoul"))  # 화요일


class StubLLM:
    can_reason = True
    model = "stub"

    def __init__(self, answer):
        self.answer = answer

    def complete_json(self, system, user):
        return self.answer


def reminder(due_at, text="이사 가기"):
    return {"tools": [{"name": "create_reminder", "args": {"text": text, "due_at": due_at}}],
            "confidence": 1.0, "reason": "테스트"}


def test_fix_weekday_uses_next_week_saturday():
    assert when.fix_weekday("2026-12-24T09:00:00+09:00", "다음 주 토요일에 알려 줘", NOW) == \
        ("2026-12-26T09:00:00+09:00", True)


def test_fix_weekday_keeps_matching_or_missing_weekday():
    assert when.fix_weekday("2026-12-19", "토요일 날씨 어때?", NOW) == ("2026-12-19", False)
    assert when.fix_weekday("2026-12-26", "토요일 날씨 어때?", NOW) == ("2026-12-26", False)  # 다음 주로 본 것도 요일은 맞다
    assert when.fix_weekday("2026-12-16", "내일 날씨 어때?", NOW) == ("2026-12-16", False)


def test_reminder_without_request_is_dropped():
    choice = model_choose("나 다음 주 토요일에 이사 가", [], NOW, "서울", StubLLM(reminder("2026-12-24T09:00:00+09:00")))
    assert choice.tools == []
    assert any("부탁이 없어" in g for g in choice.guards)


def test_requested_reminder_gets_correct_weekday():
    choice = model_choose("다음 주 토요일 아침에 이사 간다고 알려 줘", [], NOW, "서울",
                          StubLLM(reminder("2026-12-24T08:00:00+09:00")))
    assert choice.tools[0]["args"]["due_at"] == "2026-12-26T08:00:00+09:00"
    assert any("요일" in g for g in choice.guards)


def test_memory_date_follows_weekday_in_message():
    assert when.fix_date_label("12월 24일(토) 이사", "나 다음 주 토요일에 이사 가", NOW) == ("12월 26일(토) 이사", True)


def test_memory_date_keeps_date_when_no_weekday_in_message():
    # 메시지에 요일이 없으면 날짜를 믿고 요일만 고친다
    assert when.fix_date_label("12월 24일(토) 친구 생일", "24일이 친구 생일이야", NOW) == ("12월 24일(목) 친구 생일", True)
    assert when.fix_date_label("12월 26일(토) 이사", "다음 주 토요일 이사", NOW) == ("12월 26일(토) 이사", False)
    assert when.fix_date_label("고양이를 좋아함", "고양이 좋아해", NOW) == ("고양이를 좋아함", False)


def test_update_memories_fixes_wrong_weekday():
    from app import memory
    from app.store.base import make_store
    from app.config import load_settings

    class MemoryLLM(StubLLM):
        def complete_json(self, system, user):
            return {"add": [{"kind": "event", "text": "12월 24일(토) 이사"}], "update": [], "remove": []}

    store = make_store(load_settings())
    changes = memory.update_memories(store, "guard-user", "나 다음 주 토요일에 이사 가", "그렇구나", NOW, MemoryLLM(None))
    assert [m["text"] for m in changes["added"]] == ["12월 26일(토) 이사"]
