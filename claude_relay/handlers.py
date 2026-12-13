"""Handlers that do the actual work on the receiver's machine. Each is one narrow async call:

  run(job) -> Outcome

- ClaudeHandler   — ``claude -p`` in a dedicated run folder, data folder added read-only, settings/MCP not loaded,
                    secrets folders denied, per-call budget, ``--session-id`` / ``--resume`` for continuing talks.
- LocalLLMHandler — OpenAI-compatible chat endpoint (local vLLM), history from the daemon's records.
- A2AHandler      — forwards to a local A2A agent (JSON-RPC SendMessage, then GetTask until done).

Answers are plain text. Only when the work was not done does the first line carry a marker (claude_relay/prompts/session_scope.md):
``[범위 밖]`` → needs a scope change from the receiver, ``[거절]`` → refused. ``[새 주제]`` → start a new session next time.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional, Protocol

import httpx

from . import paths, policy

log = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "session_scope.md"   # handlers that read a work folder
TEXT_PROMPT_FILE = PROMPT_FILE.with_name("text_scope.md")                         # handlers that see only the text
MIN_CLAUDE = (2, 1, 248)    # first Claude Code with --restricted
Outcome_ = Literal["done", "scope_change_needed", "refused", "failed"]
MARKERS = {"[범위 밖]": "scope_change_needed", "[거절]": "refused"}
TOPIC_MARK = "[새 주제]"


@dataclass
class Job:
    task_id: str
    skill_id: str
    skill: dict
    text: str
    session_id: str                 # our id for this conversation (Claude session id for the claude handler)
    resume: bool                    # continue an existing conversation
    history: list[tuple[str, str]] = field(default_factory=list)  # (request, answer) for handlers without memory
    max_budget_usd: Optional[float] = None   # this run's cap (the skill's, or less if the permission has less left)


@dataclass
class Outcome:
    outcome: Outcome_
    text: str
    cost_usd: float = 0.0
    session_id: str = ""
    topic_shift: bool = False
    detail: dict = field(default_factory=dict)


class Handler(Protocol):
    async def run(self, job: Job) -> Outcome: ...


def classify(text: str) -> tuple[Outcome_, str, bool]:
    """First-line markers -> (outcome, text without the topic marker, topic_shift)."""
    t = text.strip()
    topic = False
    if t.startswith(TOPIC_MARK):
        topic = True
        t = t[len(TOPIC_MARK):].lstrip(" \n")
    for m, kind in MARKERS.items():
        if t.startswith(m):
            return kind, t, topic
    return "done", t, topic


def render_scope(skill_id: str, skill: dict) -> str:
    if not skill.get("workdir"):
        return TEXT_PROMPT_FILE.read_text().format(skill_id=skill_id, skill_desc=skill.get("desc", ""))
    return PROMPT_FILE.read_text().format(skill_id=skill_id, skill_desc=skill.get("desc", ""),
                                          workdir=skill.get("workdir", "(없음 — 요청 글만으로 처리)"))


def run_dir(skill_id: str) -> Path:
    p = paths.data_dir() / "relay_work" / skill_id
    p.mkdir(parents=True, exist_ok=True)
    return p


def api_key_file() -> Path:
    return paths.secrets_dir() / "anthropic_api_key"


def run_files(skill_id: str, task_id: str) -> tuple[Path, Path]:
    """The scope prompt and stderr log of one run (removed when it ends, or at the next start if the process died).
    Kept out of the run folder: other requesters' runs of the same skill work there and could list them."""
    d = paths.data_dir() / "relay_runs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"scope-{task_id}.md", d / f"stderr-{task_id}.log"


# ---- Claude ------------------------------------------------------------------------------------------------------
class UsageSink(Protocol):
    def record_usage(self, window: str, utilization: float, resets_at: Optional[float]) -> None: ...


