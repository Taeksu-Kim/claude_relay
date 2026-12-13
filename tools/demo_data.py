"""Build a realistic receiver data folder for screen work (mockups, screenshots) — no network, no model.

  python tools/demo_data.py <data_dir> [--empty] [--json out.json]
Writes <data_dir>/receivers/me.toml, <data_dir>/receiver.sqlite, folders under <data_dir>/demo_docs/.
Everything shown is made up for the demo (public repo: no real conversations).
"""
import argparse
import json
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from claude_relay.daemon import ReceiverStore  # noqa: E402
from claude_relay.view import overview  # noqa: E402

H = 3600
D = 86400


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir")
    ap.add_argument("--empty", action="store_true")
    ap.add_argument("--json")
    a = ap.parse_args()
    d = Path(a.data_dir)
    (d / "receivers").mkdir(parents=True, exist_ok=True)
    docs = d / "demo_docs"
    for sub in ("projectX/docs", "payments-api", "handbook"):
        (docs / sub).mkdir(parents=True, exist_ok=True)
    (docs / "payments-api" / ".git").mkdir(exist_ok=True)
    (d / "receivers" / "me.toml").write_text(f'''
[limits]
subscription_max_pct = 50

[skills.ask-projectx]
desc = "projectX 설계 문서에 대한 질문에 답함 (읽기만)"
workdir = "{docs / 'projectX/docs'}"
auth = "subscription"
model = "sonnet"
allow = ["jiwoo", "minho", "seoyeon"]
session_budget_usd = 2

[skills.review-payments]
desc = "payments-api 코드 읽고 PR 설명·리뷰 의견 초안"
workdir = "{docs / 'payments-api'}"
auth = "api_key"
model = "sonnet"
allow = ["minho", "dahye"]
session_budget_usd = 3

[skills.handbook]
desc = "온보딩 핸드북에서 절차 찾아 주기"
workdir = "{docs / 'handbook'}"
auth = "subscription"
model = "haiku"
allow = ["jiwoo", "minho", "seoyeon", "dahye"]
auto_open = true
session_budget_usd = 1

[skills.translate]
desc = "짧은 글 한↔영 번역 (로컬 모델)"
handler = "local_llm"
endpoint = "http://127.0.0.1:8002"
allow = ["jiwoo", "dahye"]
auto_open = true
''')
    db_path = d / "receiver.sqlite"
    db_path.unlink(missing_ok=True)
    now = time.time()
    s = ReceiverStore(db_path, clock=lambda: now)
    if not a.empty:
        build(s, now)
    if a.json:
        import tomllib
        cfg = tomllib.loads((d / "receivers" / "me.toml").read_text())
        Path(a.json).write_text(json.dumps(overview(s, cfg, now), ensure_ascii=False, indent=1))
    print(json.dumps({"data": str(d), "contracts": len(s.contracts())}))


