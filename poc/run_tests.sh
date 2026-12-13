#!/usr/bin/env bash
# Attacks the PoC server with the system OpenSSH client. Prints one PASS/FAIL line per case.
set -u
D=$(cd "$(dirname "$0")" && pwd)
W=${WORK:-$(mktemp -d)}   # must be a Linux filesystem: on /mnt/* (drvfs) keys are 0777 and OpenSSH refuses them
PY=${PY:-python}            # a python with asyncssh 2.24.2
PORT=18780
rm -rf "$W"; mkdir -p "$W"; cd "$W"
ssh-keygen -q -t ed25519 -N "" -f host_key
ssh-keygen -q -t ed25519 -N "" -f alice
ssh-keygen -q -t ed25519 -N "" -f mallory
python3 - <<EOF
import json
json.dump({"alice": {"pubkey": open("alice.pub").read().strip(), "services": [18767]}}, open("members.json","w"))
EOF
echo "[127.0.0.1]:$PORT $(cut -d' ' -f1,2 host_key.pub)" > known_hosts

# two local "services": 18767 allowed for alice, 18768 not allowed
mkdir -p s1 s2; echo allowed-service > s1/index.html; echo SECRET-service > s2/index.html
(cd s1 && exec python3 -m http.server 18767 --bind 127.0.0.1 >/dev/null 2>&1) & P1=$!
(cd s2 && exec python3 -m http.server 18768 --bind 127.0.0.1 >/dev/null 2>&1) & P2=$!

start_server() { "$PY" -W ignore "$D/server.py" "$W" $PORT "$1" 2>>server.err & SP=$!; sleep 1.5; }
stop_server() { kill $SP 2>/dev/null; wait $SP 2>/dev/null; }

SSH=(ssh -F /dev/null -p $PORT -o UserKnownHostsFile=$W/known_hosts -o StrictHostKeyChecking=yes
     -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=5 -o ExitOnForwardFailure=yes)
res() { if [ "$1" = ok ]; then echo "PASS  $2"; else echo "FAIL  $2   ($3)"; FAILED=1; fi; }
FAILED=0

start_server "127.0.0.0/8"
echo "--- listening sockets (ports 187xx) while server runs:"; ss -ltn | awk 'NR==1||/:187/'

