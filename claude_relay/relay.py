"""The relay: task inbox between members. Runs inside the host process with no TCP port — the SSH layer calls it
in-process and sets ``X-Relay-Member`` from the key that authenticated (any such header sent by the client is dropped).

State: one SQLite file. Task states use A2A names (TASK_STATE_*).
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import policy
from .db import DB

SUBMITTED, WORKING, INPUT_REQUIRED = "TASK_STATE_SUBMITTED", "TASK_STATE_WORKING", "TASK_STATE_INPUT_REQUIRED"
COMPLETED, FAILED, CANCELED, REJECTED = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED",
                                         "TASK_STATE_REJECTED")
TERMINAL = (COMPLETED, FAILED, CANCELED, REJECTED)
_TERM_SQL = ",".join("?" * len(TERMINAL))
ONLINE_SECONDS = float(os.environ.get("CLAUDE_RELAY_ONLINE_SECONDS", 15))  # gap allowed between two polls
IDENTITY_HEADER = "x-relay-member"
SEND_PER_MINUTE = 60          # /send calls per member per minute, refused ones included
MAX_META_BYTES = 16 * 1024
MAX_STATUS_CHARS = 2000         # a status line (reasons, notes); the receiver cuts longer ones before sending
NAME = f"^{policy.MEMBER_NAME}$"

SCHEMA = """
CREATE TABLE IF NOT EXISTS receivers (name TEXT PRIMARY KEY, card TEXT NOT NULL, last_poll REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, sender TEXT NOT NULL, receiver TEXT NOT NULL, skill TEXT NOT NULL, context_id TEXT NOT NULL,
  text TEXT NOT NULL, origin TEXT NOT NULL, hop INTEGER NOT NULL, client_ref TEXT,
  state TEXT NOT NULL, status_text TEXT DEFAULT '', result_text TEXT DEFAULT '', meta TEXT DEFAULT '{}',
  delivered INTEGER DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  UNIQUE(sender, client_ref));
