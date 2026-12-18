from app.agent import reply_history


def switch(pid, text):
    return {"role": "assistant", "content": text, "meta": {"action": "switch", "character": pid}}


def test_no_switch_keeps_messages():
    recent = [switch("jeju", "왔구나!"), {"role": "user", "content": "안녕", "meta": {}},
              {"role": "assistant", "content": "반갑다", "meta": {}}]
    assert reply_history(recent) == [{"role": m["role"], "content": m["content"]} for m in recent]


def test_previous_friend_lines_become_one_note():
    recent = [switch("gyeongsang", "왔나!"), {"role": "user", "content": "시험이 세 개야", "meta": {}},
              {"role": "assistant", "content": "내는 니 응원한다", "meta": {}},
              switch("jeju", "왔구나!"), {"role": "user", "content": "안녕", "meta": {}}]
    out = reply_history(recent)
    assert out[0]["role"] == "system"
    assert "해수(부산): 내는 니 응원한다" in out[0]["content"]
    assert "사용자: 시험이 세 개야" in out[0]["content"]
    # 앞 친구의 말은 assistant 차례로 남지 않는다
    assert [m["content"] for m in out[1:] if m["role"] == "assistant"] == ["왔구나!"]
    assert out[-1] == {"role": "user", "content": "안녕"}


def test_messages_without_meta():
    recent = [{"role": "user", "content": "안녕"}, {"role": "assistant", "content": "반가워"}]
    assert reply_history(recent) == recent
