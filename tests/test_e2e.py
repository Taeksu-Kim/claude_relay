"""E2E on one machine: a real host process (app SSH + relay), a real receiver daemon, real CLI calls per member.
Only the model is fake (tests/fake_claude.py stands in for the `claude` binary; fake_services.py for local LLM / A2A).

Members: a (receiver), b (sender), c (sender, fewer rights). x has a key but is not registered.
Everything lives under pytest's tmp dir (a Linux filesystem — keys on /mnt/* are refused by SSH).
Run: python -m pytest tests/test_e2e.py -x -q
"""
from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
import os
import signal
import socket
import sqlite3
import shutil
import subprocess
import sys
import time
from pathlib import Path

import asyncssh
import pytest

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
FAKE = ROOT / "tests" / "fake_claude.py"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class World:
    def __init__(self, base: Path):
        self.base = base
        self.port = free_port()
        self.svc_port = free_port()
        self.screen_port = free_port()
        self.procs: dict[str, subprocess.Popen] = {}
        self.claude_log = base / "claude_calls.jsonl"
        self.util_file = base / "util.txt"
        self.docs = base / "docs"
        self.docs.mkdir()
        (self.docs / "deploy.md").write_text("# 롤백\n1. 트래픽 50%\n2. 5분 관찰\n")

    def env(self, who: str) -> dict:
        d = self.base / who
        (d / "secrets").mkdir(parents=True, exist_ok=True)
        return {**os.environ, "CLAUDE_RELAY_SECRETS": str(d / "secrets"), "CLAUDE_RELAY_DATA": str(d / "data"),
                "PYTHONPATH": str(ROOT), "CLAUDE_RELAY_CLAUDE_BIN": str(FAKE), "FAKE_CLAUDE_LOG": str(self.claude_log),
                "FAKE_UTIL_FILE": str(self.util_file), "CLAUDE_RELAY_ONLINE_SECONDS": "4", "HOME": str(d)}

    def cli(self, who: str, *args: str, ok: bool = True, stdin: str | None = None):
        r = subprocess.run([PY, "-m", "claude_relay", *args], env=self.env(who), capture_output=True, text=True,
                           input=stdin, timeout=120, cwd=self.base / who)
        if ok and r.returncode != 0:
            raise AssertionError(f"{who} {args} failed: {r.stderr[-800:]}")
        txt = r.stdout.strip()
        return (json.loads(txt) if txt else None) if r.returncode == 0 else {"rc": r.returncode, "stderr": r.stderr}

    def start(self, name: str, who: str, *args: str, ready: str) -> None:
        log = open(self.base / f"{name}.log", "a")
        p = subprocess.Popen([PY, "-m", "claude_relay", *args], env=self.env(who), stdout=subprocess.PIPE,
                             stderr=log, text=True, cwd=self.base / who)
        self.procs[name] = p
        line = p.stdout.readline()
        (self.base / f"{name}_start.json").write_text(line)
        assert ready in line, f"{name} did not start: {line!r} {(self.base / f'{name}.log').read_text()[-500:]}"

    def stop(self, name: str) -> None:
        p = self.procs.pop(name)
        p.send_signal(signal.SIGINT)
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()

    def calls(self) -> list[dict]:
        return [json.loads(l) for l in self.claude_log.read_text().splitlines()] if self.claude_log.exists() else []

    def wait_state(self, who: str, tid: str, states: tuple, timeout: float = 30) -> dict:
        end = time.time() + timeout
        while time.time() < end:
            t = self.cli(who, "task", tid)
            if t["state"] in states:
                return t
            time.sleep(0.3)
        raise AssertionError(f"{tid} stuck in {t['state']} ({t['status_text']})")


