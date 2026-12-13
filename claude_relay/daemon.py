"""Receiver daemon (``serve``) and the receiver's own records.

The receiver's service (``ReceiverStore``) is the single owner of its state — contracts (approved sessions), Claude
sessions, work items, usage. The daemon loop and the approval commands (CLI and the 127.0.0.1 screen) call
the same functions.

Flow per incoming task: second policy check → contract for (requester, skill, context):
  new → pending (held until the receiver approves) unless the skill has ``auto_open``
  open → queued → run one at a time per contract → result back to the relay
  rejected/closed → rejected with a reason
Who sent what is kept here (and on the relay) — the prompt itself carries only the session scope and the text.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import tomllib
import uuid

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import handlers as H
from . import paths, policy
from .db import DB
from .relay import COMPLETED, FAILED, INPUT_REQUIRED, MAX_STATUS_CHARS, REJECTED, TERMINAL, WORKING, CANCELED
from .sshclient import CONN_ERRORS, Client, RelayError

log = logging.getLogger("claude_relay.daemon")
CONTINUE_WITHIN = 2 * 3600     # DESIGN 16: continue the same Claude session if the last turn was within 2 hours
MAX_TURNS = 20
DEFAULT_DAILY_USD = 20.0      # whole relay, per local day
DEFAULT_SESSION_DAYS = 7
DEFAULT_MAX_PARALLEL = 2       # claude/LLM runs at once on this machine, all contracts together
UNKNOWN_HOLD = 30 * 60         # usage could not be read: hold subscription runs this long, then let one try again
MAX_RESULT_CHARS = 100_000     # an answer longer than this is cut (the relay takes 1 MB, Korean is 6 bytes escaped)
DEFAULT_SUBSCRIPTION_MAX_PCT = 50.0
RETRY_AFTER = 10               # seconds before a result the relay did not take is sent again
HELD_SWEEP_S = 10              # how often requests still waiting for approval are checked for a cancel by the sender

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
  id TEXT PRIMARY KEY, requester TEXT NOT NULL, skill TEXT NOT NULL, context_id TEXT NOT NULL,
  state TEXT NOT NULL, budget_usd REAL NOT NULL, spent_usd REAL DEFAULT 0, expires_at REAL,
  created_at REAL NOT NULL, decided_at REAL, note TEXT DEFAULT '', first_text TEXT DEFAULT '',
  UNIQUE(requester, skill, context_id));
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, contract_id TEXT NOT NULL, turns INTEGER DEFAULT 0, started_at REAL NOT NULL,
  last_at REAL, ended INTEGER DEFAULT 0, end_reason TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS items (
  task_id TEXT PRIMARY KEY, contract_id TEXT, requester TEXT NOT NULL, skill TEXT NOT NULL, context_id TEXT,
  text TEXT NOT NULL, origin TEXT, hop INTEGER, state TEXT NOT NULL, outcome TEXT DEFAULT '', result TEXT DEFAULT '',
  cost_usd REAL DEFAULT 0, session_id TEXT DEFAULT '', created_at REAL NOT NULL, finished_at REAL, note TEXT DEFAULT '',
  posted INTEGER DEFAULT 0, run_cap REAL);
CREATE INDEX IF NOT EXISTS items_contract ON items(contract_id, state);
CREATE INDEX IF NOT EXISTS items_state ON items(state, posted);
CREATE INDEX IF NOT EXISTS contracts_state ON contracts(state);
CREATE TABLE IF NOT EXISTS usage (window TEXT PRIMARY KEY, utilization REAL NOT NULL, resets_at REAL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS status (key TEXT PRIMARY KEY, value TEXT NOT NULL, at REAL NOT NULL);
"""
FINAL_ITEM = ("done", "failed", "canceled", "rejected")


def config_path(me: str) -> Path:
    return paths.data_dir() / "receivers" / f"{me}.toml"


def load_config(me: str) -> dict:
    p = config_path(me)
    if not p.exists():
        raise SystemExit(f"받는 쪽 설정 없음: {p} — 제공할 일(skills)을 먼저 정한다 (README '받는 쪽 설정 예')")
    try:
        cfg = tomllib.loads(p.read_text())
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"받는 쪽 설정 문법 오류: {p} — {e}")
    bad = policy.check_limits(cfg.get("limits", {}))
    if bad:
        raise SystemExit(f"받는 쪽 설정 [limits] 값 오류: {p} — {'; '.join(bad)}")
    return cfg


def card_entry(sid: str, s: dict) -> dict:
    """What the relay shows senders and checks requests against (`s` already has its defaults)."""
    keep = ("desc", "handler", "allow", "daily_limit", "when_offline", "max_hop", "auth", "auto_open")
    return {"id": sid, **{k: s[k] for k in keep if k in s}}


