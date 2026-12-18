"""AI 친구 에이전트 서비스.

화면(/)과 API를 FastAPI 하나가 함께 제공한다.
- /health, /version: 서비스 상태와 배포 버전
- /api/config: 화면이 쓰는 설정(로그인 방식, 개발용 패널 표시 여부)
- /api/character, /api/settings: 고른 친구(사투리 캐릭터 프리셋)와 사용자 설정(날씨 기준 지역)
- /api/chat: 메시지 한 턴. 결과를 이벤트(JSON 한 줄씩)로 스트리밍한다
- /api/greeting: 앱을 열 때 먼저 말 걸기
- /api/ocr: 사진 속 글자 읽기(OCR_ENABLED=true 일 때)
- /api/memories, /api/reminders, /api/data: 기억, 약속, 내 데이터 관리
"""
import html
import json
import logging
import os
import re
import time
import uuid

import httpx
from fastapi import Depends, FastAPI, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import agent, ocr, payments, products, tracing, when
from app.auth import Auth, User
from app.config import ROOT, load_settings
from app.llm import make_llm
from app.logs import log
from app.persona import DEFAULT_CHARACTER, PRESETS, build_persona, clean_character, preset_id, public_preset
from app.safety import is_crisis
from app.store.base import make_store
from app.tools import CITIES

settings = load_settings()  # 꼭 필요한 값이 없으면 여기서 종료한다
tracing.setup(settings)  # .env 를 읽은 뒤에 켠다. Langfuse 키가 없으면 계측을 끄고 앱은 그대로 돈다
llm = make_llm(settings)
store = make_store(settings)
current_user = Auth(settings)

# FastAPI 기본 요청 추적을 끈다. 켜 두면 Cloud Run의 추적 헤더를 이어받아 chat-turn 이 새 트레이스가 되지 못하고 빠진다.
app = FastAPI(title="AI 친구 에이전트", telemetry={"tracing": False})
# 친구 고르기 화면의 캐릭터 이미지(static/characters/<아이디>.png). 이미지가 없으면 404이고, 화면은 아바타 이모지를 보여 준다.
# 이미지 폴더만 연결해서 static/ 안의 다른 파일(index.html 원본 등)은 이 경로로 열리지 않게 한다.
app.mount("/static/characters", StaticFiles(directory=ROOT / "static" / "characters"), name="characters")


