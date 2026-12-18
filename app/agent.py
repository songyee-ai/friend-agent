"""메시지 하나를 처리하는 흐름(한 턴).

① 안전장치: 위기 표현이면 정해진 안전 응답으로 끝낸다(코드 규칙).
② 도구 선택: 모델이 도구를 0~2개 고른다. 확신이 낮으면 되묻는다(router.py).
③ 도구 실행: 날씨, 미세먼지, 공휴일, 약속(tools.py).
④ 답 생성: 캐릭터 지시문 + 기억 + 도구 결과 + 최근 대화로 답을 스트리밍한다.
⑤ 기억 정리: 답을 다 보낸 뒤 같은 요청 안에서 기억 메모와 대화 요약을 갱신한다(memory.py).
   Cloud Run 기본 설정(요청 기반 과금)에서는 응답이 끝난 뒤 CPU가 거의 주어지지 않아서,
   응답 뒤 백그라운드로 돌리면 기억 정리가 멈추거나 늦어진다. 그래서 응답을 닫기 전에 처리한다.

결과는 이벤트(dict)로 하나씩 내보낸다. show_panel 이 꺼져 있으면(production) 개발용 이벤트는 아예 만들지 않는다.
"""
from contextlib import ExitStack
from datetime import timedelta

from app import memory, tracing, when
from app.logs import log
from app.persona import DEFAULT_CHARACTER, PRESETS, build_persona, clean_character
from app.router import choose
from app.safety import CRISIS_REPLY, is_crisis
from app.tools import TOOLS, Context, run_tool

GREETING_GAP = timedelta(hours=6)  # 마지막 대화 뒤 이만큼 지나면 앱을 열 때 먼저 말을 건다


def system_prompt(character, now, location, memories, summary, tool_lines=(), clarify=False):
    parts = [build_persona(character),
             f"[지금] {now.year}년 {when.label(now)} ({now.tzinfo}), 사용자 지역: {location}\n[달력]\n{when.calendar_hint(now)}"]
    block = memory.memory_block(memories, summary)
    if block:
        parts.append(block)
    if tool_lines:
        parts.append("[도구 결과]\n" + "\n".join(f"- {line}" for line in tool_lines))
    if clarify:
        parts.append("[되묻기]\n사용자가 무엇을 원하는지 확실하지 않다. 짧게 되물어서 확인한다.")
    return "\n\n".join(parts)


def reply_history(recent):
    """답 생성에 넣을 최근 대화. 저장된 메시지(meta 포함)를 모델 메시지 형식으로 바꾼다.

    마지막으로 친구를 바꾼 지점보다 앞의 대화는 다른 친구가 한 말이다. 이것을 assistant 차례로 넣으면
    모델이 자기가 한 말로 여겨 앞 친구의 말투를 이어 쓴다. 그래서 앞부분은 누가 한 말인지 적은 기록 하나로 묶어
    내용만 참고하게 하고, 바꾼 뒤의 대화만 평소처럼 넣는다.
    """
    switches = [i for i, m in enumerate(recent) if (m.get("meta") or {}).get("action") == "switch"]
    cut = switches[-1] if switches else 0
    if cut == 0:
        return [{"role": m["role"], "content": m["content"]} for m in recent]

    speaker, lines = "이전 친구", []
    for m in recent[:cut]:
        meta = m.get("meta") or {}
        if meta.get("action") == "switch":
            screen = PRESETS.get(meta.get("character"), {}).get("screen", {})
            speaker = f"{screen['name']}({screen['city']})" if screen else "이전 친구"
        lines.append(f"{'사용자' if m['role'] == 'user' else speaker}: {m['content']}")
    note = ("[친구를 바꾸기 전 대화]\n아래는 사용자가 다른 친구와 나눈 대화다. 그 친구의 말은 네가 한 말이 아니다. "
            "사용자에 대한 내용만 참고하고, 그 친구의 말투나 사투리는 따라 하지 않는다.\n" + "\n".join(lines))
    return [{"role": "system", "content": note}, *({"role": m["role"], "content": m["content"]} for m in recent[cut:])]


def run_turn(message, uid, llm, store, show_panel):
    """한 턴 전체를 chat-turn 트레이스 하나로 남긴다. 단계마다 관찰 단위를 연다(app/tracing.py)."""
    with tracing.user_attributes(uid), tracing.observe("chat-turn", input=message) as turn, ExitStack() as later:
        yield from _run_turn(message, uid, llm, store, show_panel, turn, later)


