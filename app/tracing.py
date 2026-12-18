"""Langfuse 계측을 한곳에 모아 둔다.

LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY 가 없으면 계측을 끄고, 아래 함수들은 아무것도 하지 않는다.
테스트나 키를 넣지 않은 컴퓨터에서도 앱은 그대로 돈다.

관찰 단위(이름은 Langfuse 화면에서 거르고 묶는 기준이라 바꾸지 않는다)
- chat-turn(트레이스): 메시지 한 턴. 사용자 메시지, 최종 답, 메시지 ID
- load-context(span): 저장소에서 설정, 기억, 최근 대화를 불러오고 메시지를 저장한 시간. 개수만 남긴다
- safety(span): 위기 표현 감지 여부
- choose-tools(generation): 고른 도구, 확신도, 누가 정했는지(decided_by)
- tool:<도구 이름>(span): 인자, 결과, 성공 여부
- reply(generation): 모델에 보낸 메시지, 답, 토큰, 첫 글자가 나온 시각
- memory-update(generation): 추가, 수정, 삭제한 기억
- memory-summary(generation): 요약에 합친 메시지 수, 새 요약
- greeting(트레이스): 먼저 말 걸기

트레이스 속성(사용자, 세션, 환경, 버전, 태그)
- user_id: 로그인으로 확인한 사용자 ID. 이메일은 넣지 않는다
- session_id: 사용자 ID + 한국 날짜. 대화방이 없어서 한 사람의 하루치 대화를 한 세션으로 본다
- environment: ENV(local, staging, production), version: Cloud Run 리비전(K_REVISION), 없으면 local
- metadata: 커밋, 친구 아이디(character), 고른 도구, 확신도, 안전 응답 여부
- tags: character:<친구 아이디>(예: character:jeolla), 고른 도구 이름, safety(안전 응답), clarify(되묻기), tool-failed(도구 실패)

대화 원문은 남기되, 보내기 전에 전화번호, 이메일, 주민등록번호, 카드 번호, 계좌 번호, 비밀번호를 가린다(mask).
서버 로그에는 여전히 원문을 남기지 않는다.
"""
import contextvars
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.logs import log
from app.safety import SENSITIVE_PATTERNS

# 기억 저장에서 거르는 패턴(safety.py)을 그대로 다시 쓰고, Langfuse로 보낼 때 필요한 것만 더한다.
# 순서가 중요하다. 전화번호(010-1234-5678)는 계좌 번호 패턴에도 맞으므로 먼저 가린다.
RRN, CARD = SENSITIVE_PATTERNS[0], SENSITIVE_PATTERNS[1]
# safety.py 의 계좌 번호 패턴은 날짜(2026-12-16)에도 맞는다. 날짜가 가려지면 도구에 넘긴 날짜가 맞았는지 볼 수 없으므로
# 같은 모양에서 날짜만 뺀다.
ACCOUNT = re.compile(r"(?<!\d)(?!(?:19|20)\d{2}-\d{1,2}-\d{1,2}(?!\d))" + SENSITIVE_PATTERNS[2].pattern + r"(?!\d)")
PHONE = re.compile(r"01[016789][- ]?\d{3,4}[- ]?\d{4}")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
# safety.py 의 비밀번호 패턴은 낱말만 찾는다. 여기서는 낱말 뒤에 오는 값까지 가린다.
PASSWORD = re.compile(r"(비밀번호|패스워드|password)(\s*(은|는|이|가|:|=)?\s*)\S+", re.I)

MASKS = [(RRN, "[주민등록번호]"), (CARD, "[카드번호]"), (PHONE, "[전화번호]"), (ACCOUNT, "[계좌번호]"),
         (EMAIL, "[이메일]")]

_client = None
_release = {"environment": "local", "version": "local", "commit": "local"}


def mask_text(text):
    for pattern, label in MASKS:
        text = pattern.sub(label, text)
    return PASSWORD.sub(lambda m: m.group(1) + m.group(2) + "[비밀번호]", text)