class HidePaymentKey(logging.Filter):
    """결제 성공 주소(/payments/success?paymentKey=...)가 웹 서버 접근 로그에 그대로 남지 않게 끝 4자리만 남긴다."""
    PATTERN = re.compile(r"(paymentKey=)[^&\s\"]*?([^&\s\"]{4})(?=[&\s\"]|$)")

    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(self.PATTERN.sub(r"\1***\2", a) if isinstance(a, str) else a for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(HidePaymentKey())

# 시작 지연 스위치(배포 시험용). 포트는 바로 열지만 정한 시간 동안은 준비 중이라 모든 요청에 503을 돌려준다.
# AI 서비스가 시작할 때 모델 설정이나 색인을 불러오느라 늦게 준비되는 상황을 흉내 낸다. 기본값 0(끔).
SLOW_START_SECONDS = float(os.environ.get("SLOW_START_SECONDS", "0") or 0)
READY_AT = time.time() + SLOW_START_SECONDS
if SLOW_START_SECONDS:
    log("WARNING", f"시작 지연 스위치가 켜져 있습니다. {SLOW_START_SECONDS:.0f}초 동안 준비 중으로 응답합니다.")


@app.middleware("http")
async def not_ready_yet(request, call_next):
    if time.time() < READY_AT:
        return JSONResponse({"status": "starting"}, status_code=503)
    return await call_next(request)


def get_llm():
    """테스트에서는 이 함수를 가짜 LLM을 돌려주는 함수로 바꿔 끼운다."""
    return llm


class ChatRequest(BaseModel):
    message: str


class SettingsRequest(BaseModel):
    location: str | None = None
    timezone: str | None = None


class ReportRequest(BaseModel):
    message_id: int
    reason: str = ""


class OrderRequest(BaseModel):
    product_id: str  # 금액은 받지 않는다. 서버가 상품표에서 찾는다


class ConfirmRequest(BaseModel):
    payment_key: str
    order_id: str
    amount: int


class FailRequest(BaseModel):
    code: str = ""


class FeedbackRequest(BaseModel):
    message_id: int
    value: bool  # 좋아요 True, 별로예요 False


@app.get("/", response_class=HTMLResponse)
def home():
    page = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    banner = "" if settings.env in ("production", "local") else f'<div class="banner">테스트 환경 ({settings.env})</div>'
    if os.environ.get("BANNER"):  # 이미지를 새로 만들지 않고 환경변수만 바꿔 새 리비전을 만들 때 쓰는 화면 문구
        banner += f'<div class="banner">{html.escape(os.environ["BANNER"][:80])}</div>'
    return page.replace("<!--ENV_BANNER-->", banner)


# 토스페이먼츠가 결제 뒤 돌려보내는 주소. 같은 화면을 열고, 화면 코드가 주소를 보고 결과를 처리한다
@app.get("/payments/success", response_class=HTMLResponse)
@app.get("/payments/fail", response_class=HTMLResponse)
def payment_result_page():
    return home()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/version")
def version():
    return {"commit": settings.commit, "revision": settings.revision, "env": settings.env,
            "llm": settings.provider, "model": settings.model, "storage": settings.storage, "auth": settings.auth,
            "banner": os.environ.get("BANNER", "")}


@app.get("/api/config")
def config():
    # publishable key 는 브라우저에 공개해도 되는 키다. secret key 는 절대 여기에 넣지 않는다.
    return {"env": settings.env, "auth": settings.auth, "storage": settings.storage,
            "supabase_url": settings.supabase_url if settings.auth == "supabase" else "",
            "supabase_publishable_key": settings.supabase_publishable_key if settings.auth == "supabase" else "",
            "google_login": settings.google_login, "show_turn_panel": settings.show_turn_panel,
            "ocr_enabled": settings.ocr_enabled,
            "toss_client_key": settings.toss_client_key,  # 클라이언트 키만. 시크릿 키는 절대 넣지 않는다
            # 친구 고르기 화면용 값만 내보낸다. 성격, 말투 칸 같은 지시문용 값은 넣지 않는다
            "presets": [public_preset(pid) for pid in PRESETS], "default_preset": DEFAULT_CHARACTER["preset"],
            "cities": list(CITIES)}


def ensure_signup_credits(user):
    """처음 온 사용자에게 무료 크레딧을 한 번 쌓는다. ref 가 유일해서 여러 번 불러도 한 번만 쌓인다."""
    if store.add_credit(user.id, settings.free_credits, "signup", f"signup:{user.id}"):
        log("INFO", "가입 무료 크레딧", amount=settings.free_credits)


NO_CREDITS = "크레딧을 모두 썼어요. 충전하면 바로 대화를 이어갈 수 있어요."


@app.get("/api/me")
def me(user: User = Depends(current_user)):
    ensure_signup_credits(user)
    return {"id": user.id, "anonymous": user.anonymous, "email": user.email,
            # 예전에 직접 만든 캐릭터만 남아 있으면 False 라서 화면이 친구 고르기부터 보여 줄 수 있다
            "has_character": preset_id(store.get_character(user.id)) is not None}


# ── 캐릭터와 설정 ──────────────────────────────────────────────────

def public_message(m):
    """화면에 보낼 메시지 모양. 개발용 패널이 꺼져 있으면 meta 를 비우되, 친구 바꾸기 표시는 남긴다(구분선을 그려야 한다)."""
    meta = m["meta"]
    if not settings.show_turn_panel:
        meta = {"action": "switch", "character": meta.get("character")} if meta.get("action") == "switch" else {}
    return {"id": m["id"], "role": m["role"], "content": m["content"], "meta": meta,
            "created_at": m["created_at"].isoformat()}


@app.get("/api/character")
def get_character(user: User = Depends(current_user)):
    saved = preset_id(store.get_character(user.id))
    return {"character": public_preset(saved or DEFAULT_CHARACTER["preset"]), "saved": saved is not None}


@app.put("/api/character")
def put_character(data: dict, user: User = Depends(current_user)):
    """{"preset": "jeolla", "location": "광주"(선택)}. 친구가 실제로 바뀌면(처음 고를 때 포함) LLM을 부르지 않고
    그 친구의 첫 인사를 대화 기록에 저장한다. 날씨 기준 지역은 캐릭터와 따로 사용자 설정에 저장한다."""
    before = preset_id(store.get_character(user.id))
    c = clean_character(data)
    store.save_character(user.id, c)
    location = data.get("location")
    if isinstance(location, str) and location in CITIES:
        store.save_settings(user.id, {"location": location})
    message = None
    if c["preset"] != before:
        greeting = PRESETS[c["preset"]]["screen"]["greeting"]
        saved = store.add_message(user.id, "assistant", greeting, {"action": "switch", "character": c["preset"]})
        message = public_message(saved)
    log("INFO", "캐릭터 저장", character=c["preset"], changed=message is not None)
    return {"character": public_preset(c["preset"]), "changed": message is not None, "message": message,
            "settings": store.get_settings(user.id)}


@app.post("/api/character/preview")
def preview_character(data: dict, user: User = Depends(current_user)):
    """{"preset": "jeju"} 의 지시문 전체. 개발용 패널에서만 쓰므로 패널이 꺼진 환경(production)에서는 없는 주소처럼 404."""
    if not settings.show_turn_panel:
        raise HTTPException(404)
    return {"prompt": build_persona(clean_character(data))}


@app.get("/api/settings")
def get_settings(user: User = Depends(current_user)):
    return store.get_settings(user.id)


@app.put("/api/settings")
def put_settings(req: SettingsRequest, user: User = Depends(current_user)):
    changes = {}
    if req.location in CITIES:
        changes["location"] = req.location
    if req.timezone:
        changes["timezone"] = req.timezone if req.timezone == "Asia/Seoul" else "Asia/Seoul"  # 지금은 한국 시간만
    store.save_settings(user.id, changes)
    return store.get_settings(user.id)


# ── 대화 ───────────────────────────────────────────────────────────

@app.get("/api/messages")
def messages(user: User = Depends(current_user)):
    return [public_message(m) for m in store.recent_messages(user.id, 50)]


@app.post("/api/chat")
def chat(req: ChatRequest, user: User = Depends(current_user), model=Depends(get_llm)):
    message = req.message.strip()[:1000]
    if not message:
        raise HTTPException(400, "메시지가 비어 있습니다")

    # 크레딧: 메시지를 받자마자 서버에서 차감한다(잔액 확인과 차감이 한 번에 일어나 동시 요청도 막힌다).
    # 위기 메시지는 크레딧과 상관없이 안전 안내를 받아야 하므로 막지도 차감하지도 않는다.
    ensure_signup_credits(user)  # /api/me 를 거치지 않고 바로 부르는 경우
    spent_ref = None
    if not is_crisis(message):
        spent_ref = f"message:{uuid.uuid4()}"
        if store.spend_credit(user.id, spent_ref) is None:
            log("INFO", "크레딧 부족으로 거절")
            return JSONResponse({"error": "insufficient_credits", "message": NO_CREDITS, "balance": 0}, status_code=402)

    def events():
        try:
            for event in agent.run_turn(message, user.id, model, store, settings.show_turn_panel):
                yield json.dumps(event, ensure_ascii=False, default=str) + "\n"
        except Exception as error:
            log("ERROR", "대화 처리 실패", error=type(error).__name__)
            if spent_ref:  # 답을 만들지 못했으면 지우지 않고 되돌리는 줄을 쌓는다
                store.add_credit(user.id, 1, "refund", f"refund:{spent_ref}")
            yield json.dumps({"type": "error", "message": "답을 만들지 못했어요. 잠시 뒤 다시 보내 주세요."}, ensure_ascii=False) + "\n"
        finally:
            tracing.flush()  # 트레이스가 끝난 뒤, 응답을 닫기 전에 보낸다

    return StreamingResponse(tracing.in_one_context(events()), media_type="application/x-ndjson")


@app.post("/api/greeting")
def greeting(user: User = Depends(current_user), model=Depends(get_llm)):
    result = agent.greet(user.id, model, store)
    tracing.flush()
    return {"greeting": result}


@app.post("/api/ocr")
async def read_photo(photo: UploadFile, user: User = Depends(current_user)):
    if not settings.ocr_enabled:
        raise HTTPException(404, "사진 글자 읽기가 꺼져 있습니다")
    try:
        return {"text": ocr.read_text(await photo.read())}
    except ocr.OcrError as error:
        raise HTTPException(500, str(error)) from error


def own_reply(user, message_id):
    """로그인한 사용자의 캐릭터 답인지 서버에서 확인한다. 남의 메시지 번호를 보내면 찾지 못한다."""
    message = store.get_message(user.id, message_id)
    if not message or message["role"] != "assistant":
        raise HTTPException(404, "메시지를 찾을 수 없습니다.")
    return message


@app.post("/api/report")
def report(req: ReportRequest, user: User = Depends(current_user)):
    message = own_reply(user, req.message_id)
    scored = tracing.score(message["meta"].get("trace_id"), "report", True, comment=req.reason)
    log("WARNING", "부적절한 답변 신고", message_id=req.message_id, reason_length=len(req.reason), scored=scored)
    return {"ok": True, "scored": scored}


@app.post("/api/feedback")
def feedback(req: FeedbackRequest, user: User = Depends(current_user)):
    # 계측 전에 저장된 답은 트레이스 ID가 없어 점수를 붙이지 않는다(scored False)
    message = own_reply(user, req.message_id)
    scored = tracing.score(message["meta"].get("trace_id"), "user-feedback", req.value)
    log("INFO", "답변 반응", message_id=req.message_id, value=req.value, scored=scored)
    return {"ok": True, "scored": scored}


# ── 기억, 약속, 내 데이터 ───────────────────────────────────────────

@app.get("/api/memories")
def list_memories(user: User = Depends(current_user)):
    return [{"id": m["id"], "kind": m["kind"], "text": m["text"]} for m in store.list_memories(user.id)]


@app.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: int, user: User = Depends(current_user)):
    store.delete_memory(user.id, memory_id)
    return {"ok": True}