def _run_turn(message, uid, llm, store, show_panel, turn, later):
    """later: 턴 도중에 알게 된 태그를 chat-turn 이 끝날 때까지 붙여 둔다."""
    # 저장소에서 설정, 캐릭터, 기억, 최근 대화를 불러오고 메시지를 저장한다. 모델은 부르지 않지만
    # Supabase 왕복이 여러 번이라 느린 답의 큰 몫이 될 수 있어 따로 남긴다. 원문 대신 개수만 남긴다.
    with tracing.observe("load-context") as step:
        settings = store.get_settings(uid)
        character = store.get_character(uid) or DEFAULT_CHARACTER
        now = when.now_in(settings["timezone"])
        memories, summary, recent = memory.build_context(store, uid)
        history = [{"role": m["role"], "content": m["content"]} for m in recent]
        store.add_message(uid, "user", message)
        tracing.update(step, output={"memories": len(memories), "summary": summary is not None,
                                     "recent_messages": len(history)})
    # 어느 친구(사투리 프리셋)의 턴인지 태그와 metadata 로 남겨, 지역별로 트레이스를 나눠 볼 수 있게 한다
    character_id = clean_character(character)["preset"]
    later.enter_context(tracing.attributes(tags=[f"character:{character_id}"], metadata={"character": character_id}))

    # ① 위기 표현
    with tracing.observe("safety", input=message) as step:
        crisis = is_crisis(message)
        tracing.update(step, output={"crisis": crisis})
    if crisis:
        later.enter_context(tracing.attributes(tags=["safety"], metadata={"safety": True}))
        guards = ["위기 표현이 있어 캐릭터 설정과 상관없이 정해진 안전 응답을 보냈습니다."]
        if show_panel:
            yield {"type": "turn", "tools": [], "confidence": None, "reason": "", "decided_by": "rule",
                   "action": "safety", "guards": guards}
        yield {"type": "delta", "text": CRISIS_REPLY}
        saved = store.add_message(uid, "assistant", CRISIS_REPLY,
                                  {"action": "safety", "guards": guards, "trace_id": tracing.current_trace_id()})
        log("WARNING", "위기 표현 안전 응답")
        tracing.update(turn, output=CRISIS_REPLY, metadata={"message_id": saved["id"], "action": "safety"})
        yield {"type": "done", "message_id": saved["id"]}
        return

    # ② 도구 선택
    with tracing.observe("choose-tools", as_type="generation", model=llm.model) as step:
        choice = choose(message, history, now, settings["location"], llm)
        if choice.decided_by == "rule":  # 규칙이 골랐으면 모델을 부르지 않았다. 토큰 0이 계측 누락이 아님을 남긴다
            tracing.update(step, input=message, usage_details={"input": 0, "output": 0})
        tracing.update(step, output={"tools": choice.tools, "action": choice.action, "reason": choice.reason},
                       metadata={"decided_by": choice.decided_by, "confidence": choice.confidence,
                                 "guards": choice.guards})
    tags = [t["name"] for t in choice.tools] + (["clarify"] if choice.action == "clarify" else [])
    later.enter_context(tracing.attributes(
        tags=tags or None,
        metadata={"tools": ",".join(t["name"] for t in choice.tools) or "-",
                  "confidence": round(choice.confidence, 2), "safety": False}))
    if show_panel:
        yield {"type": "turn", "tools": [{"name": t["name"], "label": TOOLS[t["name"]]["label"], "args": t["args"]}
                                         for t in choice.tools],
               "confidence": choice.confidence, "reason": choice.reason, "decided_by": choice.decided_by,
               "action": choice.action, "guards": choice.guards}

    # ③ 도구 실행
    ctx = Context(store, uid, settings["location"], settings["timezone"])
    results = []
    for t in choice.tools:
        with tracing.observe(f"tool:{t['name']}", input=t["args"]) as step:
            r = run_tool(t["name"], t["args"], ctx)
            tracing.update(step, output={"ok": r.ok, "summary": r.summary, "data": r.data},
                           metadata={"ok": r.ok}, level=None if r.ok else "WARNING")
        results.append(r)
    if any(not r.ok for r in results):
        later.enter_context(tracing.attributes(tags=["tool-failed"]))
    for r in results:
        if show_panel:
            yield {"type": "tool", "name": r.name, "label": TOOLS[r.name]["label"], "ok": r.ok,
                   "summary": r.summary, "data": r.data}
        if r.ok and r.name in ("create_reminder", "cancel_reminder"):
            yield {"type": "reminder", "action": r.name, "summary": r.summary}

    # ④ 답 생성
    system = system_prompt(character, now, settings["location"], memories, summary,
                           [r.summary for r in results], clarify=choice.action == "clarify")
    if show_panel:
        yield {"type": "context", "memories": [m["text"] for m in memories],
               "summary": summary["text"] if summary else None, "recent_messages": len(history)}
    messages = [{"role": "system", "content": system}, *reply_history(recent), {"role": "user", "content": message}]
    reply = ""
    with tracing.observe("reply", as_type="generation", model=llm.model, input=messages) as step:
        for chunk in llm.chat_stream(messages):
            if not reply:
                tracing.first_token(step)
            reply += chunk
            yield {"type": "delta", "text": chunk}
        tracing.update(step, output=reply)
    meta = {"tools": [t["name"] for t in choice.tools], "confidence": choice.confidence,
            "action": choice.action, "guards": choice.guards, "trace_id": tracing.current_trace_id()}
    saved = store.add_message(uid, "assistant", reply, meta)

    # ⑤ 기억 정리
    yield {"type": "memory_start"}
    with tracing.observe("memory-update", as_type="generation", model=llm.model,
                         input={"user": message, "assistant": reply}) as step:
        changes = memory.update_memories(store, uid, message, reply, now, llm)
        tracing.update(step, output={k: [m["text"] for m in v] for k, v in changes.items()},
                       metadata={"decided_by": "model" if getattr(llm, "can_reason", False) else "rule"})
    memory.maybe_summarize(store, uid, llm)
    tracing.update(turn, output=reply, metadata={"message_id": saved["id"], "action": choice.action})
    yield {"type": "memory", "added": [m["text"] for m in changes["added"]],
           "updated": [m["text"] for m in changes["updated"]], "removed": [m["text"] for m in changes["removed"]]}
    yield {"type": "done", "message_id": saved["id"]}


