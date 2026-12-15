"""토스페이먼츠 결제 승인 API 호출.

근거 문서(토스페이먼츠 v2)
- 결제 승인: https://docs.tosspayments.com/reference.md (POST /v1/payments/confirm)
- 인증 헤더와 멱등키: https://docs.tosspayments.com/reference/using-api/authorization.md
시크릿 키는 TOSS_SECRET_KEY 에서만 받고, 로그와 응답에 남기지 않는다.
"""
import base64

import httpx

CONFIRM_URL = "https://api.tosspayments.com/v1/payments/confirm"


class PaymentError(Exception):
    """토스페이먼츠가 오류 코드로 응답했다(예: ALREADY_PROCESSED_PAYMENT, FORBIDDEN_REQUEST)."""

    def __init__(self, code, message, status):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


def idempotency_key(order_id):
    """같은 주문의 승인 요청은 언제 다시 보내도 같은 멱등키를 쓴다. 토스는 같은 키면 첫 응답을 그대로 돌려준다."""
    return f"confirm-{order_id}"


def confirm(secret_key, payment_key, order_id, amount):
    # Basic 인증: "시크릿키:" (비밀번호 없이 콜론만 붙임)를 base64 로 바꾼다
    token = base64.b64encode(f"{secret_key}:".encode()).decode()
    r = httpx.post(CONFIRM_URL, timeout=30,
                   json={"paymentKey": payment_key, "orderId": order_id, "amount": amount},
                   headers={"Authorization": f"Basic {token}", "Idempotency-Key": idempotency_key(order_id)})
    body = r.json()
    if r.status_code != 200:
        raise PaymentError(body.get("code", "UNKNOWN"), body.get("message", ""), r.status_code)
    return body