CREATE INDEX IF NOT EXISTS tasks_inbox ON tasks(receiver, state, delivered);
CREATE INDEX IF NOT EXISTS tasks_sender ON tasks(sender, receiver, skill, created_at);
CREATE INDEX IF NOT EXISTS tasks_receiver ON tasks(receiver, created_at);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, member TEXT, detail TEXT);
"""


class Store:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.db = DB(path)          # a connection per thread (endpoints run in a thread pool)
        self.db.executescript(SCHEMA)
        self.clock = clock

    def audit(self, kind: str, member: Optional[str], **detail) -> None:
        self.db.execute("INSERT INTO audit(at,kind,member,detail) VALUES(?,?,?,?)",
                        (self.clock(), kind, member, json.dumps(detail, ensure_ascii=False)[:2000]))

    def drop_absent(self, members: set) -> dict:
        """After a member is removed: their card goes, requests waiting on them are refused and their own unfinished
        requests are canceled — nothing piles up under the name, and a newcomer given the name gets none of it."""
        keep = json.dumps(sorted(members))
        now = self.clock()
        gone = self.db.execute("DELETE FROM receivers WHERE name NOT IN (SELECT value FROM json_each(?))", (keep,)).rowcount
        refused = self.db.execute(
            f"UPDATE tasks SET state=?, status_text=?, updated_at=? WHERE receiver NOT IN (SELECT value FROM json_each(?)) "
            f"AND state NOT IN ({_TERM_SQL})", (REJECTED, "받는 쪽이 모임에서 빠짐", now, keep, *TERMINAL)).rowcount
        canceled = self.db.execute(
            f"UPDATE tasks SET state=?, status_text=?, updated_at=? WHERE sender NOT IN (SELECT value FROM json_each(?)) "
            f"AND state NOT IN ({_TERM_SQL})", (CANCELED, "보낸 사람이 모임에서 빠짐", now, keep, *TERMINAL)).rowcount
        if gone or refused or canceled:
            self.audit("drop_absent", None, cards=gone, refused=refused, canceled=canceled)
        return {"cards": gone, "refused": refused, "canceled": canceled}

    def task(self, tid: str) -> Optional[dict]:
        r = self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        return _row(r) if r else None

    def sent_today(self, sender: str, receiver: str, skill: str) -> int:
        start = datetime.fromtimestamp(self.clock()).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.db.execute("SELECT COUNT(*) FROM tasks WHERE sender=? AND receiver=? AND skill=? AND created_at>=? "
                               "AND state!=?", (sender, receiver, skill, start, REJECTED)).fetchone()[0]


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["meta"] = json.loads(d["meta"] or "{}")
    d.pop("delivered", None)
    return d


class SendIn(BaseModel):
    # every field bounded: anyone in the group can send, and refused requests are stored too
    receiver: str = Field(pattern=NAME)
    skill: str = Field(pattern=f"^{policy.SKILL_ID}$")     # the receiver's rule for skill ids, not the member-name rule
    text: str = Field(max_length=policy.MAX_TEXT_BYTES)    # the byte limit is checked again (a refusal, kept short)
    context_id: Optional[str] = Field(None, max_length=100)
    origin: str = Field("automated", max_length=20)
    hop: int = Field(0, ge=0, le=100)
    client_ref: Optional[str] = Field(None, max_length=100)


class CardIn(BaseModel):
    skills: list[dict]


class UpdateIn(BaseModel):
    state: str = Field(max_length=40)
    status_text: str = Field("", max_length=MAX_STATUS_CHARS)
    result_text: Optional[str] = None
    meta: dict = {}


class WaitIn(BaseModel):
    timeout: float = 25
    instance: str = Field("", max_length=64)     # which serve process (one per name)


class InstanceIn(BaseModel):
    instance: str = Field("", max_length=64)


def create_app(data_dir: Path, *, clock: Callable[[], float] = time.time) -> FastAPI:
    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(data_dir / "relay.sqlite", clock)
    app = FastAPI(title="claude_relay relay")
    app.state.store = store
    wakeups: dict[str, asyncio.Event] = {}
    recent_sends: dict[str, list[float]] = {}
    waiting: dict[str, int] = {}          # receivers with a long-poll open right now
    inflight: dict[str, dict[str, int]] = {}   # receiver -> serve instance -> long-polls open

    def claim(who: str, inst: str) -> None:
        """One serve per name: a second one (another PC, another data folder) would split the requests between them
        and, on its redeliver, run again what the first is running. A long-poll lasts at most 30 s, so a serve that
        died without closing its connection stops counting by then."""
        if inst and any(n > 0 for i, n in inflight.get(who, {}).items() if i != inst):
            raise HTTPException(409, "같은 이름의 받는 쪽(serve)이 이미 붙어 있음 — 다른 PC나 다른 데이터 폴더에서 켠 serve를 끈다 "
                                     "(방금 끈 serve면 30초쯤 뒤 다시)")

    loop_box: list[asyncio.AbstractEventLoop] = []   # the server's loop, known once a long-poll has run on it

    def wake(receiver: str) -> None:
        """Called from sync endpoints, which run in a worker thread: an asyncio.Event is set on its own loop."""
        ev = wakeups.setdefault(receiver, asyncio.Event())
        if loop_box:
            loop_box[0].call_soon_threadsafe(ev.set)
        else:                 # no long-poll has ever waited, so nothing waits on the event yet
            ev.set()

    def me(request: Request) -> str:
        m = request.headers.get(IDENTITY_HEADER)
        if not m:
            raise HTTPException(401, "신원 없음 — 앱 SSH로만 접근")
        return m

    def card_of(name: str) -> Optional[dict]:
        r = store.db.execute("SELECT card FROM receivers WHERE name=?", (name,)).fetchone()
        return json.loads(r[0]) if r else None

    def online(name: str) -> bool:
        if waiting.get(name):
            return True
        r = store.db.execute("SELECT last_poll FROM receivers WHERE name=?", (name,)).fetchone()
        return bool(r) and clock() - r[0] < ONLINE_SECONDS

    @app.get("/whoami")
    def whoami(request: Request) -> dict:
        return {"member": me(request)}

    # ---- sender side -------------------------------------------------------------------------------------------
    @app.get("/agents")
    def agents(request: Request) -> list[dict]:
        who = me(request)
        out = []
        for r in store.db.execute("SELECT name, card FROM receivers ORDER BY name"):
            card = json.loads(r["card"])
            # what a sender needs: subscription skills take only --origin human, and auto_open=false means
            # a new conversation waits for the receiver to allow it
            skills = [{"id": s["id"], "desc": s.get("desc", ""), "handler": s.get("handler"), "auth": s.get("auth"),
                       "auto_open": bool(s.get("auto_open")),
                       "when_offline": s.get("when_offline", policy.SKILL_DEFAULTS["when_offline"])}
                      for s in card.get("skills", []) if who in s.get("allow", [])]
            out.append({"name": r["name"], "online": online(r["name"]), "skills": skills})
        return out

    @app.post("/send")
    def send(body: SendIn, request: Request) -> dict:
        who = me(request)
        now = clock()
        sent = [t for t in recent_sends.get(who, []) if now - t < 60]
        if len(sent) >= SEND_PER_MINUTE:
            raise HTTPException(429, f"보내기는 1분에 {SEND_PER_MINUTE}번까지")
        recent_sends[who] = sent + [now]
        if body.receiver == who:
            raise HTTPException(422, "자기 자신에게는 보내지 않는다")
        if body.client_ref:
            r = store.db.execute("SELECT id FROM tasks WHERE sender=? AND client_ref=?", (who, body.client_ref)).fetchone()
            if r:
                return {**store.task(r[0]), "duplicate": True}
        card = card_of(body.receiver)
        skill = next((s for s in (card or {}).get("skills", []) if s["id"] == body.skill), None)
        if card is None:
            d = policy.Decision(False, "no_such_receiver",
                                f"{body.receiver}는 받는 쪽으로 등록된 적 없음 — 이름은 `claude-relay agents`로 확인")
        else:
            d = policy.check_request(skill, who, text=body.text, origin=body.origin, hop=body.hop,
                                     sent_today=store.sent_today(who, body.receiver, body.skill))
        if d.ok and not online(body.receiver) and skill.get("when_offline", policy.SKILL_DEFAULTS["when_offline"]) == "reject":
            d = policy.Decision(False, "receiver_offline", "받는 쪽이 꺼져 있고, 꺼져 있을 때 온 요청은 받지 않도록 설정됨")
        now = clock()
        tid = uuid.uuid4().hex[:12]
        ctx = body.context_id or uuid.uuid4().hex[:12]
        # a mistyped --context would quietly become a new permission request on the receiver's screen
        new_ctx = bool(body.context_id) and not store.db.execute(
            "SELECT 1 FROM tasks WHERE sender=? AND receiver=? AND skill=? AND context_id=? LIMIT 1",
            (who, body.receiver, body.skill, ctx)).fetchone()   # the receiver keys a permission by (sender, skill, context)
        state = SUBMITTED if d.ok else REJECTED
        store.db.execute(
            "INSERT INTO tasks(id,sender,receiver,skill,context_id,text,origin,hop,client_ref,state,status_text,meta,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            # a refused request keeps only its start: anyone can be refused, so refusals must not fill the host's disk
            (tid, who, body.receiver, body.skill, ctx, body.text if d.ok else body.text[:2000], body.origin, body.hop, body.client_ref, state,
             "" if d.ok else d.reason, json.dumps({"reject_code": d.code} if not d.ok else {}), now, now))
        store.audit("send" if d.ok else "send_rejected", who, task=tid, receiver=body.receiver, skill=body.skill,
                    code=d.code)
        if d.ok:
            wake(body.receiver)
        out = store.task(tid)
        notes = []
        if d.ok and new_ctx:
            notes.append(f"이 context_id로 {body.receiver}에게 보낸 적 없음 — 이어 가기가 아니라 새 대화로 시작됨 (잘못 적었으면 cancel)")
        if d.ok and not online(body.receiver):
            notes.append("받는 쪽이 지금 꺼져 있음 — 켜지면 처리")
        if notes:
            out["note"] = " / ".join(notes)
        return out

    @app.get("/tasks")
    def tasks(request: Request, role: str = "sent", limit: int = 50) -> list[dict]:
        who = me(request)
        col = "sender" if role == "sent" else "receiver"
        rows = store.db.execute(f"SELECT * FROM tasks WHERE {col}=? ORDER BY created_at DESC LIMIT ?",
                                (who, max(1, min(limit, 500))))
        return [_row(r) for r in rows]

    def visible(tid: str, who: str) -> dict:
        t = store.task(tid)
        if not t or who not in (t["sender"], t["receiver"]):
            raise HTTPException(404, "없는 작업")
        return t

    @app.get("/tasks/{tid}")
    def get_task(tid: str, request: Request) -> dict:
        return visible(tid, me(request))

    @app.post("/tasks/{tid}/cancel")
    def cancel(tid: str, request: Request) -> dict:
        who = me(request)
        t = visible(tid, who)
        if t["state"] in TERMINAL:
            raise HTTPException(409, f"이미 끝난 작업 ({t['state']})")
        # conditional: a daemon update landing between the read above and this write must not undo the cancel (or be undone)
        if store.db.execute(f"UPDATE tasks SET state=?, status_text=?, updated_at=? WHERE id=? AND state NOT IN ({_TERM_SQL})",
                            (CANCELED, f"{who}가 취소", clock(), tid, *TERMINAL)).rowcount != 1:
            raise HTTPException(409, f"이미 끝난 작업 ({store.task(tid)['state']})")
        store.audit("cancel", who, task=tid)
        return store.task(tid)

    # ---- receiver daemon side ----------------------------------------------------------------------------------
    @app.put("/receiver/card")
    def put_card(body: CardIn, request: Request) -> dict:
        who = me(request)
        why = policy.check_card(body.skills, who)
        if why:
            raise HTTPException(422, why)
        store.db.execute("INSERT INTO receivers(name,card,last_poll) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET "
                         "card=excluded.card, last_poll=excluded.last_poll",
                         (who, json.dumps({"skills": body.skills}, ensure_ascii=False), clock()))
        store.audit("card", who, skills=[s.get("id") for s in body.skills])
        return {"ok": True, "skills": len(body.skills)}

    @app.post("/inbox/redeliver")
    def redeliver(request: Request, body: Optional[InstanceIn] = None) -> dict:
        """Daemon restarted: hand back everything not finished (the daemon dedups by task id)."""
        who = me(request)
        claim(who, body.instance if body else "")
        n = store.db.execute("UPDATE tasks SET delivered=0 WHERE receiver=? AND state NOT IN (?,?,?,?)",
                             (who, *TERMINAL)).rowcount
        return {"redelivered": n}

    @app.post("/inbox/wait")
    async def inbox_wait(body: WaitIn, request: Request) -> dict:
        who = me(request)
        deadline = clock() + max(0.0, min(body.timeout, 30.0))
        if not loop_box:
            loop_box.append(asyncio.get_running_loop())
        claim(who, body.instance)
        ev = wakeups.setdefault(who, asyncio.Event())
        waiting[who] = waiting.get(who, 0) + 1
        mine = inflight.setdefault(who, {})
        mine[body.instance] = mine.get(body.instance, 0) + 1
        try:
            return await _wait_loop(who, deadline, ev)
        finally:              # also on cancel: the SSH layer cancels the call when the daemon's channel closes
            mine[body.instance] -= 1
            if mine[body.instance] <= 0:
                del mine[body.instance]
            waiting[who] -= 1
            store.db.execute("UPDATE receivers SET last_poll=? WHERE name=?", (clock(), who))

    async def _wait_loop(who: str, deadline: float, ev: asyncio.Event) -> dict:
        while True:
            store.db.execute("UPDATE receivers SET last_poll=? WHERE name=?", (clock(), who))
            r = store.db.execute("SELECT id FROM tasks WHERE receiver=? AND delivered=0 AND state NOT IN (?,?,?,?) "
                                 "ORDER BY created_at LIMIT 1", (who, *TERMINAL)).fetchone()
            if r:
                store.db.execute("UPDATE tasks SET delivered=1 WHERE id=?", (r[0],))
                return {"task": store.task(r[0])}
            left = deadline - clock()
            if left <= 0:
                return {"task": None}
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), timeout=min(left, 5.0))
            except asyncio.TimeoutError:
                pass

    @app.post("/tasks/{tid}/update")
    def update(tid: str, body: UpdateIn, request: Request) -> dict:
        who = me(request)
        t = store.task(tid)
        if not t or t["receiver"] != who:
            raise HTTPException(404, "없는 작업")
        if t["state"] in TERMINAL:
            raise HTTPException(409, f"이미 끝난 작업 ({t['state']})")
        if body.state not in (WORKING, INPUT_REQUIRED, COMPLETED, FAILED, REJECTED):
            raise HTTPException(422, "바꿀 수 없는 상태")
        meta = {**t["meta"], **body.meta}
        if len(json.dumps(meta, ensure_ascii=False).encode()) > MAX_META_BYTES:
            raise HTTPException(413, "meta가 너무 큼")
        if store.db.execute(f"UPDATE tasks SET state=?, status_text=?, result_text=COALESCE(?, result_text), meta=?, "
                            f"updated_at=? WHERE id=? AND state NOT IN ({_TERM_SQL})",
                            (body.state, body.status_text, body.result_text, json.dumps(meta, ensure_ascii=False),
                             clock(), tid, *TERMINAL)).rowcount != 1:
            raise HTTPException(409, f"이미 끝난 작업 ({store.task(tid)['state']})")
        store.audit("update", who, task=tid, state=body.state)
        return store.task(tid)

    return app
