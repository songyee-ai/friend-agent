"""화면 반응(좋아요, 별로예요, 신고)을 Langfuse 점수로 보내는 창구 테스트."""
from fastapi.testclient import TestClient

from app import tracing
from app.main import app, store

client = TestClient(app)


def reply(uid="local-user", trace_id="trace-1"):
    return store.add_message(uid, "assistant", "답", {"trace_id": trace_id})["id"]


class FakeClient:
    def __init__(self):
        self.scores = []

    def create_score(self, **kwargs):
        self.scores.append(kwargs)

    def flush(self):
        pass


def test_feedback_without_langfuse_is_ok():
    r = client.post("/api/feedback", json={"message_id": reply(), "value": False})
    assert r.json() == {"ok": True, "scored": False}


def test_feedback_and_report_become_scores(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(tracing, "_client", fake)
    mid = reply(trace_id="trace-9")
    assert client.post("/api/feedback", json={"message_id": mid, "value": False}).json()["scored"] is True
    assert client.post("/api/report", json={"message_id": mid, "reason": "사실과 다름"}).json()["scored"] is True
    assert [(s["trace_id"], s["name"], s["value"], s["data_type"]) for s in fake.scores] == \
        [("trace-9", "user-feedback", 0, "BOOLEAN"), ("trace-9", "report", 1, "BOOLEAN")]
    assert fake.scores[1]["comment"] == "사실과 다름"


def test_cannot_score_someone_elses_message(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(tracing, "_client", fake)
    other = reply(uid="other-user")
    assert client.post("/api/feedback", json={"message_id": other, "value": True}).status_code == 404
    assert client.post("/api/report", json={"message_id": other, "reason": ""}).status_code == 404
    assert fake.scores == []


def test_user_message_cannot_be_scored():
    mid = store.add_message("local-user", "user", "질문")["id"]
    assert client.post("/api/feedback", json={"message_id": mid, "value": True}).status_code == 404