# 1 unregistered key
out=$("${SSH[@]}" -i mallory alice@127.0.0.1 true 2>&1); [[ $out == *"Permission denied"* ]] && res ok "1 unregistered key rejected" || res no "1 unregistered key" "$out"
# 2 auth methods offered by server
out=$("${SSH[@]}" -v -i mallory alice@127.0.0.1 true 2>&1 | grep -m1 "Authentications that can continue"); [[ $out == *"continue: publickey"* && $out != *password* && $out != *keyboard* ]] && res ok "2 server offers publickey only: ${out##*: }" || res no "2 auth methods" "$out"
# 3 registered key but other username
out=$("${SSH[@]}" -i alice bob@127.0.0.1 true 2>&1); [[ $out == *"Permission denied"* ]] && res ok "3 alice key as user bob rejected" || res no "3 username spoof" "$out"
# 4 shell / exec
out=$("${SSH[@]}" -i alice alice@127.0.0.1 'echo SHELL-OPENED' 2>&1); [[ $out != *SHELL-OPENED* ]] && res ok "4 exec/shell refused: $(echo "$out"|tail -1)" || res no "4 shell" "$out"
out=$("${SSH[@]}" -tt -i alice alice@127.0.0.1 2>&1 </dev/null); [[ $out != *'$ '* ]] && res ok "4b interactive shell refused: $(echo "$out"|tail -1)" || res no "4b shell" "$out"
# 5 allowed: -L to relay (in-process handler, identity from key)
"${SSH[@]}" -i alice -N -L 28800:relay:80 alice@127.0.0.1 2>>ssh.err & T=$!; sleep 1.5
out=$(curl -s -m 3 http://127.0.0.1:28800/); [[ $out == "hello alice" ]] && res ok "5 -L relay works, identity='$out'" || res no "5 relay" "$out"
kill $T 2>/dev/null
# 6 allowed service 18767
"${SSH[@]}" -i alice -N -L 28801:127.0.0.1:18767 alice@127.0.0.1 2>>ssh.err & T=$!; sleep 1.5
out=$(curl -s -m 3 http://127.0.0.1:28801/); [[ $out == allowed-service ]] && res ok "6 -L permitted service works" || res no "6 service" "$out"
kill $T 2>/dev/null
# 7 not-permitted service 18768
"${SSH[@]}" -i alice -N -L 28802:127.0.0.1:18768 alice@127.0.0.1 2>>ssh.err & T=$!; sleep 1.5
out=$(curl -s -m 3 http://127.0.0.1:28802/ 2>&1); [[ $out != *SECRET* ]] && res ok "7 -L to non-permitted 18768 refused" || res no "7 forbidden service" "$out"
kill $T 2>/dev/null
# 8 dynamic (SOCKS) forwarding to forbidden target
"${SSH[@]}" -i alice -N -D 28803 alice@127.0.0.1 2>>ssh.err & T=$!; sleep 1.5
out=$(curl -s -m 3 --socks5-hostname 127.0.0.1:28803 http://127.0.0.1:18768/ 2>&1); [[ $out != *SECRET* ]] && res ok "8 -D SOCKS to forbidden target refused" || res no "8 socks" "$out"
out=$(curl -s -m 3 --socks5-hostname 127.0.0.1:28803 http://example.com/ 2>&1); [[ $out != *"Example Domain"* ]] && res ok "8b -D SOCKS to internet refused" || res no "8b socks internet" "$out"
kill $T 2>/dev/null
# 9 remote forwarding
out=$(timeout 8 "${SSH[@]}" -i alice -N -R 28804:127.0.0.1:18768 alice@127.0.0.1 2>&1); [[ $out == *"forwarding failed"* || $out == *"Error"* ]] && res ok "9 -R refused: $(echo "$out"|tail -1)" || res no "9 -R" "$out"
# 10 agent / X11 / sftp subsystem
out=$("${SSH[@]}" -A -i alice alice@127.0.0.1 'echo AGENT' 2>&1); [[ $out != *AGENT* ]] && res ok "10 -A session refused" || res no "10 agent" "$out"
out=$(sftp -F /dev/null -P $PORT -o UserKnownHostsFile=$W/known_hosts -o IdentitiesOnly=yes -o BatchMode=yes -i alice alice@127.0.0.1 <<<"ls" 2>&1); [[ $out != *"sftp>"* || $out == *"Connection closed"* ]] && res ok "10b sftp refused: $(echo "$out"|tail -1)" || res no "10b sftp" "$out"
# 11 wrong host key (MITM simulation)
echo "[127.0.0.1]:$PORT $(cut -d' ' -f1,2 alice.pub)" > bad_known
out=$(ssh -F /dev/null -p $PORT -o UserKnownHostsFile=$W/bad_known -o StrictHostKeyChecking=yes -o BatchMode=yes -i alice alice@127.0.0.1 true 2>&1); [[ $out == *"verification failed"* || $out == *"IDENTIFICATION HAS CHANGED"* || $out == *"mismatch"* ]] && res ok "11 host key mismatch -> client aborts" || res no "11 mitm" "$out"
stop_server

# 12 source range: allow only 10.0.0.0/8, connect from 127.0.0.1
start_server "10.0.0.0/8"
out=$("${SSH[@]}" -i alice alice@127.0.0.1 true 2>&1); [[ $out != *"Permission denied"* ]] && grep -q "REJECT source 127.0.0.1" server.log && res ok "12 source outside range closed before auth: $(echo "$out"|tail -1)" || res no "12 source range" "$out"
stop_server

# 13 member removed -> next connection denied
start_server "127.0.0.0/8"
echo '{}' > members.json; stop_server; start_server "127.0.0.0/8"
out=$("${SSH[@]}" -i alice alice@127.0.0.1 true 2>&1); [[ $out == *"Permission denied"* ]] && res ok "13 removed member rejected after restart" || res no "13 removal" "$out"
stop_server

kill $P1 $P2 2>/dev/null
grep -q "forward relay by alice" server.log && grep -q "forward service 18767 by alice" server.log \
  || echo "INCONCLUSIVE: positive cases (5, 6) did not get through, so the refusals above prove nothing"
echo "--- after: listening 187xx/288xx sockets:"; ss -ltn | awk '/:18[0-9]{3}|:28[0-9]{3}/' | wc -l
echo "--- server.log (tail)"; tail -25 server.log
echo "--- server.err (non-warning lines)"; grep -v -i -E "deprecat|PyCA|def __init__|pub:|priv:" server.err | tail -5