def build(s: ReceiverStore, now: float) -> None:
    db = s.db

    def contract(req, skill, state, created, *, budget=2.0, spent=0.0, expires=None, decided=None, note="", first=""):
        cid = uuid.uuid4().hex[:10]
        db.execute("INSERT INTO contracts(id,requester,skill,context_id,state,budget_usd,spent_usd,expires_at,created_at,"
                   "decided_at,note,first_text) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (cid, req, skill, uuid.uuid4().hex[:12], state, budget, spent, expires, now - created,
                    decided, note, first))
        return cid

    def item(cid, req, skill, text, state, at, *, outcome="", result="", cost=0.0, sid="", origin="human", note=""):
        db.execute("INSERT INTO items(task_id,contract_id,requester,skill,context_id,text,origin,hop,state,outcome,result,"
                   "cost_usd,session_id,created_at,finished_at,note,posted) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                   (uuid.uuid4().hex[:12], cid, req, skill, "", text, origin, 0, state, outcome, result, cost, sid,
                    now - at, (now - at + 40) if state in ("done", "failed", "rejected") else None, note))

    def session(cid, turns, started, last, ended=0, reason=""):
        sid = str(uuid.uuid4())
        db.execute("INSERT INTO sessions(id,contract_id,turns,started_at,last_at,ended,end_reason) VALUES(?,?,?,?,?,?,?)",
                   (sid, cid, turns, now - started, now - last, ended, reason))
        return sid

    # waiting for approval
    t = "다음 주 결제 모듈 이관 회의 전에 projectX 설계 문서에서 결제 흐름이 바뀌는 부분만 정리해 줄 수 있을까요? 특히 환불 처리 순서."
    c = contract("jiwoo", "ask-projectx", "pending", 14 * 60, first=t)
    item(c, "jiwoo", "ask-projectx", t, "held", 14 * 60)
    t = ("payments-api의 #482 PR 설명 초안 부탁드립니다. 재시도 로직을 지수 백오프로 바꾼 변경이고, 리뷰어가 볼 위험 지점(중복 결제 가능성, "
         "타임아웃 기본값 변경)을 따로 적어 주시면 좋겠습니다. 테스트는 아직 다 못 돌렸어요.")
    c = contract("dahye", "review-payments", "pending", 3 * 60, budget=3, first=t)
    item(c, "dahye", "review-payments", t, "held", 3 * 60)
    item(c, "dahye", "review-payments", "아, 그리고 변경된 설정 키 목록도요.", "held", 2 * 60)

    # open sessions
    c = contract("minho", "ask-projectx", "open", 2 * D, spent=1.71, expires=now + 5 * D, decided=now - 2 * D + 600,
                 first="projectX 인증 흐름 문서에서 토큰 갱신 부분 설명해 줘")
    sid = session(c, 9, 2 * D, 25 * 60)
    for txt, oc, at in [("projectX 인증 흐름 문서에서 토큰 갱신 부분 설명해 줘", "done", 2 * D),
                        ("갱신 실패하면 어디로 떨어져?", "done", 2 * D - 1.5 * H),
                        ("그거 다이어그램으로 그릴 수 있게 단계만", "done", 2 * D - 3 * H),
                        ("이번 분기 인증 서버 비용은?", "scope_change_needed", 26 * H),
                        ("만료 시간 설정값 어디 있어", "done", 25 * H),
                        ("refresh 토큰 재사용 탐지는 문서에 있어?", "done", 22 * H),
                        ("그 탐지 실패 시 로그 형식", "done", 20 * H),
                        ("세션 고정 공격 대응 부분 요약", "done", 3 * H),
                        ("로그아웃 시 토큰 폐기 순서만", "done", 25 * 60)]:
        item(c, "minho", "ask-projectx", txt, "done", at, outcome=oc, cost=0.19, result="(데모) 문서 3.2절 기준으로 …", sid=sid)
    c = contract("seoyeon", "ask-projectx", "open", 5 * H, spent=0.22, expires=now + 18 * H, decided=now - 5 * H + 120,
                 first="온콜 대응 절차에서 결제 장애 단계만 뽑아 줘")
    sid = session(c, 3, 5 * H, 40)
    item(c, "seoyeon", "ask-projectx", "온콜 대응 절차에서 결제 장애 단계만 뽑아 줘", "done", 5 * H, outcome="done", cost=0.12, sid=sid,
         result="(데모) 1. 알림 확인 …")
    item(c, "seoyeon", "ask-projectx", "1단계 알림은 어디서 와?", "done", 40 * 60, outcome="done", cost=0.10, sid=sid,
         result="(데모) …")
    item(c, "seoyeon", "ask-projectx", "2단계에서 누구한테 연락해?", "running", 30, sid=sid)
    c = contract("dahye", "handbook", "open", 6 * D, budget=1, spent=0.08, expires=now + 1 * D, decided=now - 6 * D,
                 first="신규 입사자 장비 신청은 어디서 해?")
    sid = session(c, 3, 6 * D, 3 * D, 1, "시간 경과")
    item(c, "dahye", "handbook", "신규 입사자 장비 신청은 어디서 해?", "done", 6 * D, outcome="done", cost=0.03, sid=sid, result="(데모) …")
    item(c, "dahye", "handbook", "연차 신청 마감일 규칙", "done", 5 * D, outcome="done", cost=0.04, sid=sid, result="(데모) …")
    item(c, "dahye", "handbook", "A의 이번 주 일정 알려줘", "done", 3 * D, outcome="refused", cost=0.01, sid=sid,
         result="[거절] 사람에 관한 질문은 다루지 않습니다.")
    c = contract("jiwoo", "translate", "open", 26 * H, budget=1, spent=0, expires=now + 6 * D, decided=now - 26 * H,
                 first="이 릴리스 노트 영어로")
    item(c, "jiwoo", "translate", "이 릴리스 노트 영어로", "done", 26 * H, outcome="done", sid="", result="(데모) Release notes …")

    # closed / rejected
    c = contract("minho", "review-payments", "closed", 9 * D, budget=3, spent=3.02, decided=now - 9 * D, note="예산 소진",
                 first="결제 실패 알림 코드 리뷰")
    for i in range(6):
        item(c, "minho", "review-payments", f"결제 실패 알림 코드 리뷰 {i + 1}", "done", 9 * D - i * H, outcome="done",
             cost=0.5033, result="(데모) …")
    c = contract("dahye", "review-payments", "closed", 5 * D, budget=3, spent=1.38, expires=now - 3 * D, decided=now - 5 * D + 300,
                 note="작업이 끝나 닫음", first="환불 웹훅 재시도 코드 리뷰 초안")
    for i, at in enumerate((5 * D, 5 * D - 2 * H, 4 * D, 4 * D - H)):
        item(c, "dahye", "review-payments", f"환불 웹훅 재시도 리뷰 {i + 1}", "done", at, outcome="done", cost=0.345, result="(데모) …")
    contract("dahye", "ask-projectx", "rejected", 4 * D, decided=now - 4 * D + 900, note="projectX는 다혜 님 범위가 아니라서",
             first="projectX 전체 문서 요약해 줘")
    contract("seoyeon", "handbook", "closed", 12 * D, budget=1, spent=0.31, decided=now - 12 * D, note="기간 만료",
             first="휴가 신청 절차")

    s.record_usage("five_hour", 0.41, now + 2 * H)
    s.record_usage("seven_day", 0.28, now + 4 * D)


if __name__ == "__main__":
    main()
