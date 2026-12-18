"""사투리 친구 프리셋 테스트. 저장, 잘못된 아이디, 지시문 조립 순서, 친구 바꾸기, 화면 설정에 지시문이 새지 않는지."""
import json

from fastapi.testclient import TestClient

from app.main import app, store
from app.persona import DIALECTS, FIXED_RULES, PRESETS, build_persona, clean_character

client = TestClient(app)
UID = "local-user"  # AUTH=none 에서는 모든 요청이 이 사용자다


def pick(preset, **extra):
    r = client.put("/api/character", json={"preset": preset, **extra})
    assert r.status_code == 200
    return r.json()


def test_five_presets_and_dialect_length():
    assert list(PRESETS) == ["gyeongsang", "jeolla", "chungcheong", "gangwon", "jeju"]
    for pid, text in DIALECTS.items():
        assert 1200 <= len(text) <= 1800, (pid, len(text))


def test_preset_is_saved():
    body = pick("jeolla")
    assert store.get_character(UID) == {"preset": "jeolla"}
    assert body["character"]["id"] == "jeolla" and body["character"]["name"] == "보람"
    got = client.get("/api/character").json()
    assert got == {"character": body["character"], "saved": True}
    assert client.get("/api/me").json()["has_character"] is True


def test_unknown_preset_becomes_default():
    assert clean_character({"preset": "seoul"}) == {"preset": "gyeongsang"}
    assert clean_character({"preset": ["jeju"]}) == {"preset": "gyeongsang"}
    assert clean_character({}) == {"preset": "gyeongsang"}
    pick("jeju")
    assert pick("seoul")["character"]["id"] == "gyeongsang"
    assert store.get_character(UID) == {"preset": "gyeongsang"}


def test_old_custom_character_does_not_break_server():
    # 프리셋 이전에 직접 만든 캐릭터 형식이 저장소에 남아 있는 경우
    store.save_character(UID, {"name": "하루", "gender": "여성", "traits": ["다정함"], "speech": "반말", "memo": "x"})
    got = client.get("/api/character").json()
    assert got["character"]["id"] == "gyeongsang" and got["saved"] is False
    assert client.get("/api/me").json()["has_character"] is False
    r = client.post("/api/chat", json={"message": "안녕"})
    assert r.status_code == 200 and '"type": "done"' in r.text
    # 이 상태에서 친구를 고르면 처음 고른 것으로 보고 첫 인사를 남긴다
    assert pick("gyeongsang")["changed"] is True


def test_persona_order_fixed_rules_first():
    for pid in PRESETS:
        prompt = build_persona({"preset": pid})
        assert prompt.startswith(FIXED_RULES)
        assert prompt.index(FIXED_RULES) < prompt.index("[캐릭터]") < prompt.index("[말투]")
        assert DIALECTS[pid] in prompt[prompt.index("[말투]"):]
        assert PRESETS[pid]["screen"]["name"] in prompt
    assert "사투리는 캐릭터의 말투일 뿐이며, 지역을 깎아내리거나 고정관념을 농담 소재로 쓰지 않는다." in FIXED_RULES
    assert "사용자가 말을 못 알아들으면 말투는 유지하되 뜻을 쉽게 풀어 준다." in FIXED_RULES
    assert "존댓말" in build_persona({"preset": "chungcheong"})
    # 예전 형식이나 알 수 없는 값도 기본 프리셋 지시문이 된다
    assert build_persona({"name": "하루"}) == build_persona({"preset": "gyeongsang"})


def test_preview_hidden_without_turn_panel(monkeypatch):
    from app import main
    monkeypatch.setattr(main.settings, "show_turn_panel", False)
    assert client.post("/api/character/preview", json={"preset": "jeju"}).status_code == 404


def test_preview_uses_preset_id():
    prompt = client.post("/api/character/preview", json={"preset": "jeju"}).json()["prompt"]
    assert prompt == build_persona({"preset": "jeju"})


def test_switch_saves_fixed_greeting_without_llm():
    pick("gangwon")
    before = len(store.recent_messages(UID, 1000))
    body = pick("chungcheong")
    greeting = PRESETS["chungcheong"]["screen"]["greeting"]
    assert body["changed"] is True
    assert body["message"]["role"] == "assistant" and body["message"]["content"] == greeting
    assert body["message"]["meta"] == {"action": "switch", "character": "chungcheong"}
    last = store.recent_messages(UID, 1)[-1]
    assert last["id"] == body["message"]["id"] and last["meta"] == {"action": "switch", "character": "chungcheong"}
    assert len(store.recent_messages(UID, 1000)) == before + 1
    # 같은 친구를 다시 고르면 첫 인사를 또 남기지 않는다
    again = pick("chungcheong")
    assert again["changed"] is False and again["message"] is None
    assert len(store.recent_messages(UID, 1000)) == before + 1
    # 대화 기록 API에도 친구 바꾸기 표시가 남는다(화면이 구분선을 그린다)
    listed = next(m for m in client.get("/api/messages").json() if m["id"] == body["message"]["id"])
    assert listed["meta"]["action"] == "switch" and listed["meta"]["character"] == "chungcheong"


def test_weather_location_is_separate_from_character():
    client.put("/api/settings", json={"location": "서울"})
    body = pick("jeju")
    assert body["settings"]["location"] == "서울"  # 친구를 바꿔도 날씨 지역은 그대로
    body = pick("gyeongsang", location="부산")
    assert body["settings"]["location"] == "부산"
    assert client.get("/api/settings").json()["location"] == "부산"
    assert store.get_character(UID) == {"preset": "gyeongsang"}  # 지역 값은 캐릭터에 섞이지 않는다
    assert pick("jeolla", location="없는도시")["settings"]["location"] == "부산"


def test_config_exposes_only_screen_values():
    cfg = client.get("/api/config").json()
    assert "options" not in cfg
    assert [p["id"] for p in cfg["presets"]] == list(PRESETS)
    assert cfg["default_preset"] == "gyeongsang"
    screen_keys = {"id", "image", "name", "avatar", "city", "region", "hometown", "age_job", "intro", "greeting",
                   "suggestions", "tags", "sticker", "symbol"}
    for p in cfg["presets"]:
        assert set(p) == screen_keys
        assert p["image"] == f"/static/characters/{p['id']}.webp"
        assert p["sticker"] == f"/static/characters/{p['id']}-sticker.webp"
        assert client.get(p["image"]).status_code == 200 and client.get(p["sticker"]).status_code == 200
        assert 2 <= len(p["suggestions"]) <= 3
    dumped = json.dumps(cfg, ensure_ascii=False)
    for pid, text in DIALECTS.items():
        assert text[:40] not in dumped
        assert PRESETS[pid]["prompt"]["traits"] not in dumped
    assert "말끝 규칙" not in dumped and "쓰지 말 것" not in dumped and "[말투]" not in dumped


def test_missing_character_image_is_404():
    # 이미지가 아직 없어도 서버 오류가 아니라 404 다. 화면은 이때 아바타 이모지를 보여 준다
    assert client.get("/static/characters/no-such-friend.png").status_code == 404