class ClaudeHandler:
    """``claude`` binary can be swapped with ``CLAUDE_RELAY_CLAUDE_BIN`` (tests use a fake that speaks stream-json)."""

    def __init__(self, usage: Optional[UsageSink] = None, prompt_text: Optional[str] = None):
        self.usage = usage
        self.prompt_text = prompt_text   # override for tests of the permission layer

    def command(self, job: Job, prompt_file: Path) -> list[str]:
        s = policy.with_defaults(job.skill)
        workdir = str(Path(s["workdir"]).expanduser().resolve())
        tools = list(s["tools"])
        cmd = [os.environ.get("CLAUDE_RELAY_CLAUDE_BIN", "claude"), "-p",
               "--output-format", "stream-json", "--verbose",
               "--model", s["model"],
               "--append-system-prompt-file", str(prompt_file),
               "--setting-sources", "", "--strict-mcp-config",
               "--restricted",   # file tools stay in the working folders; no settings, git or tool config writes
               "--tools", ",".join(tools),
               "--add-dir", workdir,
               "--disallowedTools", "Read(~/.claude/**)", "Read(~/.config/**)", "Read(~/.ssh/**)",
               "Edit(~/.claude/**)", "Edit(~/.config/**)",
               "--max-budget-usd", f"{job.max_budget_usd if job.max_budget_usd is not None else s['max_budget_usd']:.4f}"]
        if {"Write", "Edit"} & set(tools):
            cmd += ["--allowedTools", f"Edit(/{workdir}/**)"]   # '//' = absolute path in permission rules
            # files that run commands later, when the receiver opens this folder with git or Claude Code
            # at any depth: a sub-folder's .git/hooks or CLAUDE.md runs as surely as the top one's (and a .git *file* can point elsewhere)
            cmd += ["--disallowedTools", *(f"Edit(/{workdir}/{d}{p})" for d in ("", "**/")
                                           for p in (".git", ".git/**", ".claude/**", "CLAUDE.md", "CLAUDE.local.md", ".envrc",
                                                     ".mcp.json", ".husky/**", ".githooks/**", ".pre-commit-config.yaml"))]
        cmd += ["--resume", job.session_id] if job.resume else ["--session-id", job.session_id]
        cmd += ["--", job.text]   # the request text last, after "--": text like "--settings=…" or "- 목록" is never an option
        return cmd

    def env(self, job: Job) -> dict:
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"  # 제품 대화가 개발 세션의 자동 메모리를 읽고 쓰지 않게
        if policy.with_defaults(job.skill)["auth"] == "api_key":
            kf = api_key_file()
            if not kf.exists():
                raise LockedError("API 키 없음 — 터미널에서 `claude-relay setup-key` (숨김 입력)")
            env["ANTHROPIC_API_KEY"] = kf.read_text().strip()
        return env

    async def run(self, job: Job) -> Outcome:
        try:
            env = self.env(job)
        except LockedError as e:
            return Outcome("failed", str(e), detail={"locked": True})
        prompt_file, err_file = run_files(job.skill_id, job.task_id)
        proc = None
        try:
            prompt_file.write_text(self.prompt_text or render_scope(job.skill_id, job.skill))
            with err_file.open("wb") as ef:   # a file, not a pipe: a chatty stderr must not block the process
                proc = await asyncio.create_subprocess_exec(*self.command(job, prompt_file), cwd=run_dir(job.skill_id),
                                                            env=env, stdout=asyncio.subprocess.PIPE, stderr=ef,
                                                            limit=16 * 1024 * 1024, preexec_fn=_die_with_parent)
        except FileNotFoundError:
            return Outcome("failed", "받는 쪽에 claude 실행 파일이 없음", detail={"locked": True})
        finally:          # files of a run that never started; a started run removes them below
            if proc is None:
                prompt_file.unlink(missing_ok=True)
                err_file.unlink(missing_ok=True)
        result: dict = {}
        key_source = None
        started = False       # init seen: past it claude may call the model (and spend)
        skill = policy.with_defaults(job.skill)
        timeout_s = float(skill["timeout_s"])
        cap = job.max_budget_usd if job.max_budget_usd is not None else float(skill["max_budget_usd"])
        try:
            async with asyncio.timeout(timeout_s):
                async for line in proc.stdout:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("type") == "system" and ev.get("subtype") == "init":
                        started = True
                        key_source = ev.get("apiKeySource")
                        want_key = skill["auth"] == "api_key"
                        if want_key == (key_source in (None, "none")):
                            proc.kill()
                            await proc.wait()
                            need = "API 키" if want_key else "구독"
                            return Outcome("failed", f"{need}로 돌도록 설정했는데 다른 인증으로 시작됨 (apiKeySource={key_source}) — "
                                                     "작업 전에 멈춤", detail={"locked": True, "apiKeySource": key_source})
                    elif ev.get("type") == "rate_limit_event" and self.usage:
                        for win, w in ((ev.get("rate_limit_info") or {}).get("unifiedWindows") or {}).items():
                            if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
                                self.usage.record_usage(win, float(w["utilization"]), w.get("resetsAt"))
                    elif ev.get("type") == "result":
                        result = ev
                await proc.wait()
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return Outcome("failed", f"시간 상한({timeout_s:.0f}초)을 넘어 멈춤 — 쓴 만큼은 상한액으로 셈", cap,
                           detail={"timeout": True})
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        except Exception as e:      # e.g. a line over the read limit: never leave claude running unwatched
            proc.kill()
            await proc.wait()
            log.warning("reading claude output of %s failed: %r", job.task_id, e)
            return Outcome("failed", f"claude 출력을 읽다 멈춤 ({type(e).__name__}) — 쓴 만큼은 상한액으로 셈", cap)
        finally:
            prompt_file.unlink(missing_ok=True)
            err = policy.excerpt(err_file.read_text(errors="replace"), 400, tail=True) if err_file.exists() else ""
            err_file.unlink(missing_ok=True)
        if not result:      # past init it may have worked (and spent) before dying: its cost is unknown, so count the cap
            return Outcome("failed", f"claude 실행 실패 (exit {proc.returncode}): {err.strip()}", cap if started else 0.0)
        detail = {"apiKeySource": key_source, "permission_denials": result.get("permission_denials", []),
                  "num_turns": result.get("num_turns"), "subtype": result.get("subtype")}
        cost = float(result.get("total_cost_usd") or 0)
        sid = result.get("session_id") or job.session_id
        if result.get("is_error"):
            return Outcome("failed", f"claude 오류: {result.get('subtype')} {policy.excerpt(str(result.get('result')), 300)}",
                           cost, sid, detail=detail)
        kind, text, topic = classify(result.get("result") or "")
        return Outcome(kind, text, cost, sid, topic, detail)


