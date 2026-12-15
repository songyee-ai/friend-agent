"""크레딧 상품표. 금액과 크레딧 수는 이 한 곳에만 둔다.

화면은 GET /api/products 로 받은 목록을 그대로 보여 주고, 주문을 만들 때도 상품 ID만 보낸다.
금액은 서버가 여기서 찾으므로, 화면 코드의 금액을 바꿔도 주문 금액은 바뀌지 않는다.
"""

PRODUCTS = [
    {"id": "credits_100", "name": "크레딧 100개", "amount": 1000, "credits": 100},
    {"id": "credits_550", "name": "크레딧 550개", "amount": 5000, "credits": 550},
    {"id": "credits_1200", "name": "크레딧 1,200개", "amount": 10000, "credits": 1200},
]


def find(product_id):
    return next((p for p in PRODUCTS if p["id"] == product_id), None)