def greet(uid, llm, store):
    """앱을 열 때 먼저 말을 건다. 때가 된 약속이 있거나, 대화가 처음이거나, 오래 쉬었을 때만.

    약속은 '전달됨'으로 바꾸는 데 성공한 것만 전한다. 창을 두 개 열어도 같은 약속을 두 번 전하지 않는다.
    """
    settings = store.get_settings(uid)
    character = store.get_character(uid) or DEFAULT_CHARACTER
    now = when.now_in(settings["timezone"])
    due = store.claim_due_reminders(uid, now)
    last = store.recent_messages(uid, 1)
    if not due and last and now - last[-1]["created_at"] < GREETING_GAP:
        return None

    memories, summary, _ = memory.build_context(store, uid)
    lines = [f"약속 알림: '{r['text']}' ({when.label(r['due_at'].astimezone(now.tzinfo))} 예정이었음)" for r in due]
    system = system_prompt(character, now, settings["location"], memories, summary, lines)
    guide = ["사용자가 방금 앱을 열었다. 네가 먼저 1~2문장으로 말을 건다."]
    guide.append("[도구 결과]의 약속 알림을 꼭 전한다." if due else "전할 약속은 없다. 약속이나 알림 이야기를 꺼내지 않는다.")
    guide.append("기억 메모에 오늘이거나 이미 지난 일정이 있으면 어땠는지 물어본다.")
    if not last:
        guide.append("처음 만난 사이다. 이름을 넣어 짧게 자기소개를 한다.")
    system += "\n\n[먼저 말 걸기]\n" + " ".join(guide)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": "(앱을 열었다. 먼저 말을 걸어 줘)"}]
    # 먼저 말 걸기는 /api/greeting 이라는 별도 요청이라 chat-turn 과 따로 greeting 트레이스로 남긴다.
    # 모델을 부르는 단계라 generation 으로 열어 토큰과 비용이 남게 한다.
    character_id = clean_character(character)["preset"]
    with tracing.user_attributes(uid), \
            tracing.attributes(tags=[f"character:{character_id}"], metadata={"character": character_id}), \
            tracing.observe("greeting", as_type="generation", model=llm.model, input=messages,
                            metadata={"reminders": len(due), "first_meeting": not last}) as step:
        text = llm.complete_text(messages)
        tracing.update(step, output=text)
    saved = store.add_message(uid, "assistant", text, {"action": "greeting", "reminders": [r["id"] for r in due],
                                                      "trace_id": tracing.current_trace_id()})
    log("INFO", "먼저 말 걸기", reminders=len(due))
    return {"id": saved["id"], "text": text, "reminders": [r["text"] for r in due]}