@app.delete("/api/memories")
def clear_memories(user: User = Depends(current_user)):
    store.clear_memories(user.id)
    return {"ok": True}


@app.get("/api/reminders")
def list_reminders(user: User = Depends(current_user)):
    tz = when.now_in(store.get_settings(user.id)["timezone"]).tzinfo
    return [{"id": r["id"], "text": r["text"], "status": r["status"],
             "due_label": when.label(r["due_at"].astimezone(tz))} for r in store.list_reminders(user.id)]


@app.delete("/api/reminders/{reminder_id}")
def cancel_reminder(reminder_id: int, user: User = Depends(current_user)):
    store.cancel_reminder(user.id, reminder_id)
    return {"ok": True}


@app.get("/api/credits")
def credits(user: User = Depends(current_user)):
    ensure_signup_credits(user)
    return {"balance": store.credit_balance(user.id), "per_message": 1,
            "history": [{"delta": r["delta"], "reason": r["reason"], "created_at": r["created_at"].isoformat()}
                        for r in store.credit_history(user.id, 10)]}


# ── 결제 ───────────────────────────────────────────────────────

@app.get("/api/products")
def list_products():
    return [{**p, "unit_price": round(p["amount"] / p["credits"], 1)} for p in products.PRODUCTS]


@app.post("/api/orders")
def create_order(req: OrderRequest, user: User = Depends(current_user)):
    product = products.find(req.product_id)
    if not product:
        raise HTTPException(404, "없는 상품입니다")
    order_id = f"ord_{uuid.uuid4().hex}"  # 추측할 수 없는 무작위 값(토스 규칙: 영문·숫자·-_= 6~64자)
    order = store.create_order(user.id, order_id, product)
    log("INFO", "주문 저장", order_id=order_id, product=product["id"], amount=product["amount"])
    return {"order_id": order["id"], "order_name": product["name"], "amount": order["amount"], "credits": order["credits"]}