class LockedError(Exception):
    pass


@functools.cache
def claude_problem() -> str:
    """Why claude runs cannot work on this machine ("" = fine). Checked once per process: restart serve after installing."""
    exe = os.environ.get("CLAUDE_RELAY_CLAUDE_BIN", "claude")
    if not shutil.which(exe):
        return "claude 실행 파일 없음 — Claude Code를 설치하고 serve를 다시 시작"
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"claude --version 실패 ({type(e).__name__})"
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    if m and tuple(map(int, m.groups())) < MIN_CLAUDE:
        return f"Claude Code {m.group(0)} — {'.'.join(map(str, MIN_CLAUDE))} 이상 필요 (`claude update`)"
    return ""




try:                    # looked up here, in the parent: the child after fork must not load libraries
    import ctypes
    _PRCTL = ctypes.CDLL("libc.so.6", use_errno=True).prctl
except (OSError, AttributeError):
    _PRCTL = None


def _die_with_parent() -> None:
    """In the child before exec: if the daemon is killed outright, the kernel stops claude too (Linux),
    instead of leaving it running and spending."""
    if _PRCTL is not None:
        _PRCTL(1, 9)    # PR_SET_PDEATHSIG, SIGKILL


# ---- local LLM ---------------------------------------------------------------------------------------------------
class LocalLLMHandler:
    async def run(self, job: Job) -> Outcome:
        s = policy.with_defaults(job.skill)
        base = s["endpoint"].rstrip("/")
        msgs = [{"role": "system", "content": render_scope(job.skill_id, s)}]
        for q, a in job.history[-6:]:          # 8k context: keep the last few turns only
            msgs += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
        msgs.append({"role": "user", "content": job.text})
        body = {"model": s["model"], "messages": msgs, "max_tokens": int(s["max_tokens"]),
                "chat_template_kwargs": {"enable_thinking": False}}
        try:
            async with httpx.AsyncClient(timeout=float(s["timeout_s"])) as c:
                r = await c.post(base + "/v1/chat/completions", json=body)
                r.raise_for_status()
                text = r.json()["choices"][0]["message"]["content"]
        except httpx.ConnectError:
            return Outcome("failed", f"로컬 LLM 꺼짐 ({base}) — 그 서버를 켜고 다시 보내 주세요", detail={"locked": True})
        except (httpx.HTTPError, KeyError, ValueError) as e:
            return Outcome("failed", f"로컬 LLM 오류: {type(e).__name__}")
        kind, text, topic = classify(text)
        return Outcome(kind, text, 0.0, job.session_id, topic)


