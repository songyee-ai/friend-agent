"""테스트는 실제 AI를 부르지 않는다. 가짜 응답(fake)과 서버 메모리 저장소로 실행한다.

실제 AI 호출은 비용이 들고, 느리고, 같은 질문에도 답이 달라서 통과와 실패를 판정할 수 없다.
"""
import os

os.environ.update({"LLM_PROVIDER": "fake", "LLM_API_KEY": "", "STORAGE": "memory", "AUTH": "none",
                   # .env 에 Langfuse 키가 있어도 테스트 기록은 보내지 않는다
                   "LANGFUSE_PUBLIC_KEY": "", "LANGFUSE_SECRET_KEY": "",
                   # 기존 테스트는 /api/chat 을 여러 번 부른다. 무료 크레딧 수를 몇으로 정해도 통과하게 넉넉히 둔다
                   "FREE_CREDITS": "1000",
                   # 결제 테스트는 승인 API를 가짜로 바꿔 끼운다. 시크릿 키 칸만 채워 둔다(실제 키 아님)
                   "TOSS_CLIENT_KEY": "test_gck_dummy", "TOSS_SECRET_KEY": "test_gsk_dummy"})
os.environ.setdefault("ENV", "test")
