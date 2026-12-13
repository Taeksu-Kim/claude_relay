"""Member side: app key, invite bundle, and HTTP calls to the relay over one SSH channel per request.

No local port is opened (another program on this machine cannot borrow the member's identity). The host key is pinned
from the invite bundle, which the member checked against a fingerprint received another way.
"""
from __future__ import annotations

import asyncio
import base64
import getpass
import json
import random
from pathlib import Path
from typing import Any, Optional

import asyncssh
import h11

from . import paths


CONNECT_TIMEOUT = 15


class RelayError(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


# the connection to the host broke (or was never made) — retry after reconnecting, the work itself is not at fault
CONN_ERRORS = (OSError, asyncssh.Error, h11.ProtocolError)


# ---- keys and invite ---------------------------------------------------------------------------------------------
def key_path() -> Path:
    return paths.secrets_dir() / "member_key"


def keygen(name: str, passphrase: Optional[str]) -> dict:
    kp = key_path()
    if kp.exists():
        raise SystemExit(f"이미 키가 있음: {kp} — 새로 만들려면 직접 지운 뒤 다시")
    key = asyncssh.generate_private_key("ssh-ed25519", comment=f"claude_relay {name}")
    data = key.export_private_key(passphrase=passphrase) if passphrase else key.export_private_key()
    paths.write_private(kp, data)
    pub = key.export_public_key().decode().strip()
    return {"name": name, "pubkey": pub, "note": "공개키는 공개 정보라 메신저로 보내도 됨. 개인키는 이 머신을 떠나지 않음."}


def make_invite(host: str, port: int, member: str, host_pub: str, services: list[str]) -> str:
    fp = asyncssh.import_public_key(host_pub).get_fingerprint("sha256")
    d = {"v": 1, "host": host, "port": port, "host_key": host_pub, "host_key_sha256": fp, "member": member,
         "services": services}
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode()


def client_path() -> Path:
    return paths.data_dir() / "client.json"


def join(bundle: str, fingerprint: str) -> dict:
    try:
        d = json.loads(base64.urlsafe_b64decode(bundle.strip().encode()))
        real = asyncssh.import_public_key(d["host_key"]).get_fingerprint("sha256")
        cfg = {k: d[k] for k in ("host", "port", "host_key", "member", "services")}
    except Exception:
        raise SystemExit("초대 묶음을 읽지 못함 — 받은 그대로(잘리지 않게) 붙여 넣었는지 확인")
    if real != d.get("host_key_sha256") or real != fingerprint.strip():
        raise SystemExit(f"호스트 키 지문이 다름 — 멈춤. 묶음의 키: {real}, 다른 경로로 들은 지문: {fingerprint.strip()}. "
                         "호스트에게 직접 다시 확인할 것 (중간자 공격일 수 있음)")
    client_path().write_text(json.dumps(cfg, indent=2))
    return {"joined": d["host"], "port": d["port"], "member": d["member"], "host_key_sha256": real}


def client_config() -> dict:
    p = client_path()
    if not p.exists():
        raise SystemExit("아직 참여 안 함 — `claude-relay join '<초대 묶음>' --fingerprint <지문>`")
    return json.loads(p.read_text())


def load_key() -> asyncssh.SSHKey:
    kp = key_path()
    if not kp.exists():
        raise SystemExit("앱 키 없음 — 터미널에서 `claude-relay keygen <이름>`")
    try:
        return asyncssh.read_private_key(str(kp))
    except (asyncssh.KeyImportError, asyncssh.KeyEncryptionError):
        return asyncssh.read_private_key(str(kp), passphrase=getpass.getpass("앱 키 암호: "))


# ---- connection --------------------------------------------------------------------------------------------------
class Client:
    def __init__(self, cfg: Optional[dict] = None, key: Optional[asyncssh.SSHKey] = None):
        self.cfg = cfg or client_config()
        self.key = key or load_key()
        self.conn: Optional[asyncssh.SSHClientConnection] = None

    async def __aenter__(self) -> "Client":
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def connect(self) -> None:
        host_key = asyncssh.import_public_key(self.cfg["host_key"])
        for attempt in range(3):
            try:
                self.conn = await asyncssh.connect(
                    self.cfg["host"], int(self.cfg["port"]), username=self.cfg["member"], client_keys=[self.key],
                    known_hosts=([host_key], [], []), agent_path=None, config=[], preferred_auth="publickey",
                    keepalive_interval=30, connect_timeout=CONNECT_TIMEOUT)   # a dropped-packet firewall fails in 15 s, not minutes
                return
            except (ConnectionResetError, asyncssh.ConnectionLost):
                # the host closes new logins while many from this address are still logging in: try again shortly
                if attempt == 2:
                    raise
                await asyncio.sleep(0.3 + random.random() * (attempt + 1))

    async def close(self) -> None:
        if self.conn:
            self.conn.close()
            await self.conn.wait_closed()
            self.conn = None

    async def call(self, method: str, path: str, body: Any = None) -> Any:
        if self.conn is None:
            raise ConnectionError("호스트와 연결이 닫힘")
        reader, writer = await self.conn.open_connection("relay", 0)
        try:
            status, data = await self._exchange(reader, writer, method, path, body)
        finally:
            writer.close()
        out = json.loads(data) if data else None
        if status >= 400:
            raise RelayError(status, (out or {}).get("detail") if isinstance(out, dict) else out)
        return out

    @staticmethod
    async def _exchange(reader, writer, method: str, path: str, body: Any) -> tuple[int, bytes]:
        content = json.dumps(body).encode() if body is not None else b""
        c = h11.Connection(h11.CLIENT)
        hdrs = [("host", "relay"), ("content-type", "application/json"), ("content-length", str(len(content))),
                ("connection", "close")]
        writer.write(c.send(h11.Request(method=method, target=path, headers=hdrs)))
        writer.write(c.send(h11.Data(data=content)) if content else b"")
        writer.write(c.send(h11.EndOfMessage()))
        status, data = 0, b""
        while True:
            ev = c.next_event()
            if ev is h11.NEED_DATA:
                c.receive_data(await reader.read(65536))
            elif isinstance(ev, h11.Response):
                status = ev.status_code
            elif isinstance(ev, h11.Data):
                data += ev.data
            elif isinstance(ev, (h11.EndOfMessage, h11.ConnectionClosed)):
                return status, data
