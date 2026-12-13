"""PoC: app-embedded SSH server — public key only, no shell, only allowed forwards, source-range check.

Run: python server.py <workdir> <listen_port> <allowed_cidrs_comma>
Members are read from <workdir>/members.json: {"alice": {"pubkey": "...", "services": [18767]}}
"""
import asyncio, ipaddress, json, sys, time
from pathlib import Path

import asyncssh

WORK = Path(sys.argv[1]); PORT = int(sys.argv[2])
ALLOWED = [ipaddress.ip_network(c) for c in sys.argv[3].split(",")]
MEMBERS = json.loads((WORK / "members.json").read_text())
KEYS = {asyncssh.import_public_key(m["pubkey"]).get_fingerprint(): name for name, m in MEMBERS.items()}
LOG = WORK / "server.log"


def log(*a):
    with LOG.open("a") as f:
        f.write(time.strftime("%H:%M:%S ") + " ".join(map(str, a)) + "\n")


class Server(asyncssh.SSHServer):
    def __init__(self):
        self.member = None

    def connection_made(self, conn):
        self.conn = conn
        peer = conn.get_extra_info("peername")
        ip = ipaddress.ip_address(peer[0])
        if not any(ip in n for n in ALLOWED):
            log("REJECT source", peer[0])
            conn.close()  # before any auth
            return
        log("connect", peer[0])

    def begin_auth(self, username):
        return True

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        name = KEYS.get(key.get_fingerprint())
        ok = name is not None and name == username
        log("pubkey", username, key.get_fingerprint(), "->", name, "OK" if ok else "DENY")
        if ok:
            self.member = name
        return ok

    def connection_requested(self, dest_host, dest_port, orig_host, orig_port):
        who = self.member
        if dest_host == "relay":
            log("forward relay by", who)

            async def handler(reader, writer):
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    body = f"hello {who}\n"
                    writer.write(f"HTTP/1.0 200 OK\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode())
                    writer.write_eof()
                except Exception as e:  # PoC: surface handler errors in the log
                    log("relay handler error", type(e).__name__, e)
                    raise

            return handler
        if dest_host == "127.0.0.1" and dest_port in MEMBERS[who].get("services", []):
            log("forward service", dest_port, "by", who)
            return True
        log("DENY forward", dest_host, dest_port, "by", who)
        raise asyncssh.ChannelOpenError(asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED, "not allowed")
    # session_requested / server_requested not overridden -> asyncssh default: reject


async def main():
    await asyncssh.create_server(Server, "127.0.0.1", PORT, server_host_keys=[str(WORK / "host_key")])
    log("listening", PORT, "allowed", sys.argv[3])
    await asyncio.Future()


asyncio.run(main())