@app.post("/api/payments/confirm")
def confirm_payment(req: ConfirmRequest, user: User = Depends(current_user)):
    """성공 페이지가 넘긴 값을 그대로 믿지 않는다. 내 주문, 대기 상태, 금액을 모두 확인한 뒤에만 승인한다."""
    order = store.get_order(req.order_id)
    if not order or order["user_id"] != user.id:
        raise HTTPException(404, "주문을 찾을 수 없습니다")
    if order["status"] == "done":  # 새로고침이나 재시도. 다시 승인하지 않고 처리된 결과만 돌려준다
        return {"ok": True, "already": True, "credits": order["credits"], "balance": store.credit_balance(user.id)}
    if order["status"] != "pending":
        raise HTTPException(409, "이미 실패로 끝난 주문입니다")
    if req.amount != order["amount"]:
        log("WARNING", "결제 금액 불일치로 승인 안 함", order_id=order["id"], expected=order["amount"], got=req.amount)
        raise HTTPException(400, "결제 금액이 주문과 다릅니다")
    if not settings.toss_secret_key:
        raise HTTPException(503, "결제가 설정되지 않았습니다")

    try:
        result = payments.confirm(settings.toss_secret_key, req.payment_key, order["id"], order["amount"])
    except payments.PaymentError as error:
        log("WARNING", "결제 승인 실패", order_id=order["id"], code=error.code)
        # 이미 처리됐거나 아직 처리 중인 결제는 승인됐을 수 있다. 실패로 바꾸면 돈과 기록이 어긋나므로 대기로 둔다
        if error.code not in payments.KEEP_PENDING:
            store.fail_order(user.id, order["id"], error.code)
        raise HTTPException(400, error.message or "결제를 승인하지 못했습니다") from error
    except httpx.HTTPError as error:
        # 응답을 못 받았다. 토스에서는 승인됐을 수도 있으므로 주문을 대기로 두고 같은 멱등키로 다시 시도하게 한다
        log("ERROR", "결제 승인 요청 실패", order_id=order["id"], error=type(error).__name__)
        raise HTTPException(502, "결제 확인이 늦어지고 있어요. 잠시 뒤 새로고침해 주세요.") from error

    if result.get("status") != "DONE" or result.get("totalAmount") != order["amount"] or result.get("orderId") != order["id"]:
        log("ERROR", "승인 응답이 주문과 다름", order_id=order["id"], status=result.get("status"))
        raise HTTPException(502, "결제 승인 결과를 확인하지 못했습니다")

    store.complete_order(order["id"], req.payment_key, result.get("approvedAt"))
    log("INFO", "결제 승인", order_id=order["id"], amount=order["amount"], credits=order["credits"])
    return {"ok": True, "credits": order["credits"], "balance": store.credit_balance(user.id)}


@app.get("/api/orders/{order_id}")
def get_order(order_id: str, user: User = Depends(current_user)):
    """성공 화면을 새로고침했을 때 승인을 다시 요청하지 않고 내 주문의 결과만 보여 주기 위한 조회."""
    order = store.get_order(order_id)
    if not order or order["user_id"] != user.id:
        raise HTTPException(404, "주문을 찾을 수 없습니다")
    return {"order_id": order["id"], "status": order["status"], "credits": order["credits"],
            "amount": order["amount"], "balance": store.credit_balance(user.id)}


@app.post("/api/orders/{order_id}/fail")
def fail_order(order_id: str, req: FailRequest, user: User = Depends(current_user)):
    changed = store.fail_order(user.id, order_id, req.code[:64])
    return {"ok": True, "changed": changed}


@app.delete("/api/data")
def delete_data(user: User = Depends(current_user)):
    store.delete_all(user.id)
    log("INFO", "사용자 데이터 전체 삭제")
    return {"ok": True}
