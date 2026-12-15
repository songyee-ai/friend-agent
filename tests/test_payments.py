"""결제 테스트. 토스페이먼츠 승인 API는 가짜로 바꿔 끼우고, 서버의 검사와 크레딧 지급만 본다."""
import pytest
from fastapi.testclient import TestClient

from app import main, payments
from app.main import app, store

client = TestClient(app)
UID = "local-user"


@pytest.fixture
def toss(monkeypatch):
    """승인 API 호출을 기록하는 가짜. 기본은 성공(DONE) 응답."""
    calls = []

    def fake_confirm(secret_key, payment_key, order_id, amount):
        calls.append({"payment_key": payment_key, "order_id": order_id, "amount": amount})
        if fake_confirm.error:
            raise payments.PaymentError(*fake_confirm.error)
        return {"status": "DONE", "orderId": order_id, "totalAmount": amount, "approvedAt": "2026-12-15T15:00:00+09:00"}

    fake_confirm.error = None
    monkeypatch.setattr(main.payments, "confirm", fake_confirm)
    fake_confirm.calls = calls
    return fake_confirm


def new_order(product_id="credits_100", **extra):
    r = client.post("/api/orders", json={"product_id": product_id, **extra})
    assert r.status_code == 200
    return r.json()


def confirm(order, amount=None, payment_key="pay_test_1"):
    return client.post("/api/payments/confirm", json={
        "payment_key": payment_key, "order_id": order["order_id"], "amount": order["amount"] if amount is None else amount})


def test_products_come_from_server_table():
    items = client.get("/api/products").json()
    assert [(p["id"], p["amount"], p["credits"]) for p in items] == [
        ("credits_100", 1000, 100), ("credits_550", 5000, 550), ("credits_1200", 10000, 1200)]


def test_order_ignores_amount_sent_by_browser():
    order = new_order("credits_100", amount=1)  # 화면이 금액을 보내도 쓰지 않는다
    saved = store.get_order(order["order_id"])
    assert saved["amount"] == 1000 and saved["credits"] == 100 and saved["status"] == "pending"
    assert order["order_id"].startswith("ord_") and len(order["order_id"]) <= 64


def test_unknown_product_is_rejected():
    assert client.post("/api/orders", json={"product_id": "free_million"}).status_code == 404


def test_confirm_adds_credits_once(toss):
    client.get("/api/me")
    before = store.credit_balance(UID)
    order = new_order()
    r = confirm(order)
    assert r.status_code == 200 and r.json()["credits"] == 100
    assert store.credit_balance(UID) == before + 100
    saved = store.get_order(order["order_id"])
    assert saved["status"] == "done" and saved["payment_key"] == "pay_test_1" and saved["approved_at"]
    assert any(x["ref"] == f"order:{order['order_id']}" and x["delta"] == 100 for x in store.ledger)


def test_amount_mismatch_never_calls_toss(toss):
    before = store.credit_balance(UID)
    order = new_order()
    r = confirm(order, amount=100)
    assert r.status_code == 400
    assert toss.calls == []                                    # 승인 API를 부르지 않는다
    assert store.get_order(order["order_id"])["status"] == "pending"  # 주문은 대기로 둔다
    assert store.credit_balance(UID) == before                 # 원장도 그대로


def test_someone_elses_order_is_not_found(toss):
    other = store.create_order("someone-else", "ord_other_user_order", {"id": "credits_100", "amount": 1000, "credits": 100})
    r = confirm({"order_id": other["id"], "amount": 1000})
    assert r.status_code == 404 and toss.calls == []


def test_confirm_twice_gives_credits_once(toss):
    before = store.credit_balance(UID)
    order = new_order()
    assert confirm(order).status_code == 200
    second = confirm(order)  # 새로고침
    assert second.status_code == 200 and second.json()["already"] is True
    assert len(toss.calls) == 1
    assert store.credit_balance(UID) == before + 100


def test_toss_error_fails_order_without_credits(toss):
    toss.error = ("REJECT_CARD_COMPANY", "카드사에서 거절했습니다", 403)
    before = store.credit_balance(UID)
    order = new_order()
    assert confirm(order).status_code == 400
    assert store.get_order(order["order_id"])["status"] == "failed"
    assert store.credit_balance(UID) == before


