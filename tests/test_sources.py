"""Where connections come from: another machine is simulated by the source address 127.0.0.2 (Linux routes all of
127.0.0.0/8 to this machine; skipped where it does not, e.g. macOS by default). Own world, same setup as test_e2e."""
import asyncio
import json
import socket
import subprocess
import time

import asyncssh
import pytest

from test_e2e import PY, w  # noqa: F401  (w: the module-scoped world fixture)

try:
    with socket.socket() as _s:
        _s.bind(("127.0.0.2", 0))
except OSError:
    pytest.skip("127.0.0.2 is not usable as a source address here", allow_module_level=True)


async def _open(w, who: str, src: str):
    key = asyncssh.read_private_key(str(w.base / who / "secrets" / "member_key"))
    conn = await asyncssh.connect("127.0.0.1", w.port, username=who, client_keys=[key], known_hosts=None,
                                  agent_path=None, config=[], local_addr=(src, 0))
    r, wr = await conn.open_connection("relay", 0)
    wr.write(b"GET /whoami HTTP/1.1\r\nHost: relay\r\nConnection: close\r\n\r\n")
    if f'"member":"{who}"' not in (await r.read()).decode():
        raise AssertionError("not answered as " + who)
    return conn


async def _open_many(w, plan: list[tuple[str, int]], src: str = "127.0.0.1") -> dict:
    """Open connections one after another (only the logged-in cap is measured, not login concurrency) and hold
    them all until the end. Returns successes and failures per member."""
    held, got = [], {}
    try:
        for who, n in plan:
            ok, bad = 0, []
            for _ in range(n):
                try:
                    held.append(await _open(w, who, src))
                    ok += 1
                except (asyncssh.Error, OSError) as e:
                    bad.append(type(e).__name__)
            got[who] = (ok, bad)
    finally:
        for c in held:
            c.close()
    return got


def test_member_from_range(w):
    w.cli("host", "host", "add-member", "c", "--pubkey", w.pub_c, "--port", str(w.port), "--from", "127.0.0.1/32")
    time.sleep(2.5)                                   # the host re-reads members every 2 s
    assert asyncio.run(_open_many(w, [("c", 1)]))["c"] == (1, [])
    ok, bad = asyncio.run(_open_many(w, [("c", 1)], src="127.0.0.2"))["c"]
    assert ok == 0 and bad == ["PermissionDenied"], bad


def test_host_allow_from(w):
    hj = w.base / "host" / "data" / "host" / "host.json"
    orig = hj.read_text()
    try:
        hj.write_text(json.dumps({**json.loads(orig), "allow_from": ["127.0.0.1/32"]}))   # read per connection
        assert asyncio.run(_open_many(w, [("b", 1)]))["b"] == (1, [])
        ok, bad = asyncio.run(_open_many(w, [("b", 1)], src="127.0.0.2"))["b"]
        assert ok == 0 and bad, bad
    finally:
        hj.write_text(orig)


def test_logged_in_cap_is_per_member(w):
    got = asyncio.run(_open_many(w, [("b", 34), ("a", 10)]))   # a connects while b holds its 32
    assert got["b"][0] == 32 and len(got["b"][1]) == 2, got["b"]
    assert got["a"] == (10, []), got["a"]


def test_burst_of_cli_calls_from_one_address(w):
    """Ops review: 14 calls at once from one address lost 7 to ConnectionResetError (8 connections per address,
    counted after login too)."""
    procs = [subprocess.Popen([PY, "-m", "claude_relay", "agents"], env=w.env(who), cwd=w.base / who,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for who in ["b", "a"] * 7]
    fails = [p.stderr.read()[-200:] for p in procs if p.wait(120) != 0]
    assert not fails, fails
