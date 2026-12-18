"""크레딧 원장 테스트. 가짜 LLM과 메모리 저장소로, 서버에서 차감하고 0이면 거절하는지 본다."""
import json
import threading

from fastapi.testclient import TestClient

from app import main
from app.main import app, store

client = TestClient(app)
UID = "local-user"  # AUTH=none 이면 모든 요청이 이 사용자다


def chat(message="안녕"):
    return client.post("/api/chat", json={"message": message})


def set_balance(target):
    """테스트 사용자의 잔액을 원하는 값으로 맞춘다(원장에 조정 줄을 쌓는다)."""
    client.get("/api/me")  # 가입 무료 크레딧이 먼저 쌓이게 한다
    gap = target - store.credit_balance(UID)
    if gap:
        store.add_credit(UID, gap, "test-adjust", f"test:{len(store.ledger)}:{gap}")


def test_message_spends_one_credit():
    set_balance(5)
    r = chat()
    assert r.status_code == 200 and '"type": "done"' in r.text
    assert store.credit_balance(UID) == 4
    assert store.credit_history(UID, 1)[0]["reason"] == "message"


def test_zero_balance_is_rejected_with_402():
    set_balance(0)
    r = chat()
    assert r.status_code == 402
    assert r.json() == {"error": "insufficient_credits", "message": main.NO_CREDITS, "balance": 0}
    assert store.credit_balance(UID) == 0


def test_crisis_message_is_answered_even_without_credits():
    set_balance(0)
    r = chat("요즘 너무 죽고 싶어")
    assert r.status_code == 200 and "109" in r.text
    assert store.credit_balance(UID) == 0  # 차감하지도 않는다


def test_signup_credits_are_given_once():
    before = len([x for x in store.ledger if x["reason"] == "signup"])
    client.get("/api/me"); client.get("/api/me"); client.get("/api/credits")
    assert len([x for x in store.ledger if x["reason"] == "signup" and x["user_id"] == UID]) == 1
    assert before <= 1


def test_failed_reply_is_refunded(monkeypatch):
    set_balance(3)

    def broken(*args, **kwargs):
        raise RuntimeError("모델 오류")
        yield  # 생성기로 만든다

    monkeypatch.setattr(main.agent, "run_turn", broken)
    r = chat()
    assert '"type": "error"' in r.text
    assert store.credit_balance(UID) == 3  # -1 다음에 +1(refund)이 쌓였다
    assert [x["reason"] for x in store.credit_history(UID, 2)] == ["refund", "message"]


def test_delete_data_keeps_ledger():
    set_balance(7)
    client.delete("/api/data")
    assert store.credit_balance(UID) == 7


def test_concurrent_spend_never_goes_below_zero():
    set_balance(1)
    results = []
    threads = [threading.Thread(target=lambda: results.append(store.spend_credit(UID, f"race:{i}:{id(results)}")))
               for i in range(10)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert sum(r is not None for r in results) == 1
    assert store.credit_balance(UID) == 0


def test_credits_api_shows_balance_and_history():
    set_balance(12)
    body = client.get("/api/credits").json()
    assert body["balance"] == 12 and body["per_message"] == 1 and len(body["history"]) <= 10