def sort_skills(me: str, cfg: dict) -> tuple[dict, dict]:
    """Skills from the receiver config -> (offered, {name: problems}). The daemon offers only the first;
    the screen shows the second so a mistake in the config is visible, not just missing."""
    ok, problems = {}, {}
    skills = cfg.get("skills") or {}
    if not isinstance(skills, dict):
        return {}, {"skills": ["[skills.<이름>] 표 형식이어야 함"]}
    for table in sorted(set(cfg) - {"skills", "limits", "_error", "_changed"}):
        problems[table] = ["모르는 표 — 쓸 수 있는 것은 [skills.<이름>]과 [limits]"]
    limits = cfg.get("limits", {})
    bad = policy.check_limits(limits)
    if not bad:
        bad = policy.unknown_keys(limits, policy.LIMIT_KEYS, policy.SKILL_KEYS, "[skills.<이름>]")
        bad += ["(이 값들은 쓰이지 않고 기본값이 적용됨)"] if bad else []
    if bad:
        problems["limits"] = bad
    for sid, s in skills.items():
        if not isinstance(s, dict):
            problems[sid] = ["표 형식이어야 함"]
            continue
        s = policy.with_defaults(s)
        errs = policy.validate_skill(sid, s, protect=[paths.data_dir(), paths.secrets_dir()])
        why = "" if errs else policy.check_card([card_entry(sid, s)], me)   # what the relay would refuse to publish
        if not errs and not why and s["handler"] == "claude":
            why = H.claude_problem()
            if not why and s["auth"] == "api_key" and not H.api_key_file().exists():
                why = "API 키 없음 — 터미널에서 `claude-relay setup-key` (숨김 입력) 후 serve를 다시 켠다"
        if errs or why:
            problems[sid] = errs or [why]
        else:
            ok[sid] = s
    return ok, problems


def usage_unknown(u: dict, now: float) -> bool:
    """The last subscription run reported no usage: hold subscription runs, for UNKNOWN_HOLD, then let one try."""
    k = u.get("unknown")
    return bool(k) and now - k["at"] < UNKNOWN_HOLD and all(k["at"] >= w["at"] for n, w in u.items() if n != "unknown")