def mask(*, data, **kwargs):
    """Langfuse SDK가 보내기 직전에 부른다. 글자가 들어 있는 곳을 모두 찾아 가린다."""
    if isinstance(data, str):
        return mask_text(data)
    if isinstance(data, dict):
        return {k: mask(data=v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [mask(data=v) for v in data]
    return data


def setup(settings=None):
    """앱이 시작할 때 한 번. .env 를 읽은 뒤(load_settings 뒤)에 불러야 키가 보인다."""
    global _client
    if settings is not None:
        _release.update(environment=settings.env, version=settings.revision, commit=settings.commit)
    public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if not (public_key and secret_key):
        log("INFO", "Langfuse 키가 없어 계측을 끕니다.")
        return
    from langfuse import Langfuse, is_langfuse_span

    base_url = os.environ.get("LANGFUSE_BASE_URL", "").strip() or None
    _client = Langfuse(public_key=public_key, secret_key=secret_key, base_url=base_url, mask=mask,
                       # 위 관찰 단위만 보낸다. 라이브러리가 스스로 만드는 OpenTelemetry 기록은 보내지 않는다.
                       should_export_span=is_langfuse_span)
    log("INFO", "Langfuse 계측을 켭니다.", base_url=base_url or "기본값")


def enabled():
    return _client is not None


@contextmanager
def observe(name, as_type="span", **fields):
    """관찰 단위 하나를 연다. 계측이 꺼져 있으면 None 을 내준다."""
    if _client is None:
        yield None
        return
    with _client.start_as_current_observation(name=name, as_type=as_type, **fields) as observation:
        yield observation


def session_id(user_id):
    """사용자 ID + 한국 날짜. 서버 시계(UTC)로 자르면 한국 오전 9시에 세션이 바뀌므로 한국 날짜로 계산한다."""
    return f"{user_id}:{datetime.now(ZoneInfo('Asia/Seoul')):%Y-%m-%d}"


@contextmanager
def user_attributes(user_id):
    """한 요청의 시작에서 한 번. 이 안에서 열리는 모든 관찰 단위에 사용자, 세션, 환경, 버전, 커밋을 붙인다."""
    if _client is None:
        yield
        return
    from langfuse import propagate_attributes

    with propagate_attributes(user_id=user_id, session_id=session_id(user_id),
                              environment=_release["environment"], version=_release["version"],
                              metadata={"commit": _release["commit"]}):
        yield


def attributes(tags=None, metadata=None):
    """턴 도중에 알게 된 태그와 metadata. 지금 열린 관찰 단위(chat-turn)와 그 뒤에 열리는 단계에 붙는다.
    태그는 여러 번 붙이면 합쳐진다. 값은 200자 이하 문자열이어야 한다."""
    if _client is None:
        from contextlib import nullcontext
        return nullcontext()
    from langfuse import propagate_attributes

    return propagate_attributes(tags=tags, metadata={k: str(v) for k, v in (metadata or {}).items()} or None)


def update(observation, **fields):
    if observation is not None:
        observation.update(**fields)


def update_current_input(value):
    """지금 열려 있는 generation 에 모델에게 실제로 보낸 입력을 남긴다."""
    if _client is not None:
        _client.update_current_generation(input=value)


def record_usage(model, input_tokens, output_tokens):
    """LLM 클래스가 모델을 부른 뒤 부른다. 지금 열려 있는 generation 에 모델 이름과 토큰 수를 남긴다."""
    if _client is not None:
        _client.update_current_generation(model=model,
                                          usage_details={"input": input_tokens or 0, "output": output_tokens or 0})


def first_token(observation):
    """답의 첫 글자가 나온 시각. 스트리밍이라 사용자가 기다린 시간은 여기까지다."""
    update(observation, completion_start_time=datetime.now(timezone.utc))


def current_trace_id():
    """지금 열린 트레이스의 ID. 답을 저장할 때 meta 에 넣어, 나중에 화면의 반응을 이 트레이스의 점수로 붙인다."""
    return _client.get_current_trace_id() if _client else None


def score(trace_id, name, value, comment=None):
    """트레이스에 BOOLEAN 점수를 붙이고 바로 내보낸다. 계측이 꺼져 있거나 트레이스 ID가 없으면 건너뛰고 False.

    user-feedback: 좋아요 1, 별로예요 0 / report: 신고 1 (사유는 comment)
    """
    if not _client or not trace_id:
        return False
    _client.create_score(trace_id=trace_id, name=name, value=1 if value else 0, data_type="BOOLEAN",
                         comment=comment or None, environment=_release["environment"])
    _client.flush()
    return True


def flush():
    """버퍼에 모아 둔 기록을 지금 보낸다. Cloud Run은 응답 뒤 CPU를 거의 주지 않아 응답을 닫기 전에 부른다."""
    if _client is not None:
        _client.flush()


def in_one_context(iterator):
    """스트리밍 응답의 제너레이터를 늘 같은 컨텍스트에서 돌린다.

    FastAPI(Starlette)는 동기 제너레이터를 한 조각씩 스레드에서 꺼내는데, 그때마다 컨텍스트를 새로 복사한다.
    그러면 한 턴 안에서 열어 둔 관찰 단위(chat-turn, reply)가 다음 조각에서 보이지 않아
    자식 단계가 엉뚱한 새 트레이스로 갈라진다. 같은 컨텍스트 하나에서 이어 돌려 이를 막는다.
    """
    context = contextvars.copy_context()
    items = iter(iterator)
    while True:
        try:
            item = context.run(next, items)
        except StopIteration:
            return
        yield item
