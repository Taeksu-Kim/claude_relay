"""Host process: app-embedded SSH server (asyncssh) + the relay app, in one process.

Accepted: public-key auth for registered members, then direct-tcpip channels (``ssh -L``) to
  - ``relay``           → the relay app, called in-process over HTTP/1.1 with the member's name injected
  - a service name      → ``127.0.0.1:<port>`` if that member is allowed the service
Everything else (shell, exec, sftp, -R, agent/X11 forwarding, other destinations) is refused — those features are
not implemented here, so there is nothing to misconfigure. Source addresses are checked before auth.
No system setting is touched: no sshd, no firewall, no OS user. Stop the process and the port is gone.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional

import asyncssh
import h11
import httpx

from . import paths
from .relay import IDENTITY_HEADER, create_app

log = logging.getLogger("claude_relay.host")
MAX_BODY = 1024 * 1024
MAX_CONN_PER_IP = 8               # connections still logging in, per address
MAX_CONN_PER_MEMBER = 32          # logged-in connections per member (people behind one NAT do not share 8)
MAX_CHANNELS_PER_CONN = 32       # relay calls open at once on one connection (a daemon uses 2-3)
REQUEST_READ_TIMEOUT = 30        # a channel that goes silent this long while sending a request is closed
REQUEST_TOTAL_TIMEOUT = 600      # whole request (1 MB even on a ~2 KB/s link); channel and connection caps bound the rest
AUTH_FAIL_LIMIT, AUTH_FAIL_WINDOW = 5, 600
NOISE_EVERY = 60                 # refusals before login: one record per address and kind per minute


# ---- config files ----------------------------------------------------------------------------------------------
def host_config() -> dict:
    p = paths.host_dir() / "host.json"
    return json.loads(p.read_text()) if p.exists() else {}


def members_path() -> Path:
    return paths.host_dir() / "members.json"


def load_members() -> dict:
    p = members_path()
    return json.loads(p.read_text()) if p.exists() else {}


def save_members(m: dict) -> None:
    tmp = members_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=2, ensure_ascii=False))
    tmp.replace(members_path())


def host_key_path() -> Path:
    return paths.secrets_dir() / "host_key"


def init_host(allow_from: list[str], services: dict[str, int]) -> dict:
    kp = host_key_path()
    if not kp.exists():
        key = asyncssh.generate_private_key("ssh-ed25519", comment="claude_relay host")
        paths.write_private(kp, key.export_private_key())
    key = asyncssh.read_private_key(str(kp))
    for c in allow_from:
        ipaddress.ip_network(c, strict=False)
    cfg = {**host_config(), "allow_from": allow_from, "services": services}
    (paths.host_dir() / "host.json").write_text(json.dumps(cfg, indent=2))
    if not members_path().exists():
        save_members({})
    pub = key.export_public_key().decode().strip()
    return {"host_key": pub, "host_key_sha256": key.get_fingerprint("sha256"), "data": str(paths.host_dir()),
            "allow_from": allow_from, "services": services}


# ---- HTTP over an SSH channel ----------------------------------------------------------------------------------
async def serve_http(reader, writer, member: str, client: httpx.AsyncClient) -> None:
    conn = h11.Connection(h11.SERVER)
    req, body = None, b""
    try:
        async with asyncio.timeout(REQUEST_TOTAL_TIMEOUT):
            while True:
                ev = conn.next_event()
                if ev is h11.NEED_DATA:     # a silent sender is cut; a slow one that keeps sending is not
                    conn.receive_data(await asyncio.wait_for(reader.read(65536), REQUEST_READ_TIMEOUT))
                elif isinstance(ev, h11.Request):
                    req = ev
                elif isinstance(ev, h11.Data):
                    body += ev.data
                    if len(body) > MAX_BODY:
                        return await _respond(writer, conn, 413, b'{"detail":"too large"}')
                elif isinstance(ev, h11.EndOfMessage):
                    break
                elif isinstance(ev, h11.ConnectionClosed):
                    return
    except h11.RemoteProtocolError:
        return await _respond(writer, h11.Connection(h11.SERVER), 400, b'{"detail":"bad request"}', raw=True)
    except TimeoutError:
        writer.close()
        return
    headers = [(k.decode(), v.decode()) for k, v in req.headers
               if k.lower() not in (IDENTITY_HEADER.encode(), b"host", b"connection", b"content-length")]
    headers.append((IDENTITY_HEADER, member))
    call = asyncio.ensure_future(client.request(req.method.decode(), req.target.decode(), headers=headers,
                                                content=body))
    gone = asyncio.ensure_future(reader.read(1))   # the client sends nothing more; b"" = channel closed
    done, _ = await asyncio.wait({call, gone}, return_when=asyncio.FIRST_COMPLETED)
    if call not in done:                           # client went away (e.g. a daemon stopped mid long-poll)
        call.cancel()
        return
    gone.cancel()
    try:
        resp = call.result()
    except Exception:          # the relay endpoint broke: answer 500 instead of dropping the channel silently
        log.exception("relay call %s %s failed", req.method, req.target)
        return await _respond(writer, conn, 500, b'{"detail":"relay error"}')
    await _respond(writer, conn, resp.status_code, resp.content, resp.headers.get("content-type", "application/json"))


async def _respond(writer, conn, status: int, content: bytes, ctype: str = "application/json", raw: bool = False):
    hdrs = [("content-type", ctype), ("content-length", str(len(content))), ("connection", "close")]
    if raw:
        writer.write(f"HTTP/1.1 {status} X\r\n".encode() + b"".join(f"{k}: {v}\r\n".encode() for k, v in hdrs) +
                     b"\r\n" + content)
    else:
        writer.write(conn.send(h11.Response(status_code=status, headers=hdrs)))
        writer.write(conn.send(h11.Data(data=content)))
        writer.write(conn.send(h11.EndOfMessage()))
    writer.write_eof()
    writer.close()


async def pipe_to_local(reader, writer, port: int) -> None:
    r2, w2 = await asyncio.open_connection("127.0.0.1", port)

    async def copy(src, dst, eof):
        try:
            while data := await src.read(65536):
                dst.write(data)
                if hasattr(dst, "drain"):
                    await dst.drain()
        finally:
            eof()

    await asyncio.gather(copy(reader, w2, w2.close), copy(r2, writer, writer.write_eof), return_exceptions=True)
    writer.close()


# ---- the SSH server ---------------------------------------------------------------------------------------------
class Host:
    """Shared state for one listening server."""

    def __init__(self, relay_client: httpx.AsyncClient, store):
        self.client = relay_client
        self.store = store
        self.members: dict = {}
        self.keys: dict[str, str] = {}
        self.mtime = -1.0
        self.conns: dict[str, set] = defaultdict(set)          # member -> live connections
        self.conn_key: dict = {}                                # connection -> fingerprint it authenticated with
        self.per_ip: dict[str, int] = defaultdict(int)
        self.fails: dict[str, list[float]] = defaultdict(list)
        self.noise: dict[tuple, list] = {}                     # (kind, ip) -> [last recorded at, skipped since]
        self.reload()

    def reload(self) -> None:
        p = members_path()
        m = p.stat().st_mtime if p.exists() else 0
        if m == self.mtime:
            return
        self.mtime = m
        self.members = load_members()
        self.keys = {}
        for name, info in self.members.items():
            self.keys[asyncssh.import_public_key(info["pubkey"]).get_fingerprint("sha256")] = name
        self.store.drop_absent(set(self.members))   # a removed member's card and requests (also if removed while the host was off)
        for name in list(self.conns):           # removed member or changed key -> drop at once
            for c in list(self.conns[name]):
                if self.keys.get(self.conn_key.get(c)) != name:
                    c.close()
                    self.conns[name].discard(c)
                    self.conn_key.pop(c, None)
            if not self.conns[name]:
                self.conns.pop(name, None)

    def audit(self, kind: str, member: Optional[str], **detail) -> None:
        self.store.audit(kind, member, **detail)
        log.info("%s %s %s", kind, member or "-", detail)

    def audit_noise(self, kind: str, member: Optional[str], ip: str, **detail) -> None:
        """Refusals anyone can cause without a key: one record per address and kind per minute, with a count —
        a stranger hammering the port must not fill the host's disk with audit rows and log lines."""
        now = time.time()
        last = self.noise.get((kind, ip))
        if last and now - last[0] < NOISE_EVERY:
            last[1] += 1
            return
        skipped = last[1] if last else 0
        self.noise[(kind, ip)] = [now, 0]
        if len(self.noise) > 10000:            # forget the oldest addresses
            for k in sorted(self.noise, key=lambda k: self.noise[k][0])[:5000]:
                self.noise.pop(k)
        self.audit(kind, member, ip=ip, **({"skipped": skipped} if skipped else {}), **detail)

    def allowed_source(self, ip: str, ranges: list[str]) -> bool:
        if not ranges:
            return True
        a = ipaddress.ip_address(ip)
        return any(a in ipaddress.ip_network(r, strict=False) for r in ranges)

    def factory(self):
        host = self

        class Server(asyncssh.SSHServer):
            def __init__(self):
                self.member: Optional[str] = None
                self.ip = "?"
                self.conn = None
                self.channels = 0
                self.counted = False                 # counted in host.per_ip (undone when the connection ends)
                self.candidate: Optional[tuple[str, str]] = None   # (member, key fingerprint) whose signature is checked

            def connection_made(self, conn):
                self.conn = conn
                self.ip = conn.get_extra_info("peername")[0]
                host.reload()
                cfg = host_config()
                if not host.allowed_source(self.ip, cfg.get("allow_from", [])):
                    host.audit_noise("reject_source", None, self.ip)
                    conn.close()
                elif host.per_ip[self.ip] >= MAX_CONN_PER_IP:
                    host.audit_noise("reject_too_many", None, self.ip)
                    conn.close()
                else:
                    host.per_ip[self.ip] += 1
                    self.counted = True
                    # failures are kept for allowed sources only, and dropped when old (refused sources must not grow it)
                    now = time.time()
                    recent = [t for t in host.fails.get(self.ip, []) if now - t < AUTH_FAIL_WINDOW]
                    if recent:
                        host.fails[self.ip] = recent
                    else:
                        host.fails.pop(self.ip, None)

            def connection_lost(self, exc):
                if self.counted:
                    host.per_ip[self.ip] -= 1
                    if host.per_ip[self.ip] <= 0:
                        del host.per_ip[self.ip]
                if self.member:
                    host.conns[self.member].discard(self.conn)
                host.conn_key.pop(self.conn, None)

            def begin_auth(self, username):
                return True

            def password_auth_supported(self):
                return False

            def kbdint_auth_supported(self):
                return False

            def public_key_auth_supported(self):
                return True

            def validate_public_key(self, username, key):
                # asyncssh calls this before checking the signature too, so nothing is recorded as a login here —
                # only in auth_completed. A registered key passes even when this address is blocked: failures from
                # someone else behind the same NAT must not lock members out.
                fp = key.get_fingerprint("sha256")
                name = host.keys.get(fp)
                info = host.members.get(name or "", {})
                ok = name is not None and name == username and host.allowed_source(self.ip, info.get("from", []))
                if ok:
                    self.candidate = (name, fp)
                elif len(host.fails.get(self.ip, [])) >= AUTH_FAIL_LIMIT:
                    host.audit_noise("reject_blocked", None, self.ip)
                    self.conn.close()
                else:
                    host.fails[self.ip].append(time.time())
                    host.audit_noise("auth_fail", username[:64], self.ip, key=fp)
                return ok

            def auth_completed(self):
                name, fp = self.candidate
                if self.counted:              # logged in: counted per member from here on
                    host.per_ip[self.ip] -= 1
                    if host.per_ip[self.ip] <= 0:
                        del host.per_ip[self.ip]
                    self.counted = False
                if len(host.conns[name]) >= MAX_CONN_PER_MEMBER:
                    host.audit_noise("reject_too_many", name, self.ip)
                    self.conn.close()
                    return
                self.member = name
                host.conns[name].add(self.conn)
                host.conn_key[self.conn] = fp
                host.audit("auth_ok", name, ip=self.ip)

            def connection_requested(self, dest_host, dest_port, orig_host, orig_port):
                who = self.member
                if who not in host.members:
                    raise asyncssh.ChannelOpenError(asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED, "not a member")
                if dest_host == "relay":
                    if self.channels >= MAX_CHANNELS_PER_CONN:
                        raise asyncssh.ChannelOpenError(asyncssh.OPEN_RESOURCE_SHORTAGE, "too many open calls")
                    self.channels += 1
                    server = self

                    async def relay(reader, writer):
                        try:
                            await serve_http(reader, writer, who, host.client)
                        except BrokenPipeError:
                            writer.close()
                        except Exception:
                            log.exception("relay channel error")
                            writer.close()
                        finally:
                            server.channels -= 1
                    return relay
                services = host_config().get("services", {})
                if dest_host in services and dest_host in host.members[who].get("services", []):
                    host.audit("forward_service", who, service=dest_host)
                    return lambda r, w: pipe_to_local(r, w, int(services[dest_host]))
                host.audit("deny_forward", who, dest=f"{dest_host}:{dest_port}")
                raise asyncssh.ChannelOpenError(asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED, "not allowed")
            # session_requested / server_requested (-R) / sftp: not implemented -> asyncssh refuses

        return Server


async def serve(listen_host: str, port: int) -> None:
    if not host_key_path().exists():
        raise SystemExit("호스트 키 없음 — 먼저 `claude-relay host init`")
    app = create_app(paths.host_dir())
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay", timeout=60)
    host = Host(client, app.state.store)
    server = await asyncssh.create_server(
        host.factory(), listen_host, port, server_host_keys=[str(host_key_path())],
        agent_forwarding=False, x11_forwarding=False, allow_scp=False, sftp_factory=None,
        login_timeout=20, keepalive_interval=30)

    async def watch_members():
        while True:
            await asyncio.sleep(2)
            host.reload()

    asyncio.get_running_loop().create_task(watch_members())
    host.audit("listen", None, addr=f"{listen_host}:{port}")
    print(json.dumps({"listening": f"{listen_host}:{port}"}), flush=True)
    await server.wait_closed()