# ---- local A2A agent ---------------------------------------------------------------------------------------------
class A2AHandler:
    # INPUT_REQUIRED / AUTH_REQUIRED: the agent waits for a person we cannot reach from here — stop instead of polling
    STOP = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED",
            "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED")

    def __init__(self, poll: float = 1.0):
        self.poll = poll

    async def run(self, job: Job) -> Outcome:
        url = job.skill["url"]
        timeout_s = float(policy.with_defaults(job.skill)["timeout_s"])
        msg = {"role": "ROLE_USER", "messageId": job.task_id, "contextId": job.session_id,
               "parts": [{"text": job.text}]}
        try:
            async with httpx.AsyncClient(timeout=60) as c:
                async def rpc(method, params):
                    r = await c.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                    d = r.json()
                    if "error" in d:
                        raise RuntimeError(d["error"].get("message"))
                    return d["result"]
                t = (await rpc("SendMessage", {"message": msg}))["task"]
                end = time.monotonic() + timeout_s
                try:
                    while t["status"]["state"] not in self.STOP and time.monotonic() < end:
                        await asyncio.sleep(self.poll)
                        t = await rpc("GetTask", {"id": t["id"]})
                except asyncio.CancelledError:     # the sender canceled: tell the agent too, as far as it listens
                    with contextlib.suppress(Exception):
                        await asyncio.shield(rpc("CancelTask", {"id": t["id"]}))
                    raise
                if t["status"]["state"] not in self.STOP:   # out of time: stop the agent's work too
                    with contextlib.suppress(Exception):
                        await rpc("CancelTask", {"id": t["id"]})
                    return Outcome("failed", f"로컬 에이전트가 시간 상한({timeout_s:.0f}초) 안에 끝내지 않아 멈춤",
                                   detail={"agent_task": t["id"], "timeout": True})
        except httpx.ConnectError:
            return Outcome("failed", f"로컬 에이전트 꺼짐 ({url})", detail={"locked": True})
        except (httpx.HTTPError, RuntimeError, KeyError, ValueError) as e:
            return Outcome("failed", f"로컬 에이전트 오류: {e}")
        state = t["status"]["state"]
        texts = [p.get("text", "") for a in t.get("artifacts", []) for p in a.get("parts", []) if p.get("text")]
        if not texts:
            texts = [p.get("text", "") for p in (t["status"].get("message") or {}).get("parts", [])]
        text = "\n".join(texts).strip()
        if state != "TASK_STATE_COMPLETED":
            return Outcome("failed", f"로컬 에이전트: {state} {policy.excerpt(text, 300)}", detail={"agent_task": t["id"]})
        return Outcome("done", text, 0.0, job.session_id, detail={"agent_task": t["id"]})
