"""Read models for the receiver's screen — built from the receiver's own records (ReceiverStore) and skill config.

The screen and the CLI read through these; actions (approve/reject/close) stay in ReceiverStore.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from . import policy
from .daemon import DEFAULT_DAILY_USD, DEFAULT_SUBSCRIPTION_MAX_PCT, ReceiverStore, usage_unknown


def skill_info(sid: str, s: Optional[dict]) -> dict:
    """What a session on this skill can see and spend — shown before approving."""
    if s is None:
        return {"id": sid, "missing": True}
    s = policy.with_defaults(s)
    handler = s["handler"]
    info = {"id": sid, "desc": s["desc"], "handler": handler, "auth": s["auth"],
            "auto_open": bool(s["auto_open"]), "daily_limit": int(s["daily_limit"]),
            "session_budget_usd": float(s["session_budget_usd"]),
            "max_budget_usd": float(s.get("max_budget_usd", 0.0))}
    if handler == "claude":
        wd = Path(s["workdir"]).expanduser()
        info.update(workdir=str(wd), tools=list(s["tools"]), model=s["model"], has_git=(wd / ".git").exists())
    elif handler == "local_llm":
        info.update(endpoint=s.get("endpoint"), model=s["model"])
    else:
        info.update(url=s.get("url"))
    return info


def overview(store: ReceiverStore, cfg: dict, now: Optional[float] = None) -> dict:
    now = now or time.time()
    skills = cfg.get("skills") or {}
    limits = cfg.get("limits") or {}
    db = store.db

    def items(cid):
        return store.items_of(cid)

    pending, open_, closed = [], [], []
    for c in store.contracts():
        its = items(c["id"])
        base = {"contract": c["id"], "requester": c["requester"], "skill": skill_info(c["skill"], skills.get(c["skill"])),
                "created_at": c["created_at"], "first_text": c["first_text"]}
        if c["state"] == "pending":
            held = [i for i in its if i["state"] == "held"]
            base.update(waiting=len(held), origin=(held[0]["origin"] if held else "human"),
                        texts=[i["text"] for i in held][:5])
            pending.append(base)
            continue
        done = [i for i in its if i["state"] == "done"]
        sessions = [dict(r) for r in db.execute("SELECT * FROM sessions WHERE contract_id=? ORDER BY started_at",
                                                (c["id"],))]
        last = max((i["finished_at"] or i["created_at"] for i in its), default=c["decided_at"] or c["created_at"])
        base.update(state=c["state"], spent_usd=round(c["spent_usd"], 4), budget_usd=c["budget_usd"],
                    expires_at=c["expires_at"], decided_at=c["decided_at"], note=c["note"], last_at=last,
                    requests=len(its), answered=len(done),
                    outcomes={k: len([i for i in done if i["outcome"] == k]) for k in ("done", "scope_change_needed", "refused")},
                    running=len([i for i in its if i["state"] == "running"]),
                    queued=len([i for i in its if i["state"] == "queued"]),
                    sessions=len(sessions), last_text=(its[-1]["text"] if its else ""))
        (open_ if c["state"] == "open" else closed).append(base)
    pending.sort(key=lambda x: x["created_at"])
    # open sessions: the ones that need a look first — little budget left or ending soon
    open_.sort(key=lambda x: min((x["budget_usd"] - x["spent_usd"]) / max(x["budget_usd"], 1e-9),
                                 ((x["expires_at"] or now + 7 * 86400) - now) / (7 * 86400)))
    closed.sort(key=lambda x: -(x["last_at"] or 0))
    usage = store.usage()
    return {
        "pending": pending, "open": open_, "closed": closed[:20],
        "usage": {"month_usd": round(store.month_cost(), 4), "monthly_limit_usd": (float(limits["monthly_usd"]) if "monthly_usd" in limits else None),
                  "day_usd": round(store.day_cost(), 4), "daily_limit_usd": float(limits.get("daily_usd", DEFAULT_DAILY_USD)),
                  "subscription_max_pct": float(limits.get("subscription_max_pct", DEFAULT_SUBSCRIPTION_MAX_PCT)),
                  "windows": {k: {"pct": round(v["utilization"] * 100, 1), "resets_at": v["resets_at"], "at": v["at"]}
                              for k, v in usage.items() if k != "unknown"},
                  "unknown": usage_unknown(usage, now)},
        "skills": [skill_info(k, v) for k, v in skills.items()],
        "spend": spend(store, cfg, now),
        "now": now,
    }


def day_starts(now: float, days: int = 7) -> list[float]:
    """Local-midnight timestamps for the last `days` days, oldest first (today last)."""
    today = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    return [(today - timedelta(days=days - 1 - i)).timestamp() for i in range(days)]


def spend(store: ReceiverStore, cfg: dict, now: float, days: int = 7) -> dict:
    """Spend per day per requester over the last week, plus per-contract daily spend and the last-5h relay spend.
    Subscription runs carry the API-equivalent cost that claude -p reports, so every amount is in USD."""
    skills = cfg.get("skills") or {}
    starts = day_starts(now, days)
    members = sorted({m for s in skills.values() for m in (s.get("allow") or [])})
    rows = store.db.execute("SELECT requester, skill, contract_id, cost_usd, COALESCE(finished_at, created_at) AS at "
                            "FROM items WHERE cost_usd > 0 AND COALESCE(finished_at, created_at) >= ?",
                            (starts[0],)).fetchall()

    def day_of(t):
        return max(i for i, st in enumerate(starts) if t >= st)

    by_day = [{"start": st, "by": {}, "total": 0.0} for st in starts]
    per_contract: dict[str, list[float]] = {}
    totals: dict[str, float] = {}
    by_auth: dict[str, float] = {}
    recent_sub = 0.0
    for r in rows:
        d, c = day_of(r["at"]), r["cost_usd"]
        by_day[d]["by"][r["requester"]] = by_day[d]["by"].get(r["requester"], 0.0) + c
        by_day[d]["total"] += c
        totals[r["requester"]] = totals.get(r["requester"], 0.0) + c
        if r["contract_id"]:
            per_contract.setdefault(r["contract_id"], [0.0] * days)[d] += c
        a = skill_info(r["skill"], skills.get(r["skill"])).get("auth", "local")
        by_auth[a] = by_auth.get(a, 0.0) + c
        if a == "subscription" and r["at"] >= now - 5 * 3600:
            recent_sub += c
    for m in totals:
        if m not in members:
            members.append(m)
    rnd = lambda v: round(v, 4)
    return {"days": [{"start": d["start"], "by": {k: rnd(v) for k, v in d["by"].items()}, "total": rnd(d["total"])}
                     for d in by_day],
            "requesters": members, "totals": {k: rnd(v) for k, v in totals.items()},
            "by_auth": {k: rnd(v) for k, v in by_auth.items()},
            "contracts": {k: [rnd(x) for x in v] for k, v in per_contract.items()},
            "sub_last_5h": rnd(recent_sub)}


def contract_detail(store: ReceiverStore, cfg: dict, cid: str) -> Optional[dict]:
    c = store.contract(cid)
    if not c:
        return None
    sessions = [dict(r) for r in store.db.execute("SELECT * FROM sessions WHERE contract_id=? ORDER BY started_at", (cid,))]
    its = [{k: i[k] for k in ("task_id", "text", "state", "outcome", "result", "cost_usd", "session_id", "created_at",
                              "finished_at", "note", "origin")} for i in store.items_of(cid)]
    return {**c, "skill_info": skill_info(c["skill"], (cfg.get("skills") or {}).get(c["skill"])),
            "sessions": sessions, "items": its}