class ReceiverStore:
    """The receiver's service functions. Safe to open from several processes (SQLite WAL)."""

    def __init__(self, path: Optional[Path] = None, clock: Callable[[], float] = time.time):
        path = path or paths.data_dir() / "receiver.sqlite"
        self.db = DB(path)          # a connection per thread (the screen's endpoints run in a thread pool)
        self.db.executescript(SCHEMA)
        if "run_cap" not in {r["name"] for r in self.db.execute("PRAGMA table_info(items)")}:   # data from 0.1 before it
            self.db.execute("ALTER TABLE items ADD COLUMN run_cap REAL")
        self.clock = clock

    # -- reads
    def item(self, tid: str) -> Optional[dict]:
        r = self.db.execute("SELECT * FROM items WHERE task_id=?", (tid,)).fetchone()
        return dict(r) if r else None

    def contract(self, cid: str) -> Optional[dict]:
        r = self.db.execute("SELECT * FROM contracts WHERE id=?", (cid,)).fetchone()
        return dict(r) if r else None

    def contracts(self, state: Optional[str] = None) -> list[dict]:
        q, a = "SELECT * FROM contracts", ()
        if state:
            q, a = q + " WHERE state=?", (state,)
        return [dict(r) for r in self.db.execute(q + " ORDER BY created_at DESC", a)]

    def items_of(self, cid: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM items WHERE contract_id=? ORDER BY created_at", (cid,))]

    def sent_today(self, requester: str, skill: str) -> int:
        start = datetime.fromtimestamp(self.clock()).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.db.execute("SELECT COUNT(*) FROM items WHERE requester=? AND skill=? AND created_at>=? AND "
                               "state!='rejected'", (requester, skill, start)).fetchone()[0]

    def day_cost(self) -> float:
        """Everything the relay spent since local midnight (subscription runs at their API-equivalent cost)."""
        start = datetime.fromtimestamp(self.clock()).replace(hour=0, minute=0, second=0, microsecond=0)
        return self.db.execute("SELECT COALESCE(SUM(cost_usd),0) FROM items WHERE finished_at>=?",
                               (start.timestamp(),)).fetchone()[0]

    def month_cost(self) -> float:
        start = datetime.fromtimestamp(self.clock()).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return self.db.execute("SELECT COALESCE(SUM(cost_usd),0) FROM items WHERE finished_at>=?",
                               (start.timestamp(),)).fetchone()[0]

    # -- approvals (the CLI and the screen call these)
    @staticmethod
    def check_terms(budget_usd: Optional[float], days: Optional[float]) -> None:
        if budget_usd is not None and not 0 < budget_usd <= policy.MAX_BUDGET_USD:
            raise ValueError(f"예산은 0보다 크고 ${policy.MAX_BUDGET_USD:.0f} 이하")
        if days is not None and not 0 < days <= policy.MAX_DAYS:
            raise ValueError(f"기간은 0보다 크고 {policy.MAX_DAYS:.0f}일 이하")

    def approve(self, cid: str, *, budget_usd: Optional[float] = None, days: Optional[float] = None) -> dict:
        self.check_terms(budget_usd, days)
        c = self.contract(cid)
        if not c or c["state"] != "pending":
            raise ValueError(f"허용 기다리는 권한 요청이 아님: {cid}")
        now = self.clock()
        if self.db.execute("UPDATE contracts SET state='open', budget_usd=COALESCE(?, budget_usd), expires_at=?, "
                           "decided_at=? WHERE id=? AND state='pending'",
                           (budget_usd, now + (days or DEFAULT_SESSION_DAYS) * 86400, now, cid)).rowcount != 1:
            raise ValueError(f"허용 기다리는 권한 요청이 아님 (방금 다른 곳에서 정함): {cid}")
        self.db.execute("UPDATE items SET state='queued' WHERE contract_id=? AND state='held'", (cid,))
        return self.contract(cid)

    def adjust(self, cid: str, *, budget_usd: Optional[float] = None, days: Optional[float] = None) -> dict:
        """Change an open permission's total budget and/or set its end to `days` from now (top up or cut short)."""
        self.check_terms(budget_usd, days)
        c = self.contract(cid)
        if not c or c["state"] != "open":
            raise ValueError(f"허용 중인 권한이 아님: {cid}")
        if budget_usd is not None and budget_usd < c["spent_usd"]:
            raise ValueError(f"이미 쓴 ${c['spent_usd']:.2f}보다 작게 줄일 수 없음")
        self.db.execute("UPDATE contracts SET budget_usd=COALESCE(?, budget_usd), expires_at=COALESCE(?, expires_at) WHERE id=?",
                        (budget_usd, self.clock() + days * 86400 if days else None, cid))
        return self.contract(cid)

    def reject(self, cid: str, note: str = "") -> dict:
        c = self.contract(cid)
        if not c or c["state"] != "pending":
            raise ValueError(f"허용 기다리는 권한 요청이 아님: {cid}")
        with self.db.transaction():     # the scheduler must not see the refusal before the items carry its reason
            if self.db.execute("UPDATE contracts SET state='rejected', decided_at=?, note=? WHERE id=? AND state='pending'",
                               (self.clock(), note, cid)).rowcount != 1:
                raise ValueError(f"허용 기다리는 권한 요청이 아님 (방금 다른 곳에서 정함): {cid}")
            self.db.execute("UPDATE items SET state='rejected', note=? WHERE contract_id=? AND state='held'",
                            (note or "받는 쪽이 권한 요청을 거절", cid))
        return self.contract(cid)

    def close(self, cid: str, note: str = "") -> dict:
        c = self.contract(cid)
        if not c or c["state"] not in ("open", "pending"):
            raise ValueError(f"허용 중이거나 기다리는 권한이 아님: {cid}")
        self.end(cid, note or "받는 쪽이 닫음",
                 f"받는 쪽이 권한을 끊음: {note} — 새 권한 요청 필요" if note else "권한이 끊김 — 새 권한 요청 필요")
        return self.contract(cid)

    def end(self, cid: str, note: str, item_note: str, keep: str = "") -> None:
        """Close a permission and reject what still waits on it (except `keep`, the item being answered now)."""
        with self.db.transaction():
            self.db.execute("UPDATE contracts SET state='closed', note=? WHERE id=? AND state IN ('open','pending')", (note, cid))
            self.db.execute("UPDATE items SET state='rejected', note=? WHERE contract_id=? AND state IN ('held','queued') "
                            "AND task_id!=?", (item_note, cid, keep))

    # -- usage (subscription rate-limit share)
    def record_usage(self, window: str, utilization: float, resets_at: Optional[float]) -> None:
        if not isinstance(resets_at, (int, float)) or isinstance(resets_at, bool):
            resets_at = None        # an unexpected form is "unknown reset", never a value compared with the clock later
        self.db.execute("INSERT INTO usage(window,utilization,resets_at,at) VALUES(?,?,?,?) ON CONFLICT(window) DO "
                        "UPDATE SET utilization=excluded.utilization, resets_at=excluded.resets_at, at=excluded.at",
                        (window, utilization, resets_at, self.clock()))

    def usage(self) -> dict:
        return {r["window"]: dict(r) for r in self.db.execute("SELECT * FROM usage")}

    # -- daemon heartbeat (the screen may run in another process)
    def beat(self, state: str) -> None:
        self.db.execute("INSERT INTO status(key,value,at) VALUES('daemon',?,?) ON CONFLICT(key) DO UPDATE SET "
                        "value=excluded.value, at=excluded.at", (state, self.clock()))

    def remember_config(self, text: str) -> None:
        """The config text the running daemon loaded: the screen shows that, not a file edited since."""
        self.db.execute("INSERT INTO status(key,value,at) VALUES('config',?,?) ON CONFLICT(key) DO UPDATE SET "
                        "value=excluded.value, at=excluded.at", (text, self.clock()))

    def running_config(self) -> Optional[str]:
        r = self.db.execute("SELECT value FROM status WHERE key='config'").fetchone()
        return r["value"] if r else None

    def remember_offer(self, skills: Optional[dict], problems: Optional[dict] = None) -> None:
        """The skills the running daemon offers and why the others are locked, as decided when it started
        (a key set up since, or a folder made since, does not open a skill until serve restarts). None = not decided yet."""
        if skills is None:
            self.db.execute("DELETE FROM status WHERE key='offer'")
            return
        self.db.execute("INSERT INTO status(key,value,at) VALUES('offer',?,?) ON CONFLICT(key) DO UPDATE SET "
                        "value=excluded.value, at=excluded.at",
                        (json.dumps({"skills": skills, "problems": problems or {}}, ensure_ascii=False, default=str), self.clock()))

    def running_offer(self) -> Optional[tuple[dict, dict]]:
        r = self.db.execute("SELECT value FROM status WHERE key='offer'").fetchone()
        if not r:
            return None
        o = json.loads(r["value"])
        return o["skills"], o["problems"]

    def daemon_state(self, stale_after: float = 15.0) -> dict:
        r = self.db.execute("SELECT value, at FROM status WHERE key='daemon'").fetchone()
        if not r:
            return {"state": "off", "at": None}
        state = r["value"] if self.clock() - r["at"] <= stale_after else "off"
        return {"state": state, "at": r["at"]}


@dataclass
class Gate:
    """What the limits say about running one item now."""
    why: str = ""           # set: refuse it with this reason
    wait: bool = False      # runs still going hold the money it needs: leave it queued
    budget: float = 0.0     # most this run may spend (claude --max-budget-usd)


class Daemon:
    def __init__(self, me: str, cfg: dict, client, store: ReceiverStore,
                 handlers: Optional[dict[str, H.Handler]] = None, clock: Callable[[], float] = time.time,
                 cancel_poll: float = 2.0):
        self.me, self.cfg, self.client, self.store, self.clock = me, cfg, client, store, clock
        self.handlers = handlers or {"claude": H.ClaudeHandler(usage=store), "local_llm": H.LocalLLMHandler(),
                                     "a2a": H.A2AHandler()}
        self.skills: dict[str, dict] = {}
        self.problems: dict[str, list[str]] = {}
        self.busy: set[str] = set()          # contracts with a run in progress (kept across reconnects)
        self.cancel_poll = cancel_poll
        self.limits = cfg.get("limits", {})
        self.max_parallel = int(self.limits.get("max_parallel", DEFAULT_MAX_PARALLEL))
        self.retry_at: dict[str, float] = {}  # results the relay failed to take (5xx): not sent again before this
        self.current = ""                    # item being checked by gate (kept when its permission closes)
        self.skills, self.problems = sort_skills(me, cfg)
        store.remember_offer(self.skills, self.problems)
        self.instance = uuid.uuid4().hex     # this serve process, kept across reconnects (the relay allows one per name)     # the screen shows this, not a check made later
        if self.max_parallel < 1:
            raise SystemExit("[limits] max_parallel은 1 이상")

    def card(self) -> list[dict]:
        return [card_entry(sid, s) for sid, s in self.skills.items()]

    # -- relay calls ---------------------------------------------------------------------------------------------
    async def post(self, tid: str, state: str, status_text: str = "", result_text: Optional[str] = None,
                   meta: Optional[dict] = None) -> bool:
        try:
            leaked = policy.find_secrets(status_text)
            if leaked:      # failure texts quote stderr, a claude error or an agent's question: same rule as answers
                log.warning("status of %s held back: looks like %s", tid, leaked)
                status_text = f"상태 글에 비밀값처럼 보이는 것({', '.join(leaked)})이 있어 보내지 않음 — 받는 쪽에서 확인"
            if len(status_text) > MAX_STATUS_CHARS:
                status_text = status_text[:MAX_STATUS_CHARS - 1] + "…"
            await self.client.call("POST", f"/tasks/{tid}/update", {"state": state, "status_text": status_text,
                                                                     "result_text": result_text, "meta": meta or {}})
            return True
        except RelayError as e:
            if e.status == 409:   # already finished on the relay side (e.g. canceled by the sender)
                return False
            raise

    async def finish(self, tid: str, item_state: str, relay_state: str, status: str, result_text: Optional[str] = None,
                     meta: Optional[dict] = None, **cols) -> None:
        sets = ", ".join(f"{k}=?" for k in cols)
        self.store.db.execute(f"UPDATE items SET state=?, finished_at=?, note=?{', ' + sets if sets else ''} "
                              "WHERE task_id=?", (item_state, self.clock(), status, *cols.values(), tid))
        try:
            posted = await self.post(tid, relay_state, status, result_text, meta)
        except RelayError as e:      # a broken connection raises instead, and tick sends again
            if e.status >= 500:      # the relay broke, not the result: tick sends it again later
                log.warning("result of %s not taken by the relay, retrying: %s", tid, e)
                self.retry_at[tid] = self.clock() + RETRY_AFTER
                return
            log.warning("result of %s refused by the relay: %s", tid, e)
            note = f"중계가 결과를 받지 않음 ({e.status})"
            self.store.db.execute("UPDATE items SET note=?, posted=1 WHERE task_id=?", (note, tid))
            if relay_state != FAILED:
                try:
                    await self.post(tid, FAILED, note, None, {"outcome": "failed"})
                except RelayError:
                    pass
            return
        if not posted and item_state == "done":
            self.store.db.execute("UPDATE items SET note=? WHERE task_id=?", ("결과를 만들었지만 이미 취소된 작업", tid))
        self.store.db.execute("UPDATE items SET posted=1 WHERE task_id=?", (tid,))

    # -- incoming ------------------------------------------------------------------------------------------------
    async def incoming(self, t: dict) -> None:
        s = self.store
        it = s.item(t["id"])
        if it:                                   # redelivered (restart) — resend a result that never got through
            if it["state"] in FINAL_ITEM and not it["posted"]:
                await self.repost(it)
            return
        now = self.clock()
        s.db.execute("INSERT INTO items(task_id,requester,skill,context_id,text,origin,hop,state,created_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", (t["id"], t["sender"], t["skill"], t["context_id"], t["text"],
                                                   t["origin"], t["hop"], "new", now))
        skill = self.skills.get(t["skill"])
        card = next((c for c in self.card() if c["id"] == t["skill"]), None)
        d = policy.check_request(card, t["sender"], text=t["text"], origin=t["origin"], hop=t["hop"],
                                 sent_today=s.sent_today(t["sender"], t["skill"]) - 1)
        if not d.ok:
            return await self.finish(t["id"], "rejected", REJECTED, d.reason, meta={"reject_code": d.code})
        c = s.db.execute("SELECT * FROM contracts WHERE requester=? AND skill=? AND context_id=?",
                         (t["sender"], t["skill"], t["context_id"])).fetchone()
        if c is None:
            cid = uuid.uuid4().hex[:10]
            auto = bool(skill.get("auto_open"))
            s.db.execute("INSERT INTO contracts(id,requester,skill,context_id,state,budget_usd,expires_at,created_at,"
                         "decided_at,first_text) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (cid, t["sender"], t["skill"], t["context_id"], "open" if auto else "pending",
                          float(skill["session_budget_usd"]),
                          now + DEFAULT_SESSION_DAYS * 86400 if auto else None, now, now if auto else None,
                          t["text"][:500]))
            c = s.contract(cid)
        else:
            c = dict(c)
        s.db.execute("UPDATE items SET contract_id=? WHERE task_id=?", (c["id"], t["id"]))
        if c["state"] == "pending":
            s.db.execute("UPDATE items SET state='held' WHERE task_id=?", (t["id"],))
            await self.post(t["id"], INPUT_REQUIRED, f"{self.me} 허용 대기 (새 권한 요청)", meta={"contract": c["id"]})
        elif c["state"] == "open":
            s.db.execute("UPDATE items SET state='queued' WHERE task_id=?", (t["id"],))
        else:
            why = "권한 요청이 거절됨" if c["state"] == "rejected" else "권한이 끊김 — 새 권한 요청 필요 (새 context로)"
            if c.get("note"):          # the receiver's reason travels with every later request on this conversation too
                why += f" — 받는 쪽 사유: {c['note']}"
            await self.finish(t["id"], "rejected", REJECTED, why, meta={"contract": c["id"]})

    async def repost(self, it: dict) -> None:
        relay_state = {"done": COMPLETED, "failed": FAILED, "rejected": REJECTED}.get(it["state"])
        if relay_state:
            try:
                await self.post(it["task_id"], relay_state, it["note"], it["result"] or None,
                                {"outcome": it["outcome"], "session_id": it["session_id"], "cost_usd": it["cost_usd"]})
            except RelayError as e:
                if e.status >= 500:
                    log.warning("result of %s not taken by the relay, retrying: %s", it["task_id"], e)
                    self.retry_at[it["task_id"]] = self.clock() + RETRY_AFTER
                    return
                log.warning("result of %s refused by the relay: %s", it["task_id"], e)
        self.retry_at.pop(it["task_id"], None)
        self.store.db.execute("UPDATE items SET posted=1 WHERE task_id=?", (it["task_id"],))

    # -- scheduling ----------------------------------------------------------------------------------------------
    async def tick(self) -> None:
        """Push decisions made by approval commands to the relay, and start runnable items."""
        s = self.store
        for c in s.db.execute("SELECT id FROM contracts WHERE state='open' AND expires_at IS NOT NULL AND expires_at<?",
                              (self.clock(),)).fetchall():
            if c["id"] not in self.busy:     # past its end and idle: closed now, not at a next request that may never come
                s.end(c["id"], "기간 만료", "권한 기간이 끝남 — 새 권한 요청 필요")
        s.db.execute("UPDATE items SET state='queued' WHERE state='held' AND contract_id IN "
                     "(SELECT id FROM contracts WHERE state='open')")      # allowed while the request was arriving
        s.db.execute("UPDATE items SET state='rejected', note=COALESCE(NULLIF(note,''), ?) WHERE state IN ('held','queued') "
                     "AND contract_id IN (SELECT id FROM contracts WHERE state IN ('closed','rejected'))",
                     ("권한이 끊김 — 새 권한 요청 필요",))
        for it in s.db.execute("SELECT * FROM items WHERE state='rejected' AND posted=0 AND finished_at IS NULL").fetchall():
            await self.finish(it["task_id"], "rejected", REJECTED, it["note"] or "거절")   # rejected by an approval command
        now = self.clock()
        for it in s.db.execute("SELECT * FROM items WHERE state IN ('done','failed','rejected') AND posted=0 AND finished_at<?",
                               (now - RETRY_AFTER,)).fetchall():      # a result the relay did not take: send again
            if self.retry_at.get(it["task_id"], 0) <= now:
                await self.repost(dict(it))
        for it in s.db.execute("SELECT i.* FROM items i JOIN contracts c ON c.id=i.contract_id WHERE i.state='queued' "
                               "AND c.state='open' ORDER BY i.created_at").fetchall():
            if it["contract_id"] in self.busy:
                continue
            if len(self.busy) >= self.max_parallel:
                break
            self.busy.add(it["contract_id"])
            asyncio.get_running_loop().create_task(self._run_guarded(dict(it)))

    async def sweep_held(self) -> None:
        """A sender may cancel while the request still waits for approval; the relay does not tell us, so look.
        A permission request whose every waiting request was canceled is closed (it no longer asks anything)."""
        s = self.store
        for it in s.db.execute("SELECT task_id, contract_id FROM items WHERE state='held'").fetchall():
            try:
                t = await self.client.call("GET", f"/tasks/{it['task_id']}")
            except RelayError as e:
                if e.status != 404:
                    continue
                t = {"state": CANCELED}
            if t["state"] != CANCELED:
                continue
            s.db.execute("UPDATE items SET state='canceled', finished_at=?, posted=1, note='보낸 쪽이 취소' "
                         "WHERE task_id=? AND state='held'", (self.clock(), it["task_id"]))
            if not s.db.execute("SELECT 1 FROM items WHERE contract_id=? AND state='held'", (it["contract_id"],)).fetchone():
                s.db.execute("UPDATE contracts SET state='closed', note='허용 전에 보낸 쪽이 취소' WHERE id=? AND state='pending'",
                             (it["contract_id"],))

    async def _run_guarded(self, it: dict) -> None:
        try:
            await self.run_item(it)
        except CONN_ERRORS:     # only relay calls get here (handler errors become a failed outcome in run_item)
            log.warning("relay connection lost during %s — continued or sent after reconnecting", it["task_id"])
        except Exception:
            log.exception("run failed %s", it["task_id"])
            try:
                await self.finish(it["task_id"], "failed", FAILED, "받는 쪽 처리 중 오류")
            except (*CONN_ERRORS, RelayError):
                pass
        finally:
            self.busy.discard(it["contract_id"])

    def gate(self, skill: dict, c: dict) -> Gate:
        now = self.clock()
        if c["expires_at"] and now > c["expires_at"]:
            return Gate(self.close_for(c, "기간 만료", "권한 기간이 끝남 — 새 권한 요청 필요"))
        left = c["budget_usd"] - c["spent_usd"]
        if left <= 0:
            return Gate(self.close_for(c, "예산 소진", f"권한 예산 소진 (${c['spent_usd']:.2f} / ${c['budget_usd']:.2f}) — 새 권한 요청 필요"))
        own = self.cap(skill)
        budget = min(own, max(left, 0.01)) if own else 0.0
        # runs still going have not reported their cost yet: hold their caps so runs cannot overshoot together.
        # If only those held amounts are in the way, wait for them to finish instead of refusing.
        running = sum(r["run_cap"] if r["run_cap"] is not None else self.cap(self.skills.get(r["skill"], {}))
                      for r in self.store.db.execute("SELECT skill, run_cap FROM items WHERE state='running'"))
        monthly = self.limits.get("monthly_usd")          # opt-in (e.g. API-key money); the daily cap is the default guard
        daily = float(self.limits.get("daily_usd", DEFAULT_DAILY_USD))
        for limit, used, why in (
                (None if monthly is None else float(monthly), self.store.month_cost(),
                 f"받는 쪽 이번 달 한도 도달 (${float(monthly or 0):.2f})"),
                (daily, self.store.day_cost(), f"받는 쪽 오늘 한도 도달 (${daily:.2f}) — 자정에 풀림")):
            if limit is None:
                continue
            if used >= limit:                              # stops a burst eating a week's subscription share in one day
                return Gate(why)
            if own and running and used + running + budget > limit:
                return Gate(wait=True)
            if own:
                budget = min(budget, max(limit - used - running, 0.01))
        if skill["handler"] == "claude" and skill["auth"] == "subscription":
            cap = float(self.limits.get("subscription_max_pct", DEFAULT_SUBSCRIPTION_MAX_PCT))
            u = self.store.usage()
            if usage_unknown(u, now):
                return Gate("구독 사용률을 읽지 못함 — 안전을 위해 구독 자동 처리 멈춤")
            for win, w in u.items():
                # no reset time given: trust the reading for UNKNOWN_HOLD, then let a run refresh it (else it blocks forever)
                fresh = w["resets_at"] > now if w["resets_at"] else now - w["at"] < UNKNOWN_HOLD
                if win != "unknown" and fresh and w["utilization"] * 100 >= cap:
                    return Gate(f"구독 사용률 상한 도달 ({win} {w['utilization'] * 100:.0f}% ≥ {cap:.0f}%)")
        return Gate(budget=budget)

    @staticmethod
    def cap(skill: dict) -> float:
        """Most one run of this skill can cost (only claude runs cost money here)."""
        return float(skill["max_budget_usd"]) if skill and skill["handler"] == "claude" else 0.0

    def charge_lost(self, tid: str, cid: str, lost: float, why: str) -> None:
        """A claude run that was stopped (canceled, receiver restarted) reports no cost, yet the tokens it used are
        billed: count its cap — the most it could have spent — so caps cannot be dodged by canceling."""
        self.store.db.execute("UPDATE items SET cost_usd=?, finished_at=? WHERE task_id=?", (lost, self.clock(), tid))
        self.store.db.execute("UPDATE contracts SET spent_usd=spent_usd+? WHERE id=?", (lost, cid))
        log.info("%s: %s — counted $%.2f (its cap)", tid, why, lost)

    def close_for(self, c: dict, note: str, why: str) -> str:
        self.store.end(c["id"], note, why, keep=self.current)
        return why

    def pick_session(self, c: dict) -> tuple[str, bool]:
        s = self.store
        now = self.clock()
        r = s.db.execute("SELECT * FROM sessions WHERE contract_id=? AND ended=0 ORDER BY started_at DESC LIMIT 1",
                         (c["id"],)).fetchone()
        if r:
            reason = ("시간 경과" if r["last_at"] and now - r["last_at"] > CONTINUE_WITHIN
                      else "턴 수" if r["turns"] >= MAX_TURNS else "")
            if not reason and r["turns"] > 0:
                return r["id"], True
            if reason:
                s.db.execute("UPDATE sessions SET ended=1, end_reason=? WHERE id=?", (reason, r["id"]))
            elif r["turns"] == 0:   # created but never completed a turn: start clean
                s.db.execute("UPDATE sessions SET ended=1, end_reason='첫 턴 실패' WHERE id=?", (r["id"],))
        sid = str(uuid.uuid4())
        s.db.execute("INSERT INTO sessions(id,contract_id,started_at) VALUES(?,?,?)", (sid, c["id"], now))
        return sid, False

    async def run_item(self, it: dict) -> None:
        s = self.store
        tid = it["task_id"]
        try:
            t = await self.client.call("GET", f"/tasks/{tid}")
        except RelayError as e:
            if e.status != 404:
                raise
            t = {"state": CANCELED}
        if t["state"] in TERMINAL:
            s.db.execute("UPDATE items SET state='canceled', finished_at=?, posted=1 WHERE task_id=?", (self.clock(), tid))
            return
        c = s.contract(it["contract_id"])
        skill = self.skills.get(it["skill"])
        if skill is None:
            return await self.finish(tid, "rejected", REJECTED, "받는 쪽이 이 일을 닫음")
        if it["requester"] not in skill.get("allow", []):     # taken off the list after this permission was given
            s.end(c["id"], "받는 쪽이 허용 목록에서 뺌", "허용 목록에서 빠짐", keep=tid)
            return await self.finish(tid, "rejected", REJECTED, "받는 쪽이 이 일의 허용 목록에서 뺌")
        no = policy.subscription_refusal(skill, it["origin"])   # the skill may have moved to the subscription since
        if no:
            return await self.finish(tid, "rejected", REJECTED, no.reason)
        self.current = tid
        g = self.gate(skill, c)
        if g.why:
            return await self.finish(tid, "rejected", REJECTED, g.why, meta={"contract": c["id"]})
        if g.wait:                  # money held by runs still going: stays queued, the next tick looks again
            return
        sid, resume = self.pick_session(c)
        history = [(r["text"], r["result"]) for r in s.db.execute(
            "SELECT text,result FROM items WHERE session_id=? AND state='done' ORDER BY created_at", (sid,))]
        took = s.db.execute("UPDATE items SET state='running', session_id=?, run_cap=? WHERE task_id=? AND state='queued'",
                            (sid, g.budget, tid))
        if took.rowcount != 1:      # another daemon on this data folder took it first
            return
        try:
            started = await self.post(tid, WORKING, "처리 중")
        except CONN_ERRORS:         # nothing ran yet: back in line, tried again after reconnecting
            s.db.execute("UPDATE items SET state='queued' WHERE task_id=?", (tid,))
            raise
        if not started:
            s.db.execute("UPDATE items SET state='canceled', posted=1 WHERE task_id=?", (tid,))
            return
        handler = self.handlers[skill["handler"]]
        job = H.Job(tid, it["skill"], skill, it["text"], sid, resume, history,
                    max_budget_usd=g.budget)
        run = asyncio.ensure_future(handler.run(job))
        canceled = await self._watch_cancel(tid, run)
        if canceled:
            s.db.execute("UPDATE items SET state='canceled', finished_at=?, posted=1, note='보낸 쪽이 취소' WHERE task_id=?",
                         (self.clock(), tid))
            self.charge_lost(tid, c["id"], g.budget, "canceled while running")
            s.db.execute("UPDATE sessions SET ended=1, end_reason='취소' WHERE id=? AND turns=0", (sid,))
            return
        try:
            out: H.Outcome = run.result()
        except Exception as e:      # the handler itself broke (e.g. `claude` not found) — a failed run, not a lost connection
            log.exception("handler error %s", tid)
            out = H.Outcome("failed", policy.excerpt(f"처리기 오류: {type(e).__name__}: {e}", 300))
        if (skill["handler"] == "claude" and skill["auth"] == "subscription"
                and out.outcome != "failed"):   # a run that broke early says nothing about usage
            u = s.usage()
            if not any(k != "unknown" and w["at"] >= self.clock() - 600 for k, w in u.items()):
                s.record_usage("unknown", -1, None)
        s.db.execute("UPDATE contracts SET spent_usd=spent_usd+? WHERE id=?", (out.cost_usd, c["id"]))
        if out.outcome != "failed":
            s.db.execute("UPDATE sessions SET turns=turns+1, last_at=? WHERE id=?", (self.clock(), sid))
            if out.topic_shift:
                s.db.execute("UPDATE sessions SET ended=1, end_reason='새 주제' WHERE id=?", (sid,))
        meta = {"outcome": out.outcome, "session_id": out.session_id or sid, "cost_usd": round(out.cost_usd, 6),
                "handler": skill["handler"], "model": skill.get("model"), "contract": c["id"],
                "resumed": resume, "topic_shift": out.topic_shift}
        if out.detail.get("permission_denials"):
            meta["permission_denials"] = len(out.detail["permission_denials"])
        if len(out.text) > MAX_RESULT_CHARS:
            out.text = out.text[:MAX_RESULT_CHARS] + f"\n\n(받는 쪽에서 {MAX_RESULT_CHARS:,}자로 자름)"
        leaked = policy.find_secrets(out.text) if out.outcome != "failed" else []
        if leaked:       # an answer quoting a key from the work folder never leaves this machine
            log.warning("answer of %s held back: looks like %s", tid, leaked)
            out = H.Outcome("failed", f"답에 비밀값처럼 보이는 것({', '.join(leaked)})이 있어 보내지 않음 — 받는 쪽에서 확인",
                            out.cost_usd, out.session_id, detail=out.detail)
            meta["outcome"] = "failed"
        if out.outcome == "failed":
            await self.finish(tid, "failed", FAILED, policy.excerpt(out.text, 300), None, meta, outcome=out.outcome,
                              cost_usd=out.cost_usd)
        else:
            status = {"done": "완료", "scope_change_needed": "범위 밖 — 범위 변경이 필요", "refused": "거절"}[out.outcome]
            await self.finish(tid, "done", COMPLETED, status, out.text, meta, outcome=out.outcome, result=out.text,
                              cost_usd=out.cost_usd)

    async def _watch_cancel(self, tid: str, run: asyncio.Future) -> bool:
        while True:
            done, _ = await asyncio.wait({run}, timeout=self.cancel_poll)
            if done:
                return False
            try:
                t = await self.client.call("GET", f"/tasks/{tid}")
            except (*CONN_ERRORS, RelayError):    # keep the run going; after a reconnect self.client is the new one
                continue
            if t["state"] == CANCELED:
                run.cancel()
                try:
                    await run
                except asyncio.CancelledError:
                    pass
                return True

    # -- main loop -----------------------------------------------------------------------------------------------
    async def start(self) -> dict:
        s = self.store
        busy = sorted(self.busy)           # runs still going in this process (a reconnect, not a restart) stay
        for it in s.db.execute(f"SELECT * FROM items WHERE state='running' AND contract_id NOT IN ({','.join('?' * len(busy))})",
                               busy).fetchall():
            # cut off by a restart: not run again (it may have half-done its work, and what it used is billed)
            why = "받는 쪽이 처리 중에 다시 시작됨 — 다시 보내 주세요"
            s.db.execute("UPDATE items SET state='failed', note=?, outcome='failed', posted=0 WHERE task_id=?", (why, it["task_id"]))
            lost = it["run_cap"] if it["run_cap"] is not None else self.cap(self.skills.get(it["skill"], {}))
            self.charge_lost(it["task_id"], it["contract_id"], lost, "interrupted by a restart")
            for f in H.run_files(it["skill"], it["task_id"]):   # the dead process never reached its cleanup
                f.unlink(missing_ok=True)
        try:     # first: a second serve of this name stops here, before it touches the card
            r = await self.client.call("POST", "/inbox/redeliver", {"instance": self.instance})
        except RelayError as e:
            if e.status == 409:              # the same name is served elsewhere: stop instead of splitting the requests
                raise SystemExit(str(e.detail))
            raise
        await self.client.call("PUT", "/receiver/card", {"skills": self.card()})
        return {"receiver": self.me, "skills": list(self.skills), "problems": self.problems, **r}

    async def loop(self, stop: Optional[asyncio.Event] = None) -> None:
        stop = stop or asyncio.Event()

        async def sweeper():           # its own task: one relay call per waiting request must not hold up tick or the heartbeat
            while not stop.is_set():
                await asyncio.sleep(HELD_SWEEP_S)
                try:
                    await self.sweep_held()
                except CONN_ERRORS:
                    pass
                except Exception:
                    log.exception("sweep failed")

        async def ticker():
            last_beat = 0.0
            while not stop.is_set():
                try:
                    await self.tick()
                except CONN_ERRORS:
                    pass                       # the inbox call below notices and reconnects
                except Exception:
                    log.exception("tick failed")   # never let the ticker die quietly
                if time.monotonic() - last_beat >= 3:
                    self.store.beat("connected")
                    last_beat = time.monotonic()
                await asyncio.sleep(0.5)

        tick_task = asyncio.get_running_loop().create_task(ticker())
        sweep_task = asyncio.get_running_loop().create_task(sweeper())
        try:
            while not stop.is_set():
                try:
                    r = await self.client.call("POST", "/inbox/wait", {"timeout": 20, "instance": self.instance})
                except RelayError as e:
                    if e.status == 409:
                        raise SystemExit(str(e.detail))
                    raise
                if r and r.get("task"):
                    try:
                        await self.incoming(r["task"])
                    except RelayError as e:
                        log.warning("incoming %s: relay said %s", r["task"].get("id"), e)
        finally:
            tick_task.cancel()
            sweep_task.cancel()


