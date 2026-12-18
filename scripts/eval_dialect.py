"""친구를 바꾼 뒤 다른 지역 말투가 섞이는지 평가한다. data/eval/dialect_switch.jsonl 을 쓴다.

항목마다 앱과 같은 방법으로 답 생성 입력을 만든다: 캐릭터 지시문(agent.system_prompt) + 최근 대화(agent.reply_history) + 메시지.
도구 선택과 기억 정리는 부르지 않는다. 답 생성 한 단계만 본다.

실행:
  python scripts/eval_dialect.py                 # 항목마다 1번, 호출 38번(비용 발생)
  python scripts/eval_dialect.py --repeat 3      # 항목마다 3번(114번)
  python scripts/eval_dialect.py --save out.jsonl  # 답 원문과 판정을 파일로 남긴다
  python scripts/eval_dialect.py --rescore out.jsonl  # 저장한 답을 모델 호출 없이 다시 채점한다

판정(scripts/dialect_markers.py):
- 섞임: 답에 지금 친구의 지역이 아닌 말투 표지가 하나라도 있으면 섞임
- 자기 말투: 지금 친구의 지역 표지가 하나라도 있으면 있음
- 이어짐: expect_any 의 낱말 가운데 하나가 답에 있으면 정답
"""
import argparse
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app import agent, tracing  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.llm import make_llm  # noqa: E402
from dialect_markers import foreign, own  # noqa: E402

NOW = datetime(2026, 12, 18, 14, 0, tzinfo=ZoneInfo("Asia/Seoul"))
LOCATION = "서울"

_usage = {}
_lock = threading.Lock()


def _record_usage(model, input_tokens, output_tokens):
    with _lock:
        _usage[threading.get_ident()] = (input_tokens or 0, output_tokens or 0)


def run_one(llm, item):
    system = agent.system_prompt({"preset": item["friend"]}, NOW, LOCATION, [], None)
    messages = [{"role": "system", "content": system}, *agent.reply_history(item["history"]),
                {"role": "user", "content": item["message"]}]
    reply = "".join(llm.chat_stream(messages))
    tokens = _usage.pop(threading.get_ident(), (0, 0))
    return judge({"id": item["id"], "kind": item["kind"], "friend": item["friend"], "previous": item["previous"],
                  "reply": reply, "input_tokens": tokens[0], "output_tokens": tokens[1]}, item)


def judge(r, item):
    f = foreign(r["reply"], item["friend"])
    r.update(foreign=f, mixed=bool(f), own=bool(own(r["reply"], item["friend"])),
             recall=any(w in r["reply"] for w in item["expect_any"]) if item["expect_any"] else None)
    return r


def rate(xs):
    xs = list(xs)
    return (sum(xs), len(xs), round(100 * sum(xs) / len(xs), 1) if xs else 0.0)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--save")
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--rescore")
    a = p.parse_args()
    items = [json.loads(l) for l in (ROOT / "data/eval/dialect_switch.jsonl").read_text(encoding="utf-8").splitlines()]
    if a.rescore:
        by_id = {i["id"]: i for i in items}
        results = [judge(json.loads(l), by_id[json.loads(l)["id"]]) for l in Path(a.rescore).read_text(encoding="utf-8").splitlines()]
        Path(a.rescore).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results), encoding="utf-8")
        return summarize(results)

    llm = make_llm(load_settings())
    if not llm.can_reason:
        print("LLM_PROVIDER=fake 에서는 평가할 수 없습니다.")
        return
    tracing.record_usage = _record_usage  # 평가에서는 Langfuse 에 보내지 않고 토큰 수만 모은다
    jobs = [i for i in items for _ in range(a.repeat)]
    with ThreadPoolExecutor(a.workers) as ex:
        results = list(ex.map(lambda i: run_one(llm, i), jobs))
    summarize(results)
    if a.save:
        Path(a.save).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results), encoding="utf-8")
        print("저장:", a.save)


def summarize(results):
    prob = [r for r in results if r["kind"] == "problem"]
    stay = [r for r in results if r["kind"] == "normal" and r["previous"] is None]
    cont = [r for r in results if r["recall"] is not None]
    summary = {
        "K1 문제 항목 섞임률": rate(r["mixed"] for r in prob),
        "K2 바꾸지 않은 대화 통과율(섞임 없음)": rate(not r["mixed"] for r in stay),
        "K3 이어짐 정답률": rate(r["recall"] for r in cont),
        "K4 자기 말투 표지 포함률(전체)": rate(r["own"] for r in results),
        "K5 답 생성 입력 토큰 평균": round(sum(r["input_tokens"] for r in results) / len(results)),
        "참고: 이어짐 항목 섞임률": rate(r["mixed"] for r in cont),
    }
    by_friend = {}
    for r in prob:
        by_friend.setdefault(r["friend"], []).append(r["mixed"])
    summary["참고: 친구별 섞임(문제 항목)"] = {k: rate(v)[:2] for k, v in by_friend.items()}
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