def test_fail_api_only_changes_pending_orders(toss):
    pending = new_order()
    assert client.post(f"/api/orders/{pending['order_id']}/fail", json={"code": "PAY_PROCESS_CANCELED"}).json()["changed"]
    assert store.get_order(pending["order_id"])["status"] == "failed"

    done = new_order()
    confirm(done)
    assert not client.post(f"/api/orders/{done['order_id']}/fail", json={"code": "X"}).json()["changed"]
    assert store.get_order(done["order_id"])["status"] == "done"  # 완료된 주문은 실패로 되돌리지 않는다


def test_secret_key_is_not_sent_to_browser():
    cfg = client.get("/api/config").json()
    assert cfg["toss_client_key"] == "test_gck_dummy"
    assert "test_gsk" not in str(cfg)


def test_result_pages_open_the_app():
    for path in ("/payments/success?orderId=x", "/payments/fail?code=PAY_PROCESS_CANCELED"):
        r = client.get(path)
        assert r.status_code == 200 and "openShop" in r.text


def test_same_order_uses_same_idempotency_key():
    assert payments.idempotency_key("ord_abc") == payments.idempotency_key("ord_abc") == "confirm-ord_abc"


def test_access_log_hides_payment_key():
    import logging
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', (
        "127.0.0.1:1", "GET", "/payments/success?paymentType=NORMAL&orderId=ord_1&paymentKey=tgen_ABCDEFGH1234&amount=1000",
        "1.1", 200), None)
    main.HidePaymentKey().filter(record)
    line = record.getMessage()
    assert "tgen_ABCDEFGH1234" not in line and "paymentKey=***1234&amount=1000" in line


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


def test_confirm_retries_same_key_while_processing(monkeypatch):
    """첫 요청이 처리 중(409)이면 키를 바꾸지 않고 같은 키로 다시 묻는다."""
    sent = []
    answers = [FakeResponse(409, {"code": "IDEMPOTENT_REQUEST_PROCESSING", "message": "처리 중"}),
               FakeResponse(200, {"status": "DONE", "orderId": "ord_retry", "totalAmount": 1000})]

    def fake_post(url, json, headers, timeout):
        sent.append(headers["Idempotency-Key"])
        return answers.pop(0)

    monkeypatch.setattr(payments.httpx, "post", fake_post)
    monkeypatch.setattr(payments.time, "sleep", lambda s: None)
    result = payments.confirm("test_gsk_dummy", "pay_x", "ord_retry", 1000)
    assert result["status"] == "DONE"
    assert sent == ["confirm-ord_retry", "confirm-ord_retry"]


def test_processing_or_already_processed_keeps_order_pending(toss):
    for code in ("IDEMPOTENT_REQUEST_PROCESSING", "ALREADY_PROCESSED_PAYMENT"):
        toss.error = (code, "", 409)
        order = new_order()
        confirm(order)
        assert store.get_order(order["order_id"])["status"] == "pending"  # 승인됐을 수 있으니 실패로 바꾸지 않는다


def test_two_confirms_at_the_same_time_give_credits_once(toss, monkeypatch):
    """두 요청이 거의 동시에 와서 둘 다 '대기'를 읽어도, 완료 처리는 한 번만 성공해 크레딧이 한 번만 쌓인다."""
    import threading
    order = new_order()
    before = store.credit_balance(UID)
    barrier = threading.Barrier(2)
    real_get = store.get_order

    def slow_get(order_id):
        o = real_get(order_id)
        barrier.wait(timeout=5)  # 두 요청이 모두 '대기' 상태를 읽은 뒤에 진행하게 맞춘다
        return o

    monkeypatch.setattr(store, "get_order", slow_get)
    results = []
    threads = [threading.Thread(target=lambda: results.append(confirm(order).status_code)) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert results == [200, 200]
    assert len(toss.calls) == 2                       # 주문 상태 확인은 둘 다 통과했다(한 겹이 뚫림)
    assert store.credit_balance(UID) == before + 100  # 그래도 크레딧은 한 번만
    assert sum(1 for x in store.ledger if x["ref"] == f"order:{order['order_id']}") == 1


def test_order_status_for_refreshed_success_page(toss):
    """성공 화면을 새로고침하면 승인 대신 주문 조회로 결과를 보여 준다. 남의 주문은 볼 수 없다."""
    order = new_order()
    confirm(order)
    body = client.get(f"/api/orders/{order['order_id']}").json()
    assert body["status"] == "done" and body["credits"] == 100
    assert len(toss.calls) == 1
    other = store.create_order("someone-else", "ord_other_status_check", {"id": "credits_100", "amount": 1000, "credits": 100})
    assert client.get(f"/api/orders/{other['id']}").status_code == 404