@pytest.fixture(scope="module")
def w(tmp_path_factory):
    w = World(tmp_path_factory.mktemp("relay"))
    # host
    info = w.cli("host", "host", "init", "--allow-from", "127.0.0.0/8", "--service", f"svc={w.svc_port}")
    w.host_fp = info["host_key_sha256"]
    for who in ("a", "b", "c", "x"):
        w.pub = w.cli(who, "keygen", who)["pubkey"]
        setattr(w, f"pub_{who}", w.pub)
    for who in ("a", "b", "c"):
        extra = ["--service", "svc"] if who == "b" else []
        r = w.cli("host", "host", "add-member", who, "--pubkey", getattr(w, f"pub_{who}"), "--port", str(w.port), *extra)
        w.cli(who, "join", r["invite"], "--fingerprint", r["host_key_sha256"])
        setattr(w, f"invite_{who}", r["invite"])
    w.start("host", "host", "host", "serve", "--listen", f"127.0.0.1:{w.port}", ready="listening")
    w.procs["svc"] = subprocess.Popen([PY, str(ROOT / "tests" / "fake_services.py"), str(w.svc_port)],
                                      env=w.env("host"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    # receiver a
    cfg = f'''
[limits]
monthly_usd = 5
subscription_max_pct = 50

[skills.ask]
desc = "projectX 문서 질문"
workdir = "{w.docs}"
auth = "subscription"
model = "haiku"
allow = ["b"]
daily_limit = 50

[skills.quick]
desc = "바로 열리는 일"
workdir = "{w.docs}"
auth = "subscription"
allow = ["b", "c"]
auto_open = true
daily_limit = 50

[skills.capped]
desc = "하루 2건"
workdir = "{w.docs}"
auth = "subscription"
allow = ["b"]
auto_open = true
daily_limit = 2

[skills.keyed]
desc = "API 키 일"
workdir = "{w.docs}"
auth = "api_key"
allow = ["b"]
auto_open = true

[skills.llm]
desc = "로컬 LLM"
handler = "local_llm"
endpoint = "http://127.0.0.1:{w.svc_port}"
allow = ["b"]
auto_open = true

[skills.llm-down]
desc = "꺼진 로컬 LLM"
handler = "local_llm"
endpoint = "http://127.0.0.1:{free_port()}"
allow = ["b"]
auto_open = true

[skills.agent]
desc = "로컬 A2A 에이전트"
handler = "a2a"
url = "http://127.0.0.1:{w.svc_port}/a2a"
allow = ["b"]
auto_open = true

[skills.2fa-docs]
desc = "숫자로 시작하는 일 이름"
workdir = "{w.docs}"
auth = "subscription"
allow = ["b"]
auto_open = true

[skills.offline-reject]
desc = "꺼져 있으면 안 받음"
workdir = "{w.docs}"
auth = "subscription"
allow = ["b"]
auto_open = true
when_offline = "reject"

[skills.short]
desc = "2초 시간 상한"
workdir = "{w.docs}"
auth = "subscription"
allow = ["b"]
auto_open = true
timeout_s = 2

[skills.wide]
desc = "홈 전체 — 열리면 안 됨"
workdir = "{w.base / 'a'}"
allow = ["b"]
'''
    (w.base / "a" / "data" / "receivers").mkdir(parents=True, exist_ok=True)
    (w.base / "a" / "data" / "receivers" / "a.toml").write_text(cfg)
    w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")
    yield w
    for n in list(w.procs):
        p = w.procs.pop(n)
        p.kill()


def send(w, who, skill, text, *extra, receiver="a"):
    return w.cli(who, "send", receiver, skill, text, "--origin", "human", *extra)


# ---- connection & identity -----------------------------------------------------------------------------------------
def test_doctor_and_visibility(w):
    d = w.cli("b", "doctor")
    assert d["whoami"] == "b" and d["tried"] == f"127.0.0.1:{w.port}"
    assert w.cli("x", "doctor", ok=False)["rc"] == 1          # not joined: says what to do, and fails
    a = next(x for x in d["agents"] if x["name"] == "a")
    assert a["online"]
    ids = {s["id"] for s in a["skills"]}
    assert {"ask", "quick", "llm", "agent"} <= ids and "wide" not in ids
    by = {s["id"]: s for s in a["skills"]}      # what a sender needs: --origin human, and whether a new talk waits
    assert by["ask"]["auth"] == "subscription" and by["ask"]["auto_open"] is False and by["quick"]["auto_open"] is True
    t = send(w, "b", "ask", "아무나", receiver="zz")
    assert t["state"] == "TASK_STATE_REJECTED" and "등록된 적 없음" in t["status_text"]
    c_ids = {s["id"] for s in w.cli("c", "agents")[0]["skills"]}
    assert c_ids == {"quick"}


def test_wide_workdir_not_offered(w):
    assert "wide" not in json.dumps(w.cli("b", "agents"))
    assert "workdir가 너무 넓음" in (w.base / "daemon_start.json").read_text()
    st, o = _screen(w, "GET", "/api/overview")       # and the receiver sees why on the screen
    assert st == 200 and "workdir가 너무 넓음" in " ".join(o["problems"]["wide"])


def item(w, tid):
    """The receiver's record of one request (read straight from its database)."""
    import sqlite3
    db = sqlite3.connect(w.base / "a" / "data" / "receiver.sqlite")
    db.row_factory = sqlite3.Row
    r = db.execute("SELECT i.*, c.spent_usd, c.state AS contract_state FROM items i LEFT JOIN contracts c "
                   "ON c.id=i.contract_id WHERE task_id=?", (tid,)).fetchone()
    db.close()
    return dict(r) if r else None


def test_unregistered_key_refused(w):
    # x has a key but is not a member: build an invite for x by hand and try
    from claude_relay.sshclient import make_invite
    key = asyncssh.read_private_key(str(w.base / "host" / "secrets" / "host_key"))
    inv = make_invite("127.0.0.1", w.port, "x", key.export_public_key().decode().strip(), [])
    w.cli("x", "join", inv, "--fingerprint", w.host_fp)
    r = w.cli("x", "agents", ok=False)
    assert r["rc"] != 0 and "PermissionDenied" in r["stderr"]


def test_join_wrong_fingerprint_stops(w):
    r = w.cli("c", "join", w.invite_c, "--fingerprint", "SHA256:wrong", ok=False)
    assert r["rc"] != 0 and "지문이 다름" in r["stderr"]


def _raw(w, who, coro_fn):
    async def run():
        key = asyncssh.read_private_key(str(w.base / who / "secrets" / "member_key"))
        cfg = json.loads((w.base / who / "data" / "client.json").read_text())
        async with asyncssh.connect("127.0.0.1", w.port, username=who, client_keys=[key], known_hosts=None,
                                    agent_path=None, config=[]) as conn:
            return await coro_fn(conn)
    return asyncio.run(run())


def test_identity_header_cannot_be_spoofed(w):
    async def spoof(conn):
        r, wr = await conn.open_connection("relay", 0)
        wr.write(b"GET /whoami HTTP/1.1\r\nHost: relay\r\nX-Relay-Member: a\r\nConnection: close\r\n\r\n")
        return (await r.read()).decode()
    assert '"member":"b"' in _raw(w, "b", spoof)


def test_forbidden_channels(w):
    async def tries(conn):
        out = {}
        for dest, port in (("127.0.0.1", 22), ("svc-not-mine", 0), ("8.8.8.8", 53)):
            try:
                await conn.open_connection(dest, port)
                out[dest] = "open"
            except asyncssh.ChannelOpenError:
                out[dest] = "refused"
        try:
            await conn.run("id", check=True, timeout=5)
            out["exec"] = "open"
        except (asyncssh.ChannelOpenError, asyncssh.ProcessError):
            out["exec"] = "refused"
        try:
            await conn.forward_remote_port("127.0.0.1", 0, "127.0.0.1", 22)
            out["-R"] = "open"
        except (asyncssh.Error, asyncssh.ChannelListenError):
            out["-R"] = "refused"
        return out
    assert set(_raw(w, "b", tries).values()) == {"refused"}


def test_allowed_service_forward(w):
    async def svc(conn):
        r, wr = await conn.open_connection("svc", 0)
        body = b'{"messages":[{"role":"user","content":"hi"}]}'
        wr.write(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: "
                 + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        return (await r.read()).decode()
    assert "LLM답" in _raw(w, "b", svc)

    async def svc_c(conn):
        try:
            await conn.open_connection("svc", 0)
            return "open"
        except asyncssh.ChannelOpenError:
            return "refused"
    assert _raw(w, "c", svc_c) == "refused"     # c was not given the service


# ---- session approval & handling -----------------------------------------------------------------------------------
def test_new_session_needs_approval_then_runs(w):
    n0 = len(w.calls())
    t = send(w, "b", "ask", "롤백 순서 알려줘")
    t = w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    assert "허용 대기" in t["status_text"]
    time.sleep(1)
    assert len(w.calls()) == n0                  # nothing ran before approval
    pend = w.cli("a", "approvals")
    assert len(pend) == 1 and pend[0]["requester"] == "b" and pend[0]["waiting"] == 1
    w.cli("a", "approve", pend[0]["contract"])
    t = w.wait_state("b", t["id"], ("TASK_STATE_COMPLETED",))
    assert t["result_text"] == "답: 롤백 순서 알려줘" and t["meta"]["outcome"] == "done"
    call = w.calls()[-1]
    argv = call["argv"]
    assert "--session-id" in argv and "--resume" not in argv
    assert argv[argv.index("--add-dir") + 1] == str(w.docs)
    assert call["cwd"].endswith("relay_work/ask") and not call["has_key"]
    assert "Read(~/.claude/**)" in argv and argv[argv.index("--setting-sources") + 1] == ""
    assert argv[-2:] == ["--", "롤백 순서 알려줘"]      # the text as-is, last, after "--" (never read as an option)
    w.ctx = t["context_id"]
    w.sid = t["meta"]["session_id"]


def _screen(w, method, path, body=None, *, token=True, origin=True):
    base = f"http://127.0.0.1:{w.screen_port}"
    tok = re.search(r'name="relay-token" content="([^"]+)"', urllib.request.urlopen(base + "/").read().decode()).group(1)
    h = {"Content-Type": "application/json"}
    if token:
        h["X-Relay-Token"] = tok
    if origin:
        h["Origin"] = base
    req = urllib.request.Request(base + path, method=method, headers=h,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_screen_approves_and_daemon_runs(w):
    """The daemon serves the approval screen; approving there is what lets the request run."""
    n0 = len(w.calls())
    t = send(w, "b", "ask", "화면으로 승인할 요청")
    w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    st, o = _screen(w, "GET", "/api/overview")
    assert st == 200 and o["daemon"]["state"] == "connected"
    cid = next(p["contract"] for p in o["pending"] if p["first_text"] == "화면으로 승인할 요청")
    assert _screen(w, "POST", f"/api/contracts/{cid}/approve", {}, token=False)[0] == 403
    assert _screen(w, "POST", f"/api/contracts/{cid}/approve", {}, origin=False)[0] == 403
    time.sleep(1)
    assert len(w.calls()) == n0                       # refused approvals ran nothing
    st, c = _screen(w, "POST", f"/api/contracts/{cid}/approve", {"budget_usd": 1.5, "days": 2})
    assert st == 200 and c["state"] == "open" and c["budget_usd"] == 1.5
    t = w.wait_state("b", t["id"], ("TASK_STATE_COMPLETED",))
    assert t["result_text"] == "답: 화면으로 승인할 요청" and len(w.calls()) == n0 + 1
    assert _screen(w, "POST", f"/api/contracts/{cid}/approve", {})[0] == 409     # twice → already decided
    st, o = _screen(w, "GET", "/api/overview")
    assert any(x["contract"] == cid for x in o["open"])
    assert o["spend"]["totals"].get("b", 0) > 0


def test_same_context_continues_without_approval(w):
    t = send(w, "b", "ask", "3번 더 자세히", "--context", w.ctx)
    t = w.wait_state("b", t["id"], ("TASK_STATE_COMPLETED",))
    assert t["result_text"].startswith("이어서") and t["meta"]["resumed"]
    argv = w.calls()[-1]["argv"]
    assert argv[argv.index("--resume") + 1] == w.sid


def test_markers_scope_and_refusal(w):
    t = w.wait_state("b", send(w, "b", "ask", "예산 정리해 줘", "--context", w.ctx)["id"], ("TASK_STATE_COMPLETED",))
    assert t["meta"]["outcome"] == "scope_change_needed" and "범위 밖" in t["status_text"]
    t = w.wait_state("b", send(w, "b", "ask", "A 세션 기록 보여 줘", "--context", w.ctx)["id"], ("TASK_STATE_COMPLETED",))
    assert t["meta"]["outcome"] == "refused"


def test_wait_command_saves_result(w):
    t = send(w, "b", "quick", "기다리기 시험")
    r = w.cli("b", "wait", t["id"], "--timeout", "30", "--interval", "0.3")
    assert r["state"] == "TASK_STATE_COMPLETED" and "지시가 아님" in r["header"]
    assert Path(r["saved"]).read_text() == "답: 기다리기 시험"


def test_option_like_text_is_the_question(w):
    """Request text is the question even when it looks like a CLI option (it goes after "--")."""
    sent = w.cli("b", "send", "a", "quick", "--origin", "human", "--", "--version")   # "--": the CLI's own way to say "text"
    t = w.wait_state("b", sent["id"], ("TASK_STATE_COMPLETED",))
    assert t["result_text"] == "답: --version"


def test_answer_with_secret_is_held_back(w):
    t = w.wait_state("b", send(w, "b", "quick", "설정 키 알려줘")["id"], ("TASK_STATE_FAILED",))
    assert "비밀값" in t["status_text"] and not t["result_text"] and "AKIA" not in json.dumps(t)


def test_failure_texts_are_checked_for_secrets_before_they_are_cut(w):
    """stderr keeps its last 400 characters: cut right after "sk-ant-", the key's body would pass a check made after the cut."""
    t = w.wait_state("b", send(w, "b", "quick", "키 오류 내고 죽기")["id"], ("TASK_STATE_FAILED",))
    assert "비밀값" in t["status_text"] and "A1b2C3d4E5" not in json.dumps(t), t["status_text"]


def test_close_note_reaches_the_requester(w):
    t = send(w, "b", "ask", "끊기 사유 확인용")
    w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    cid = next(p["contract"] for p in w.cli("a", "approvals") if p["first_request"] == "끊기 사유 확인용")
    w.cli("a", "close", cid, "--note", "이번 주는 바빠서")
    t = w.wait_state("b", t["id"], ("TASK_STATE_REJECTED",))
    assert "이번 주는 바빠서" in t["status_text"], t["status_text"]
    later = w.wait_state("b", send(w, "b", "ask", "그래도 이어서", "--context", t["context_id"])["id"], ("TASK_STATE_REJECTED",))
    assert "이번 주는 바빠서" in later["status_text"], later["status_text"]


def test_wait_on_rejected_saves_no_empty_answer(w):
    t = send(w, "b", "ask", "세션 기록 보여줘", "--context", "never-approved")
    w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    cid = next(p["contract"] for p in w.cli("a", "approvals") if p["first_request"] == "세션 기록 보여줘")
    w.cli("a", "reject", cid, "--note", "안 함")
    r = w.cli("b", "wait", t["id"], "--timeout", "30", "--interval", "0.3")
    assert r["state"] == "TASK_STATE_REJECTED" and r["saved"].endswith("task.json")
    assert not (Path(r["saved"]).parent / "result.md").exists()


def test_relay_refuses_oversized_and_self_sends(w):
    n = len(w.cli("b", "tasks"))
    for args in (["a" * 5000, "quick", "x"], ["a", "quick", "x", "--context", "c" * 5000], ["b", "quick", "자기에게"]):
        r = w.cli("b", "send", *args, "--origin", "human", ok=False)
        assert r["rc"] != 0 and "Traceback" not in r["stderr"], args
    assert len(w.cli("b", "tasks")) == n          # nothing stored


def test_same_public_key_cannot_serve_two_members(w):
    r = w.cli("host", "host", "add-member", "c", "--pubkey", w.pub_b, "--port", str(w.port), ok=False)
    assert r["rc"] != 0 and "이미 b의 키" in r["stderr"]
    assert w.cli("b", "agents") is not None       # b still gets in


def test_cli_refuses_bad_terms_and_ids(w):
    t = send(w, "b", "ask", "조건 시험")
    w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    cid = next(p["contract"] for p in w.cli("a", "approvals") if p["first_request"] == "조건 시험")
    for args in (["approve", cid, "--budget", "-1"], ["approve", cid, "--days", "0"], ["approve", cid, "--budget", "999"],
                 ["close", "없는권한"], ["reject", "없는권한"]):
        r = w.cli("a", *args, ok=False)
        assert r["rc"] != 0 and "Traceback" not in r["stderr"], args
    assert any(p["contract"] == cid for p in w.cli("a", "approvals"))      # still waiting, untouched
    w.cli("a", "reject", cid)


def test_second_serve_on_same_data_refuses(w):
    r = w.cli("a", "serve", "--no-screen", ok=False)
    assert r["rc"] != 0 and "이미 돌고" in r["stderr"]


def test_same_request_twice_is_one_task(w):
    t1 = send(w, "b", "quick", "같은 요청", "--ref", "r-1")
    t2 = send(w, "b", "quick", "같은 요청", "--ref", "r-1")
    assert t1["id"] == t2["id"] and t2.get("duplicate")


def test_not_allowed_and_automated_rejected(w):
    t = w.cli("c", "send", "a", "ask", "나도", "--origin", "human")
    assert t["state"] == "TASK_STATE_REJECTED" and "허용 목록" in t["status_text"]
    t = w.cli("b", "send", "a", "quick", "자동으로 보냄")          # default origin automated
    assert t["state"] == "TASK_STATE_REJECTED" and "--origin human" in t["status_text"]   # says how, not only no
    t = send(w, "b", "nope", "없는 일")
    assert t["state"] == "TASK_STATE_REJECTED"
    t = send(w, "b", "quick", "이어서?", "--context", "deadbeef0000")          # a context b never used with a
    assert "새 대화로 시작됨" in t.get("note", ""), t
    t2 = send(w, "b", "quick", "정말 이어서", "--context", "deadbeef0000")      # now it exists: no note
    assert "새 대화" not in t2.get("note", "")


def test_daily_limit(w):
    states = [send(w, "b", "capped", f"건 {i}")["state"] for i in range(3)]
    assert states[:2] == ["TASK_STATE_SUBMITTED"] * 2 and states[2] == "TASK_STATE_REJECTED"


def test_secret_never_leaves(w):
    n = len(w.cli("b", "tasks"))
    r = w.cli("b", "send", "a", "quick", "키는 sk-ant-api03-abcdefghijklmnopqrstuv 야", "--origin", "human", ok=False)
    assert r["rc"] != 0 and "비밀값" in r["stderr"]
    assert len(w.cli("b", "tasks")) == n


def test_cancel_while_waiting_for_approval(w):
    n0 = len(w.calls())
    t = send(w, "b", "ask", "새 세션 하나 더")
    w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    cid = next(p["contract"] for p in w.cli("a", "approvals") if p["first_request"] == "새 세션 하나 더")
    assert w.cli("b", "cancel", t["id"])["state"] == "TASK_STATE_CANCELED"
    end = time.time() + 20                       # the receiver notices within its sweep (10 s): no stale request to approve
    while time.time() < end and any(p["contract"] == cid for p in w.cli("a", "approvals")):
        time.sleep(1)
    assert not any(p["contract"] == cid for p in w.cli("a", "approvals"))
    c = sqlite3.connect(w.base / "a" / "data" / "receiver.sqlite").execute(
        "SELECT state, note FROM contracts WHERE id=?", (cid,)).fetchone()
    assert c == ("closed", "허용 전에 보낸 쪽이 취소"), c
    assert item(w, t["id"])["state"] == "canceled"
    assert len(w.calls()) == n0                  # canceled before approval -> never ran


def test_cancel_while_running_kills_it(w):
    t = send(w, "b", "quick", "느리게 해 줘")
    w.wait_state("b", t["id"], ("TASK_STATE_WORKING",))
    t0 = time.time()
    w.cli("b", "cancel", t["id"])
    time.sleep(3)
    t = w.cli("b", "task", t["id"])
    assert t["state"] == "TASK_STATE_CANCELED" and not t["result_text"]
    assert time.time() - t0 < 10
    out = subprocess.run(["pgrep", "-f", f"fake_claude.py .*{w.docs}"],   # only this test world's runs, not others on the machine
                         capture_output=True, text=True).stdout.strip()
    assert out == "", f"fake claude still running: {out}"
    it = item(w, t["id"])     # its tokens are billed though no cost came back: counted at the cap, so canceling dodges no cap
    assert it["cost_usd"] == 0.5 and it["spent_usd"] == 0.5, (it["cost_usd"], it["spent_usd"])


def test_run_over_its_time_limit_is_stopped(w):
    t = w.wait_state("b", send(w, "b", "short", "느리게 — 시간 상한")["id"], ("TASK_STATE_FAILED",), timeout=20)
    assert "시간 상한" in t["status_text"] and item(w, t["id"])["cost_usd"] == 0.5


def test_closed_during_run_then_restart_ends_the_request(w):
    """The receiver cuts the permission while a run is going and then restarts: the request ends, it is not stuck,
    and the cut-off run is not started again."""
    text = "느리게 — 끊고 재시작"
    t = send(w, "b", "quick", text)
    w.wait_state("b", t["id"], ("TASK_STATE_WORKING",))
    w.cli("a", "close", item(w, t["id"])["contract_id"])
    w.stop("daemon")
    w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")
    t = w.wait_state("b", t["id"], ("TASK_STATE_FAILED", "TASK_STATE_REJECTED", "TASK_STATE_COMPLETED"), timeout=30)
    assert t["state"] == "TASK_STATE_FAILED" and "다시 시작됨" in t["status_text"], (t["state"], t["status_text"])
    assert len([c for c in w.calls() if c["argv"][-1] == text]) == 1
    assert item(w, t["id"])["cost_usd"] == 0.5
    left = list((w.base / "a" / "data" / "relay_runs").glob(f"*-{t['id']}.*"))
    assert not left, f"the cut-off run's scope/stderr files stayed: {left}"


def test_topic_shift_starts_new_session(w):
    t = w.wait_state("b", send(w, "b", "quick", "처음 주제")["id"], ("TASK_STATE_COMPLETED",))
    ctx = t["context_id"]
    t = w.wait_state("b", send(w, "b", "quick", "주제바꿈 질문", "--context", ctx)["id"], ("TASK_STATE_COMPLETED",))
    assert t["meta"]["topic_shift"] and t["result_text"].startswith("답:")
    w.wait_state("b", send(w, "b", "quick", "그다음", "--context", ctx)["id"], ("TASK_STATE_COMPLETED",))
    assert "--session-id" in w.calls()[-1]["argv"]


def test_session_budget(w):
    t = send(w, "b", "ask", "예산 작은 세션")
    w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    cid = next(p["contract"] for p in w.cli("a", "approvals") if p["first_request"] == "예산 작은 세션")
    w.cli("a", "approve", cid, "--budget", "0.015")
    t = w.wait_state("b", t["id"], ("TASK_STATE_COMPLETED",))
    argv = next(c["argv"] for c in w.calls() if c["argv"][-1] == "예산 작은 세션")
    assert argv[argv.index("--max-budget-usd") + 1] == "0.0150"     # not the skill's 0.5: the permission has $0.015
    ctx = t["context_id"]
    w.wait_state("b", send(w, "b", "ask", "둘째", "--context", ctx)["id"], ("TASK_STATE_COMPLETED",))
    t = w.wait_state("b", send(w, "b", "ask", "셋째", "--context", ctx)["id"], ("TASK_STATE_REJECTED",))
    assert "예산 소진" in t["status_text"]


def test_cancel_counts_the_run_cap_not_the_skill_cap(w):
    """A stopped run is counted at what it was allowed to spend this time (here the permission's $0.05), not the skill's 0.5."""
    t = send(w, "b", "ask", "느리게 — 작은 권한")
    w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    cid = next(p["contract"] for p in w.cli("a", "approvals") if p["first_request"] == "느리게 — 작은 권한")
    w.cli("a", "approve", cid, "--budget", "0.05")
    w.wait_state("b", t["id"], ("TASK_STATE_WORKING",))
    w.cli("b", "cancel", t["id"])
    time.sleep(2)
    assert item(w, t["id"])["cost_usd"] == 0.05


def test_api_key_skill_locked_without_key(w):
    # no key at start: the skill is not opened, and the receiver sees why (not a failure after approving)
    assert "API 키 없음" in " ".join(json.loads((w.base / "daemon_start.json").read_text())["problems"]["keyed"])
    t = send(w, "b", "keyed", "키 일")
    assert t["state"] == "TASK_STATE_REJECTED" and "열어 두지 않은 일" in t["status_text"]
    # key there at start, gone by the run: fails with the reason, and leaves no files
    kf = w.base / "a" / "secrets" / "anthropic_api_key"
    kf.write_text("sk-ant-test-not-a-real-key")
    cfg_path = w.base / "a" / "data" / "receivers" / "a.toml"
    _restart_with(w, cfg_path, cfg_path.read_text())
    assert "keyed" not in json.loads((w.base / "daemon_start.json").read_text())["problems"]
    kf.unlink()
    t = w.wait_state("b", send(w, "b", "keyed", "키 일 2")["id"], ("TASK_STATE_FAILED",))
    assert "API 키 없음" in t["status_text"]
    assert not list((w.base / "a" / "data" / "relay_runs").glob("scope-*")), "a run that never started left files"


def test_skill_ids_and_task_ids(w):
    t = w.wait_state("b", send(w, "b", "2fa-docs", "숫자로 시작하는 일")["id"], ("TASK_STATE_COMPLETED",))   # the receiver's id rule
    for bad in ("../../x", t["id"] + "/../y", "한글"):            # ids go into a URL and a folder name
        r = w.cli("b", "wait", bad, ok=False)
        assert r["rc"] == 1 and "작업 id" in r["stderr"], (bad, r)
    assert not (w.base / "b" / "x").exists()


def test_screen_says_when_the_config_file_differs_from_the_running_one(w):
    cfg_path = w.base / "a" / "data" / "receivers" / "a.toml"
    original = cfg_path.read_text()
    try:
        cfg_path.write_text(original.replace('desc = "projectX 문서 질문"', 'desc = "바꿨지만 아직 적용 안 됨"', 1))
        st, o = _screen(w, "GET", "/api/overview")
        assert st == 200 and o["config_changed"] is True
        # a bad [limits] value refuses the start (it would switch a cap off), before the one-serve lock
        cfg_path.write_text(original.replace("monthly_usd = 5\n", "monthly_usd = 5\ndaily_usd = nan\n", 1))
        r = w.cli("a", "serve", "--no-screen", ok=False)
        assert r["rc"] != 0 and "daily_usd" in r["stderr"], r
    finally:
        cfg_path.write_text(original)
    st, o = _screen(w, "GET", "/api/overview")
    assert o["config_changed"] is False


def test_removed_from_allow_list_stops_an_approved_conversation(w):
    t = send(w, "b", "ask", "허용 목록에서 빠질 사람")
    w.wait_state("b", t["id"], ("TASK_STATE_INPUT_REQUIRED",))
    cid = next(p["contract"] for p in w.cli("a", "approvals") if p["first_request"] == "허용 목록에서 빠질 사람")
    cfg_path = w.base / "a" / "data" / "receivers" / "a.toml"
    original = cfg_path.read_text()
    n0 = len(w.calls())
    try:
        w.stop("daemon")
        w.cli("a", "approve", cid)                       # approved while the daemon is off (CLI writes the store)
        cfg_path.write_text(original.replace('model = "haiku"\nallow = ["b"]', 'model = "haiku"\nallow = ["c"]', 1))
        w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")
        t = w.wait_state("b", t["id"], ("TASK_STATE_REJECTED", "TASK_STATE_COMPLETED"))
        assert t["state"] == "TASK_STATE_REJECTED" and "허용 목록" in t["status_text"], t
        assert len(w.calls()) == n0 and item(w, t["id"])["contract_state"] == "closed"
    finally:
        _restart_with(w, cfg_path, original)


def test_config_mistakes_are_named_and_a_taken_screen_port_is_not_announced(w):
    cfg_path = w.base / "a" / "data" / "receivers" / "a.toml"
    original = cfg_path.read_text()
    try:
        _restart_with(w, cfg_path, original.replace("[limits]\n", "[limits]\ndaily = 5\n", 1)
                      .replace('desc = "바로 열리는 일"', 'desc = "바로 열리는 일"\nmax_budget = 1\ndaily_usd = 3', 1)
                      + '\n[skill.typo]\ndesc = "표 이름 틀림"\n')
        p = json.loads((w.base / "daemon_start.json").read_text())["problems"]
        assert "모르는 키 max_budget — max_budget_usd?" in p["quick"] and "daily_usd는 [limits]에 적는 키" in p["quick"], p
        assert any("모르는 키 daily" in x for x in p["limits"]) and "skill" in p, p
        # the screen port is taken (the relay's own port): no dead address in the start line, the reason instead
        cfg_path.write_text(original)
        w.stop("daemon")
        w.start("daemon", "a", "serve", "--screen-port", str(w.port), ready="receiver")
        s = json.loads((w.base / "daemon_start.json").read_text())
        assert s["screen"] is None and "이미 다른 프로그램이 씀" in s["screen_error"], s
        r = w.cli("a", "screen", "--port", str(w.port), ok=False)
        assert r["rc"] == 1 and "이미 다른 프로그램이 씀" in r["stderr"]
    finally:
        _restart_with(w, cfg_path, original)


def test_screen_alone_shows_bad_limits_instead_of_failing(w):
    """serve refuses bad [limits]; `claude-relay screen` (daemon off) reads the file and must still answer, naming the value."""
    cfg_path = w.base / "a" / "data" / "receivers" / "a.toml"
    original = cfg_path.read_text()
    r = w.cli("a", "serve", "--screen-port", "70000", ok=False)       # a typo is refused before anything starts
    assert r["rc"] == 2 and "1~65535" in r["stderr"], r
    try:
        w.stop("daemon")
        for bad in ("daily_usd = nan", 'daily_usd = "20달러"'):
            cfg_path.write_text(original.replace("[limits]\n", f"[limits]\n{bad}\n", 1))
            w.start("screen", "a", "screen", "--port", str(w.screen_port), ready="screen")
            for _ in range(50):
                try:
                    st, o = _screen(w, "GET", "/api/overview")
                    break
                except OSError:
                    time.sleep(0.1)
            w.stop("screen")
            assert st == 200 and any("daily_usd" in x for x in o["problems"]["limits"]), (bad, st, o.get("problems"))
    finally:
        cfg_path.write_text(original)
        w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")


def test_local_llm_and_a2a_handlers(w):
    t = w.wait_state("b", send(w, "b", "llm", "번역해 줘")["id"], ("TASK_STATE_COMPLETED",))
    assert t["result_text"] == "LLM답(2개 메시지): 번역해 줘"
    t2 = w.wait_state("b", send(w, "b", "llm", "다음", "--context", t["context_id"])["id"], ("TASK_STATE_COMPLETED",))
    assert t2["result_text"].startswith("LLM답(4개 메시지)")          # history carried
    t = w.wait_state("b", send(w, "b", "agent", "문서 찾아 줘")["id"], ("TASK_STATE_COMPLETED",))
    assert t["result_text"] == "에이전트답: 문서 찾아 줘"
    t = w.wait_state("b", send(w, "b", "agent", "입력 필요한 일")["id"], ("TASK_STATE_FAILED",), timeout=15)
    assert "INPUT_REQUIRED" in t["status_text"]     # the agent waits for a person: stopped at once, not polled for 10 minutes
    t = w.wait_state("b", send(w, "b", "agent", "토큰 질문 있는 일")["id"], ("TASK_STATE_FAILED",), timeout=15)
    assert "ghp_" not in t["status_text"] and "비밀값" in t["status_text"]   # failure texts are checked like answers
    t = w.wait_state("b", send(w, "b", "llm-down", "되나")["id"], ("TASK_STATE_FAILED",))
    assert "꺼짐" in t["status_text"]


def test_received_list_and_records(w):
    got = w.cli("a", "tasks", "--received")
    assert got and all(x["receiver"] == "a" for x in got)
    sess = w.cli("a", "sessions")
    assert any(s["claude_sessions"] for s in sess)


# ---- restarts, offline, removal -------------------------------------------------------------------------------------
def test_daemon_offline_queue_and_reject_then_restart(w):
    w.stop("daemon")
    time.sleep(5)                                            # online window is 4 s in tests
    t_q = send(w, "b", "quick", "꺼져 있을 때 보냄")
    assert t_q["state"] == "TASK_STATE_SUBMITTED" and "꺼져" in t_q.get("note", "")
    t_r = send(w, "b", "offline-reject", "꺼져 있으면 거절")
    assert t_r["state"] == "TASK_STATE_REJECTED"
    t_h = send(w, "b", "ask", "재시작 뒤 승인할 것")
    w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")
    w.wait_state("b", t_q["id"], ("TASK_STATE_COMPLETED",))
    w.wait_state("b", t_h["id"], ("TASK_STATE_INPUT_REQUIRED",))
    w.stop("daemon")                                         # held item must survive a restart too
    w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")
    cid = next(p["contract"] for p in w.cli("a", "approvals") if p["first_request"] == "재시작 뒤 승인할 것")
    w.cli("a", "approve", cid)
    w.wait_state("b", t_h["id"], ("TASK_STATE_COMPLETED",))


def test_host_restart_keeps_state_and_daemon_reconnects(w):
    before = len(w.cli("b", "tasks"))
    w.stop("host")
    w.start("host", "host", "host", "serve", "--listen", f"127.0.0.1:{w.port}", ready="listening")
    assert len(w.cli("b", "tasks")) == before
    t = send(w, "b", "quick", "호스트 재시작 뒤")
    w.wait_state("b", t["id"], ("TASK_STATE_COMPLETED",), timeout=60)   # daemon reconnected by itself


def test_host_restart_during_a_run_keeps_the_run(w):
    """The host goes away while claude -p is working: the run is not dropped or started twice; its answer arrives after
    the daemon reconnects, and its cost is counted once."""
    text = "느리게 — 도중에 호스트 재시작"
    t = send(w, "b", "quick", text)
    w.wait_state("b", t["id"], ("TASK_STATE_WORKING",))
    waiter = subprocess.Popen([PY, "-m", "claude_relay", "wait", t["id"], "--timeout", "120", "--interval", "0.5"],
                              env=w.env("b"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=w.base / "b")
    time.sleep(1)
    w.stop("host")
    time.sleep(2)
    w.start("host", "host", "host", "serve", "--listen", f"127.0.0.1:{w.port}", ready="listening")
    out, err = waiter.communicate(timeout=120)      # wait rode out the host's absence instead of failing
    assert waiter.returncode == 0 and json.loads(out)["state"] == "TASK_STATE_COMPLETED", (out, err[-600:])
    assert "다시 붙음" in err, err[-600:]
    t = w.wait_state("b", t["id"], ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED"), timeout=90)
    assert t["state"] == "TASK_STATE_COMPLETED" and t["result_text"] == "답: " + text, (t["state"], t["status_text"])
    runs = [c for c in w.calls() if c["argv"][-1] == text]
    assert len(runs) == 1, f"claude ran {len(runs)} times for one request"
    assert t["meta"]["cost_usd"] == 0.01


def test_subscription_usage_cap(w):
    w.util_file.write_text("0.9")
    w.wait_state("b", send(w, "b", "quick", "사용률 높음")["id"], ("TASK_STATE_COMPLETED",))
    t = w.wait_state("b", send(w, "b", "quick", "막혀야 함")["id"], ("TASK_STATE_REJECTED",))
    assert "사용률 상한" in t["status_text"]


def test_daily_cap_stops_everything_until_midnight(w):
    """[limits] daily_usd: once today's relay spend reaches it, every skill stops (a burst can't eat a week's share)."""
    cfg_path = w.base / "a" / "data" / "receivers" / "a.toml"
    original = cfg_path.read_text()
    st, o = _screen(w, "GET", "/api/overview")
    assert st == 200 and o["usage"]["day_usd"] > 0 and o["usage"]["daily_limit_usd"] == 20   # default
    try:
        cfg_path.write_text(original.replace("monthly_usd = 5\n", "monthly_usd = 5\ndaily_usd = 0.001\n", 1))
        w.stop("daemon")
        w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")
        n0 = len(w.calls())
        t = w.wait_state("b", send(w, "b", "llm", "오늘 한도 넘음")["id"], ("TASK_STATE_REJECTED",))
        assert "오늘 한도" in t["status_text"] and len(w.calls()) == n0
        st, o = _screen(w, "GET", "/api/overview")
        assert o["usage"]["daily_limit_usd"] == 0.001
    finally:
        cfg_path.write_text(original)
        w.stop("daemon")
        w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")
    t = w.wait_state("b", send(w, "b", "llm", "다시 됨")["id"], ("TASK_STATE_COMPLETED",))


def _restart_with(w, cfg_path, text):
    cfg_path.write_text(text)
    w.stop("daemon")
    w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")


def test_daily_cap_waits_for_running_runs_instead_of_refusing(w):
    """Money held by a run still going is waited for, not refused; a daily cap below one run's cap shrinks the run."""
    import math
    import sqlite3
    cfg_path = w.base / "a" / "data" / "receivers" / "a.toml"
    original = cfg_path.read_text()
    w.util_file.write_text("0.1")                    # an earlier test left the subscription share at 90%
    with sqlite3.connect(w.base / "a" / "data" / "receiver.sqlite") as db:
        db.execute("DELETE FROM usage")
    day = math.ceil(_screen(w, "GET", "/api/overview")[1]["usage"]["day_usd"] * 10000) / 10000 + 0.0001
    try:
        # room for one run's cap (0.5) and a bit: the second run waits for the first instead of being refused
        _restart_with(w, cfg_path, original.replace("monthly_usd = 5\n", f"monthly_usd = 5\ndaily_usd = {day + 0.8:.4f}\n", 1))
        first = send(w, "b", "quick", "잠깐 첫째")["id"]
        w.wait_state("b", first, ("TASK_STATE_WORKING",))
        second = send(w, "b", "quick", "둘째도")["id"]
        t = w.wait_state("b", second, ("TASK_STATE_COMPLETED", "TASK_STATE_REJECTED"), timeout=40)
        assert t["state"] == "TASK_STATE_COMPLETED", t["status_text"]
        assert w.wait_state("b", first, ("TASK_STATE_COMPLETED",))["state"] == "TASK_STATE_COMPLETED"
        # less left today than one run's cap: it runs with what is left, not refused
        _restart_with(w, cfg_path, original.replace("monthly_usd = 5\n", f"monthly_usd = 5\ndaily_usd = {day + 0.3:.4f}\n", 1))
        t = w.wait_state("b", send(w, "b", "quick", "남은 만큼")["id"], ("TASK_STATE_COMPLETED", "TASK_STATE_REJECTED"))
        assert t["state"] == "TASK_STATE_COMPLETED", t["status_text"]
        argv = w.calls()[-1]["argv"]
        assert 0.25 < float(argv[argv.index("--max-budget-usd") + 1]) < 0.3
    finally:
        _restart_with(w, cfg_path, original)


def test_old_claude_code_locks_claude_skills_at_start(w):
    """Claude Code without --restricted would fail every run: its skills are not offered, and the reason is shown."""
    os.environ["FAKE_CLAUDE_VERSION"] = "2.1.100 (Claude Code)"
    try:
        w.stop("daemon")
        w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")
        start = json.loads((w.base / "daemon_start.json").read_text())
        assert "2.1.248" in " ".join(start["problems"]["ask"]) and "ask" not in start["skills"]
        assert "llm" in start["skills"]                       # other handlers are not affected
        st, o = _screen(w, "GET", "/api/overview")
        assert "2.1.248" in " ".join(o["problems"]["ask"])
    finally:
        del os.environ["FAKE_CLAUDE_VERSION"]
        w.stop("daemon")
        w.start("daemon", "a", "serve", "--screen-port", str(w.screen_port), ready="receiver")


def test_rotated_key_cuts_old_connection(w):
    """A member's key replaced on the host (e.g. it leaked): the connection made with the old key is cut at once."""
    import asyncssh as A
    new = A.generate_private_key("ssh-ed25519").export_public_key().decode().strip()
    async def hold(conn):
        w.cli("host", "host", "add-member", "c", "--pubkey", new, "--port", str(w.port))
        await asyncio.sleep(3)
        try:
            await conn.open_connection("relay", 0)
            return "still open"
        except (asyncssh.Error, OSError):
            return "cut"
    try:
        assert _raw(w, "c", hold) == "cut"
    finally:
        w.cli("host", "host", "add-member", "c", "--pubkey", w.pub_c, "--port", str(w.port))
    assert w.cli("c", "agents") is not None          # the registered key works again


def test_second_serve_with_the_same_name_is_refused(w):
    """Another PC (or a forgotten CLAUDE_RELAY_DATA) serving the same name would split requests and redo running ones."""
    other = w.base / "a_elsewhere"
    (other / "receivers").mkdir(parents=True)
    shutil.copy(w.base / "a" / "data" / "client.json", other / "client.json")
    shutil.copy(w.base / "a" / "data" / "receivers" / "a.toml", other / "receivers" / "a.toml")
    r = subprocess.run([PY, "-m", "claude_relay", "serve", "--no-screen"], env={**w.env("a"), "CLAUDE_RELAY_DATA": str(other)},
                       capture_output=True, text=True, timeout=60, cwd=w.base / "a")
    assert r.returncode != 0 and "이미 붙어 있음" in r.stdout + r.stderr, (r.stdout[-400:], r.stderr[-400:])
    t = w.wait_state("b", send(w, "b", "quick", "두 번째 serve 뒤에도")["id"], ("TASK_STATE_COMPLETED",))
    assert t["result_text"] == "답: 두 번째 serve 뒤에도"


def test_remove_member_cuts_access(w):
    t = send(w, "c", "quick", "느리게 — 보낸 사람이 빠짐")
    w.wait_state("c", t["id"], ("TASK_STATE_WORKING",))

    async def hold(conn):
        w.cli("host", "host", "remove-member", "c")
        await asyncio.sleep(3)
        try:
            await conn.open_connection("relay", 0)
            return "still open"
        except (asyncssh.Error, OSError):
            return "cut"
    assert _raw(w, "c", hold) == "cut"
    r = w.cli("c", "agents", ok=False)
    assert r["rc"] != 0
    # what c left behind does not go on: canceled at the relay, and the receiver stops the run
    db = sqlite3.connect(w.base / "host" / "data" / "host" / "relay.sqlite")
    st = db.execute("SELECT state, status_text FROM tasks WHERE id=?", (t["id"],)).fetchone()
    db.close()
    assert st[0] == "TASK_STATE_CANCELED" and "모임에서 빠짐" in st[1], st
    end = time.time() + 20
    while item(w, t["id"])["state"] != "canceled" and time.time() < end:
        time.sleep(0.3)
    assert item(w, t["id"])["state"] == "canceled", item(w, t["id"])