async def serve(me: str, stop: Optional[asyncio.Event] = None, screen_port: Optional[int] = None) -> None:
    """Receive and run requests; with screen_port, also serve the approval screen on 127.0.0.1 in this process."""
    cfg = load_config(me)
    lock = single_instance()
    store = ReceiverStore()
    store.remember_config(config_path(me).read_text())
    store.remember_offer(None)            # until this daemon has sorted its skills
    screen = None
    if screen_port:
        from . import screen as screen_mod
        screen = asyncio.get_running_loop().create_task(screen_mod.run(store, me, screen_port, announce=False))
    backoff = 1.0
    d: Optional[Daemon] = None
    try:
        while True:
            try:
                async with Client() as client:
                    if d is None:
                        d = Daemon(me, cfg, client, store)
                    else:
                        d.client = client          # same daemon: runs still going keep their place
                    started = await d.start()
                    if screen_port:
                        why = ""
                        if screen.done() and not screen.cancelled():
                            err = screen.exception()       # a crashed screen must not take the daemon down with it
                            why = f"화면을 띄우지 못함 ({type(err).__name__}: {err})" if err else screen.result()
                        if why:
                            started["screen"], started["screen_error"] = None, why
                        else:
                            started["screen"] = f"http://127.0.0.1:{screen_port}/"
                    print(json.dumps(started, ensure_ascii=False), flush=True)
                    store.beat("connected")
                    backoff = 1.0
                    await d.loop(stop)
                    return
            except CONN_ERRORS as e:   # connection lost: reconnect (stop with Ctrl-C)
                log.warning("연결 끊김 (%s) — %.0f초 뒤 다시 붙음", type(e).__name__, backoff)
                print(json.dumps({"disconnected": type(e).__name__, "retry_in": backoff}), flush=True)
                waited = 0.0
                while waited < backoff:                      # keep the screen's "reconnecting" fresh while waiting
                    store.beat("reconnecting")
                    await asyncio.sleep(min(3.0, backoff - waited))
                    waited += 3.0
                backoff = min(backoff * 2, 60)
    finally:
        store.beat("off")
        if screen:
            screen.cancel()
        lock.close()


def single_instance():
    """One `serve` per data folder — two would each run the same queued request."""
    f = open(paths.data_dir() / "serve.lock", "w")
    try:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:          # no fcntl (native Windows): no guard
        pass
    except BlockingIOError:
        f.close()
        raise SystemExit("이 데이터 폴더로 serve가 이미 돌고 있음 — 하나만 켠다 (CLAUDE_RELAY_DATA로 폴더를 나누면 따로 켤 수 있음)")
    return f
