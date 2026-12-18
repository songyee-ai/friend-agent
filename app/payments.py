"""토스페이먼츠 결제 승인 API 호출.

근거 문서(토스페이먼츠 v2)
- 결제 승인: https://docs.tosspayments.com/reference.md (POST /v1/payments/confirm)
- 인증 헤더와 멱등키: https://docs.tosspayments.com/reference/using-api/authorization.md
시크릿 키는 TOSS_SECRET_KEY 에서만 받고, 로그와 응답에 남기지 않는다.
"""
import base64
import time

import httpx

from app.logs import log

CONFIRM_URL = "https://api.tosspayments.com/v1/payments/confirm"

# 이 오류들은 토스에서 이미 승인됐을 수 있다는 뜻이라 주문을 실패로 바꾸지 않는다
KEEP_PENDING = {"ALREADY_PROCESSED_PAYMENT", "IDEMPOTENT_REQUEST_PROCESSING"}


class PaymentError(Exception):
    """토스페이먼츠가 오류 코드로 응답했다(예: ALREADY_PROCESSED_PAYMENT, FORBIDDEN_REQUEST)."""

    def __init__(self, code, message, status):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


def idempotency_key(order_id):
    """같은 주문의 승인 요청은 언제 다시 보내도 같은 멱등키를 쓴다. 토스는 같은 키면 첫 응답을 그대로 돌려준다."""
    return f"confirm-{order_id}"


def confirm(secret_key, payment_key, order_id, amount, attempts=3, wait=1.0):
    # Basic 인증: "시크릿키:" (비밀번호 없이 콜론만 붙임)를 base64 로 바꾼다
    token = base64.b64encode(f"{secret_key}:".encode()).decode()
    key = idempotency_key(order_id)
    for attempt in range(1, attempts + 1):
        # 시크릿 키와 paymentKey 전체는 남기지 않는다
        log("INFO", "결제 승인 요청", order_id=order_id, idempotency_key=key, attempt=attempt)
        r = httpx.post(CONFIRM_URL, timeout=30,
                       json={"paymentKey": payment_key, "orderId": order_id, "amount": amount},
                       headers={"Authorization": f"Basic {token}", "Idempotency-Key": key})
        body = r.json()
        if r.status_code == 200:
            return body
        code = body.get("code", "UNKNOWN")
        # 같은 키의 첫 요청이 아직 처리 중이다. 키를 바꾸지 않고 잠시 뒤 같은 키로 다시 물어 결과를 받는다
        if code == "IDEMPOTENT_REQUEST_PROCESSING" and attempt < attempts:
            time.sleep(wait)
            continue
        raise PaymentError(code, body.get("message", ""), r.status_code)
