"""Policy shared by the relay (first check) and the receiver daemon (second check) — one function, imported by both.

Also validates a receiver's skill config before it is offered (workdir must be narrow, secrets folders never inside).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

MAX_TEXT_BYTES = 32 * 1024
DEFAULT_MAX_HOP = 2
HANDLERS = ("claude", "local_llm", "a2a")
READ_TOOLS = {"Read", "Grep", "Glob"}
KNOWN_TOOLS = READ_TOOLS | {"Write", "Edit"}  # no Bash/WebFetch in 1a: a skill cannot run commands or reach the network
MEMBER_NAME = r"[a-z][a-z0-9_-]{0,30}"       # member names: add-member, the relay's fields, allow lists
SKILL_ID = r"[a-z0-9][a-z0-9_-]{0,40}"
MAX_BUDGET_USD, MAX_DAYS = 50.0, 30.0        # most one permission may get (approve / adjust, and skill caps)

# Every default of a skill's config lives here. The daemon and the screen read skills through with_defaults().
SKILL_DEFAULTS = {"handler": "claude", "daily_limit": 20, "when_offline": "queue", "max_hop": DEFAULT_MAX_HOP,
                  "session_budget_usd": 2.0, "auto_open": False, "desc": ""}
HANDLER_DEFAULTS = {
    "claude": {"auth": "api_key", "model": "haiku", "tools": ["Read", "Grep", "Glob"], "max_budget_usd": 0.5,
               "timeout_s": 900},
    "local_llm": {"auth": "local", "model": "local", "max_tokens": 1500, "timeout_s": 120},
    "a2a": {"auth": "local", "timeout_s": 600},
}


SKILL_KEYS = frozenset({"handler", "desc", "workdir", "auth", "model", "tools", "max_budget_usd", "timeout_s",
                        "session_budget_usd", "allow", "daily_limit", "when_offline", "auto_open", "max_hop", "mode",
                        "endpoint", "url", "max_tokens"})
LIMIT_KEYS = frozenset({"daily_usd", "monthly_usd", "subscription_max_pct", "max_parallel"})


def unknown_keys(given, known: frozenset, other: frozenset = frozenset(), other_place: str = "") -> list[str]:
    """A misspelt key would silently fall back to a default (e.g. `max_budget` -> no per-run cap): name it, with a guess."""
    import difflib
    out = []
    for k in sorted(set(given) - known):
        if k in other:
            out.append(f"{k}는 {other_place}에 적는 키")
            continue
        near = difflib.get_close_matches(k, known, n=1, cutoff=0.6)
        out.append(f"모르는 키 {k}" + (f" — {near[0]}?" if near else ""))
    return out


def check_limits(limits) -> list[str]:
    """[limits] values. A NaN, inf or text here would switch a cap off without a word, so the daemon refuses to start."""
    import math
    if not isinstance(limits, dict):
        return ["[limits]는 표여야 함 (예: daily_usd = 20)"]
    errs = []
    for key, lo, hi in (("daily_usd", 0, 1e6), ("monthly_usd", 0, 1e7), ("subscription_max_pct", 1, 100),   # 0 = stop all
                        ("max_parallel", 1, 16)):
        v = limits.get(key)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            errs.append(f"{key}는 {lo:g}~{hi:g} 사이의 숫자")
        elif key == "max_parallel" and not isinstance(v, int):
            errs.append("max_parallel은 정수")
    return errs


def with_defaults(s: dict) -> dict:
    """A skill config with every default filled in (idempotent)."""
    return {**SKILL_DEFAULTS, **HANDLER_DEFAULTS.get(s.get("handler", SKILL_DEFAULTS["handler"]), {}), **s}

Origin = Literal["human", "automated"]


@dataclass(frozen=True)
class Decision:
    ok: bool
    code: str = ""      # machine-readable reason, e.g. "not_allowed"
    reason: str = ""    # one line for people


ALLOW = Decision(True)


def check_request(skill: Optional[dict], sender: str, *, text: str, origin: str, hop: int, sent_today: int) -> Decision:
    """``skill`` is the published card entry (or None if the receiver does not offer it)."""
    if skill is None:
        return Decision(False, "no_such_skill", "받는 쪽이 나에게 열어 두지 않은 일 — 열린 일은 `claude-relay agents`로 확인")
    if sender not in skill.get("allow", []):
        return Decision(False, "not_allowed", "이 일에 대한 허용 목록에 없습니다")
    if origin not in ("human", "automated"):
        return Decision(False, "bad_origin", "origin은 human 또는 automated")
    if len(text.encode()) > MAX_TEXT_BYTES:
        return Decision(False, "too_large", f"요청이 {MAX_TEXT_BYTES // 1024}KB를 넘습니다")
    if not text.strip():
        return Decision(False, "empty", "요청 글이 비어 있습니다")
    if hop < 0 or hop > int(skill.get("max_hop", SKILL_DEFAULTS["max_hop"])):
        return Decision(False, "too_many_hops", "요청이 요청을 낳는 깊이 상한을 넘었습니다")
    if sent_today >= int(skill.get("daily_limit", SKILL_DEFAULTS["daily_limit"])):
        return Decision(False, "daily_limit", "오늘 보낼 수 있는 건수를 다 썼습니다")
    return subscription_refusal(skill, origin) or ALLOW


def subscription_refusal(skill: dict, origin: str) -> Optional[Decision]:
    """Checked when a request arrives and again just before it runs (the receiver may have switched the skill to
    subscription in between)."""
    if skill.get("auth") == "subscription" and origin != "human":
        return Decision(False, "automated_on_subscription",
                        "구독으로 처리하는 일은 사람이 직접 보낸 요청만 받습니다 — 사람이 직접 시킨 요청이면 --origin human "
                        "(자동 요청은 API 키·로컬 LLM 일로)")
    return None


_CARD_KEYS = {"id", "desc", "handler", "allow", "daily_limit", "when_offline", "max_hop", "auth", "auto_open"}


def check_card(skills: list, owner: str) -> str:
    """What a receiver publishes is read by everyone and kept on the host: bounded, and only the fields we use.
    Returns the problem, or "" when it is fine."""
    if len(skills) > 50:
        return "일은 50개까지"
    if len(json.dumps(skills, ensure_ascii=False).encode()) > 64 * 1024:
        return "카드가 64KB를 넘음"
    for s in skills:
        if not isinstance(s, dict) or set(s) - _CARD_KEYS:
            return f"카드 항목은 {sorted(_CARD_KEYS)}만"
        if not re.fullmatch(SKILL_ID, str(s.get("id", ""))):
            return "일 이름은 소문자·숫자·-·_"
        if not isinstance(s.get("desc", ""), str) or len(s.get("desc", "")) > 500:
            return "desc는 500자까지"
        allow = s.get("allow", [])
        if not isinstance(allow, list) or len(allow) > 100 \
                or not all(isinstance(a, str) and re.fullmatch(MEMBER_NAME, a) for a in allow):
            return "allow는 참여자 이름(소문자로 시작, 소문자·숫자·-·_) 목록, 100개까지"
        if owner in allow:
            return f"allow에 자기 이름({owner})은 넣지 않는다 — 자기에게는 보내지 않음"
        s = {**SKILL_DEFAULTS, **s}
        if not (isinstance(s["daily_limit"], int) and 1 <= s["daily_limit"] <= 1000):
            return "daily_limit는 1~1000"
        if not (isinstance(s["max_hop"], int) and 0 <= s["max_hop"] <= 10):
            return "max_hop는 0~10"
        if s["when_offline"] not in ("queue", "reject") or s["handler"] not in HANDLERS \
                or s.get("auth") not in (None, "subscription", "api_key", "local") \
                or not isinstance(s.get("auto_open", False), bool):
            return "when_offline·handler·auth·auto_open 값이 맞지 않음"
    return ""


_FORBIDDEN_UNDER = (".claude", ".config", ".ssh", ".gnupg", ".aws")


def validate_skill(name: str, cfg: dict, *, home: Optional[Path] = None, protect: list[Path] = ()) -> list[str]:
    """Return problems (empty = ok). Called when the daemon starts; a skill with problems is not offered."""
    home = (home or Path.home()).resolve()
    errs: list[str] = []
    cfg = with_defaults(cfg)
    handler = cfg["handler"]
    if handler not in HANDLERS:
        errs.append(f"handler는 {HANDLERS} 중 하나")
    errs += unknown_keys(cfg, SKILL_KEYS, LIMIT_KEYS, "[limits]")
    if cfg.get("mode", "auto") != "auto":
        errs.append("mode=review(검토 방식)는 아직 없음 — 지금은 auto만")
    if not cfg.get("allow"):
        errs.append("allow(허용할 사람)가 비어 있음")
    if cfg["when_offline"] not in ("queue", "reject"):
        errs.append("when_offline은 queue 또는 reject")
    for key, lo, hi in (("session_budget_usd", 0.01, MAX_BUDGET_USD), ("max_budget_usd", 0.01, MAX_BUDGET_USD),
                        ("timeout_s", 1, 86400), ("max_tokens", 1, 100_000)):
        v = cfg.get(key)
        if v is not None and not (isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi):
            errs.append(f"{key}는 {lo}~{hi} 사이의 숫자")
    if handler == "claude":
        auth = cfg["auth"]
        if auth not in ("subscription", "api_key"):
            errs.append("claude 일의 auth는 subscription 또는 api_key")
        wd = cfg.get("workdir")
        if not wd:
            errs.append("workdir(이 일이 읽을 자료 폴더)가 없음")
        else:
            p = Path(wd).expanduser().resolve()
            if not p.is_dir():
                errs.append(f"workdir가 없는 폴더: {p}")
            if p == Path("/") or p == home or p in home.parents:
                errs.append(f"workdir가 너무 넓음: {p} (홈·루트는 안 됨)")
            for s in [(home / f).resolve() for f in _FORBIDDEN_UNDER] + [Path(x).resolve() for x in protect]:
                if p == s or s in p.parents or p in s.parents:   # protect: the relay's own data and secret folders
                    errs.append(f"workdir가 {s}와 겹침")
        tools = set(cfg["tools"]) if isinstance(cfg["tools"], list) else {repr(cfg["tools"])}
        if not tools <= KNOWN_TOOLS:
            errs.append(f"허용하지 않는 도구: {sorted(tools - KNOWN_TOOLS)}")
        if auth == "subscription" and not tools <= READ_TOOLS:
            errs.append("구독으로 자동 처리하는 일은 읽기 도구(Read·Grep·Glob)만 — 좁은 일만 (DESIGN 10절 조건)")
    if handler == "local_llm" and not cfg.get("endpoint"):
        errs.append("local_llm 일은 endpoint 필요 (예 http://127.0.0.1:8002)")
    if handler == "a2a" and not cfg.get("url"):
        errs.append("a2a 일은 url 필요 (예 http://127.0.0.1:8767/a2a)")
    if not re.fullmatch(SKILL_ID, name):
        errs.append("일 이름은 소문자·숫자·-·_ (최대 41자)")
    return errs


# outbound check on the sender side: never ship things that look like secrets
_SECRET_PATTERNS = [
    (re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"), "Anthropic API 키"),
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}"), "API 키"),
    (re.compile(r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}"), "OpenAI 키"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), "Google API 키"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS 키"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "GitHub 토큰"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "GitHub 토큰"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "Slack 토큰"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "개인키"),
]


def find_secrets(text: str) -> list[str]:
    return list(dict.fromkeys(label for rx, label in _SECRET_PATTERNS if rx.search(text)))


def excerpt(text: str, n: int, *, tail: bool = False) -> str:
    """Cut a text bound for the other side to n characters — checked for secrets first: a cut can drop the
    "sk-ant-" prefix the patterns need and send the key's body on unseen."""
    leaked = find_secrets(text)
    if leaked:
        return f"(비밀값처럼 보이는 것({', '.join(leaked)})이 있어 내용을 뺌 — 받는 쪽에서 확인)"
    return text[-n:] if tail else text[:n]
