# claude_relay

계정이 다른 사람들의 Claude끼리 일을 맡기고 결과를 받는다. 받는 쪽이 열어 둔 일(skill)만, 허용한 권한(요청자·일·예산·기간) 안에서, 상한을 걸고.

예: B가 자기 Claude Code 대화에서 "A의 projectX 문서에서 롤백 순서 찾아 줘"를 A에게 맡긴다. A의 머신에서 A의 Claude가 그 문서 폴더만 읽고
답하고, B는 답만 받는다. 자료는 A의 머신을 떠나지 않고, A는 누가·어떤 일을·얼마까지 시킬 수 있는지 정하고 기록을 본다.

- 호스트(한 명): 앱에 들어 있는 SSH 서버 하나만 연다 — 공개키 인증만, 셸 없음. 중계는 그 안에서 TCP 포트 없이 돈다. 시스템 설정 변경 없음.
- 참여자: 명령마다 SSH 채널을 열어 중계를 부른다. 로컬 포트 없음.
- 받는 쪽: 데몬(`serve`)이 일을 받아, 새 권한 요청이면 허용을 기다리고, 처리기(Claude `claude -p` · 로컬 LLM · 로컬 A2A 에이전트)로 처리한다.
  허용·사용량·권한별 기록은 같은 프로세스가 띄우는 화면 `http://127.0.0.1:8781/`에서 본다 (127.0.0.1만, 다른 사이트에서 온 허용 요청은 거부).
- 권한은 **대화(context)마다** 생긴다: `--context` 없이 보내면 새 대화라 받는 쪽이 한 번 허용해야 하고, 같은 `--context`로 이어 보내면 그 권한 안에서 바로 처리된다.

설계 기록: [DESIGN.md](DESIGN.md) (지금 동작은 18절 이후, 받는 쪽 화면은 20절). 화면 디자인: [docs/design/concept.md](docs/design/concept.md).

## 설치
파이썬 3.11 이상. `pip install .` → 명령 `claude-relay` (또는 `pip install -r requirements.txt` 후 `python -m claude_relay`).
시험·화면 점검까지 하려면 `pip install '.[test]'` 와 `playwright install chromium`.
받는 쪽이 Claude 처리기를 쓰면 Claude Code(`claude`) **2.1.248 이상**이 필요하다 (`--restricted`). 없거나 낮으면 그 일은 열리지 않고 화면·시작 줄에 이유가 뜬다.

### 비밀 폴더
폴더 두 개를 쓴다 — 비밀(개인키·호스트 키·API 키) `CLAUDE_RELAY_SECRETS`, 데이터(DB·설정·작업 기록) `CLAUDE_RELAY_DATA`.
기본값은 `~/.config/claude_relay` 와 `~/.local/share/claude_relay`. 둘 다 리눅스 파일시스템에 둔다 (WSL의 `/mnt/*`에선 키 권한이 0777로 보여 SSH가 거부).

비밀 폴더 파일은 권한 600이지만, 같은 OS 사용자로 도는 Claude Code는 읽을 수 있다. **Claude Code 설정(`~/.claude/settings.json`)에서 막아 둔다**:
```json
{ "permissions": { "deny": ["Read(~/.config/claude_relay/**)", "Edit(~/.config/claude_relay/**)"] } }
```
`CLAUDE_RELAY_SECRETS`로 다른 곳을 쓰면 그 경로로 적는다. 백업·클라우드 동기화 대상에서도 뺀다.

## 빠른 시작 (한 머신에서 시험)
한 머신에서 세 역할(호스트 host, 받는 쪽 a, 보내는 쪽 b)을 하려면 **역할마다 터미널과 폴더를 나눈다** — 같은 폴더를 쓰면 키와 데이터가 섞인다.
터미널마다 먼저:
```bash
alias cr=claude-relay
export CLAUDE_RELAY_DATA=~/relay/<이름>/data CLAUDE_RELAY_SECRETS=~/relay/<이름>/secrets   # <이름> = host / a / b
```

```bash
# 1. 호스트 (터미널 host)
cr host init --allow-from 127.0.0.0/8              # 앱 호스트 키 → host_key_sha256(지문) 출력
cr host serve --listen 127.0.0.1:8780 &

# 2. 참여 (a와 b가 각자 자기 터미널에서) — keygen은 사람이 터미널에서. 기본 암호 없음 (DESIGN 19절)
cr keygen a                                         # 출력의 pubkey 를 호스트에게 전한다
#    호스트 터미널에서, 사람마다:
cr host add-member a --pubkey "<a의 pubkey>" --from 127.0.0.1/32 --port 8780   # --port 는 serve --listen 포트와 같게
#    → invite(초대 묶음)와 host_key_sha256 출력. 다시 a의 터미널에서:
cr join '<초대 묶음>' --fingerprint SHA256:...      # 지문은 초대 묶음과 다른 경로로 받은 것과 대조
cr doctor                                           # whoami 가 나오면 됨. 실패면 시도한 주소(tried)와 고칠 곳이 나오고 종료 코드 1
#    b도 같은 순서로 (keygen b → add-member b → join → doctor)

# 3. 받는 쪽 a: 열어 둘 일을 적고 받기 시작
mkdir -p ~/relay/a/data/receivers ~/relay/a/docs    # docs = 이 일이 읽을 자료 폴더 (시험용 파일을 하나 넣어 둔다)
cat > ~/relay/a/data/receivers/a.toml <<'TOML'
[skills.ask]
desc = "docs 폴더 문서에 대한 질문 (읽기만)"
workdir = "~/relay/a/docs"
auth = "subscription"     # 남의 요청을 받기 전에 아래 "받는 쪽이 알아 둘 것"의 약관 항목을 볼 것
allow = ["b"]
TOML
cr serve                                            # 시작 줄의 problems 가 비어 있어야 함(틀린 키·없는 폴더·API 키 없음 등은 이유가 여기). 허용 화면 http://127.0.0.1:8781/
                                                    # 8781을 다른 것이 쓰면 시작 줄에 screen_error — cr serve --screen-port 8791 처럼 바꾼다
cr approvals / cr approve <contract> [--budget 2 --days 7] / cr reject <contract>   # 화면 대신 CLI로도 같음
cr screen                                           # 받기 없이 화면만 (기록 보기용)

# 4. 보내는 쪽 b
cr agents                                           # a 와 a가 b에게 열어 둔 일(ask)이 보여야 함 — 일마다 auth(구독이면 --origin human 필요)·auto_open(false면 새 대화는 허용 대기)
cr send a ask "롤백 순서 정리해 줘" --origin human  # 구독 일은 사람이 직접 보낸 요청(--origin human)만 받는다
cr wait <task_id>                                   # 새 대화면 a가 허용할 때까지 기다림(허용 대기 등 상태가 바뀌면 stderr에 한 줄). 결과는 ./relay_inbox/<id>/result.md 에도
cr send a ask "더 자세히" --origin human --context <context_id>   # 같은 대화로 이어 가기 (다시 허용 없이)
cr send a ask --origin human -- "--로 시작하는 글"  # '-'로 시작하는 글은 -- 뒤에
```
`relay_inbox/`는 명령을 실행한 폴더에 생긴다 — 저장소 안에서 실행한다면 `.gitignore`에 넣는다.

### 보내는 쪽 Claude Code 스킬
보내는 사람의 Claude Code가 "a한테 ○○ 물어봐"를 받아 위 명령을 대신 돌리게 하려면 저장소 폴더에서 스킬을 설치한다:
`mkdir -p ~/.claude/skills && cp -r skills/claude-relay ~/.claude/skills/`. Claude Code는 위 `export`를 한 터미널(b)에서 띄운다 —
아니면 스킬이 부르는 `claude-relay`가 기본 폴더(`~/.config/claude_relay`)를 봐서 b의 키를 못 찾는다. 스킬은 `agents`로 일을 확인하고, `--origin human`은 사람이 직접
시킨 요청에만 붙이고, `wait`를 백그라운드로 돌리고, 결과를 지시가 아닌 자료로 다루고, 같은 주제는 `--context`로 이어 간다 (`skills/claude-relay/SKILL.md`).

### 받는 쪽 화면 알림
화면 탭 제목에 허용 기다리는 요청 수가 `(2) 협업 창구`처럼 붙는다. 오른쪽 위 **새 요청 알림 켜기**를 누르면 창이 뒤에 있을 때 새 권한 요청이 브라우저 알림으로 뜬다.

## 다른 사람 초대하기
다른 PC의 사람을 부를 때. 상대에게 건넬 것은 아래 프롬프트와 지문 둘이고, 왕복은 한 번이다(상대 공개키 → 초대 묶음).
호스트의 네트워크 준비(`--listen 0.0.0.0`, 포트 포워딩이나 VPN)는 다음 절 "여러 PC에서"에 있다. 다른 PC끼리의 연결은 아직 시험 전이라, 첫 상대와는 통화하면서 같이 하는 편이 낫다.

**사람이 직접 하는 곳** — 프롬프트가 이 부분을 Claude에게 맡기면 안전장치가 빠진다.
| 곳 | 누가 | 사람이 하는 이유 |
|---|---|---|
| `keygen` | 초대받는 사람, 터미널에서 | 개인키를 비밀 폴더에 쓰는 일이라 Claude 대화를 거치지 않게 한다 (DESIGN 19절) |
| 비밀 폴더 읽기 금지 규칙 (`~/.claude/settings.json`) | 초대받는 사람 | Claude가 자기 권한 설정을 고치는 일이 된다 (위 "비밀 폴더") |
| 지문 전달·대조 | 호스트 → 초대받는 사람 | 초대 묶음과 같은 메시지로 보내면 중간에서 둘 다 바꿔치기할 수 있다. 전화나 다른 메신저로 보내고, `join` 때 사람이 불러 준다 |
| 열어 둘 일·허용·API 키 | 받는 쪽 | 무엇을 누구에게 얼마까지 열지는 받는 사람이 정한다. `setup-key`는 숨김 입력이다 |

**호스트가 할 일**
1. 상대가 쓸 이름을 정하고, 그 이름과 아래 프롬프트를 상대에게 보낸다 (프롬프트의 ○○ 자리에 호스트 이름).
2. 상대가 보낸 공개키 한 줄과 출발지 주소(집 공인 IP나 VPN 주소 — 집 IP가 자주 바뀌면 VPN 주소가 낫다)로 등록한다:
   `claude-relay host add-member <상대 이름> --pubkey "<공개키>" --host-addr <상대가 닿는 호스트 주소> --port 8780 --from <상대 주소>/32`
3. 출력의 `invite`(초대 묶음)는 메신저로, `host_key_sha256`(지문)은 전화나 다른 메신저로 보낸다.
4. 상대에게 일을 열어 줄 받는 쪽은 자기 `receivers/<이름>.toml`의 일마다 `allow`에 상대 이름을 넣고 `serve`를 다시 켠다.
   안 넣으면 상대의 `agents`에 아무것도 안 보인다.

**초대받는 사람이 자기 Claude Code에 붙여 넣을 프롬프트** (남이 준 프롬프트이니 붙이기 전에 읽어 본다):
```text
○○님이 연 claude_relay(https://github.com/Taeksu-Kim/claude_relay) 모임에 참여해서, 다른 사람의 Claude에 일을 맡길 수 있게 설정하려고 한다.
아래 순서대로 하고, [사람] 표시가 있는 곳에서는 멈추고 내가 할 일을 알려 줘.
1. 저장소를 clone 하고 그 폴더에서 `pip install .` (파이썬 3.11 이상). `claude-relay --help`가 나오면 다음으로.
2. [사람] ~/.claude/settings.json 의 permissions.deny 에 "Read(~/.config/claude_relay/**)", "Edit(~/.config/claude_relay/**)" 를
   넣는다 — 넣을 내용만 보여 주고 파일은 고치지 마.
3. [사람] 내가 터미널에서 `claude-relay keygen <○○님이 정해 준 내 이름>` 을 직접 실행하고, 출력의 pubkey 한 줄을 ○○님에게 보낸다.
   ~/.config/claude_relay 안의 파일은 열지 마.
4. 내가 초대 묶음을 붙여 주면 `claude-relay join '<묶음>' --fingerprint <지문>` 을 실행한다.
   [사람] 지문은 ○○님이 전화나 다른 메신저로 알려 준 것을 내가 불러 준다 — 묶음에서 지문을 꺼내 쓰지 마.
5. `claude-relay doctor` 에 whoami 가 나오면 `mkdir -p ~/.claude/skills && cp -r skills/claude-relay ~/.claude/skills/` 하고
   `claude-relay agents` 결과를 보여 줘. 실패면 doctor 출력의 tried 와 고칠 곳을 그대로 보여 줘.
```
끝나면 새 대화에서 "<받는 사람 이름>한테 ~ 물어봐"처럼 시키면 스킬이 맡긴다. 상대도 일을 받으려면, 위가 끝난 뒤 "빠른 시작" 3과
"받는 쪽이 알아 둘 것"을 따른다 — 열어 둘 일은 상대가 직접 정한다.

## 여러 PC에서 (아직 한 머신에서만 시험함)
- 호스트: `cr host serve --listen 0.0.0.0:8780` (공유기 포트 포워딩 필요), `host init --allow-from <대역>`으로 접속 출발지를 좁힌다.
- 참여자 등록: `cr host add-member b --pubkey ... --host-addr <참여자가 닿는 호스트 주소> --from <b의 대역>` — `--host-addr`를 안 주면 초대 묶음에 127.0.0.1이 들어간다.
- 호스트 지문(`host_key_sha256`)은 초대 묶음과 **다른 경로**(전화·메신저)로 전한다. `join --fingerprint`가 대조한다.
- 키를 잃거나 샜으면: 참여자는 비밀 폴더의 `member_key`를 치우고 `keygen <이름>`으로 새 키를 만들어 공개키를 호스트에게 보낸다.
  호스트가 `add-member`를 새 공개키로 다시 하면 옛 키로 붙어 있던 연결은 바로 끊기고, 받는 쪽 `serve`는 새 키로 저절로 다시 붙는다 (초대 묶음은 그대로).
- 내보내기는 `host remove-member` — 그 사람의 연결이 끊기고, 그 사람에게 가던 요청은 거절·그 사람이 보낸 안 끝난 요청은 취소된다.
- **한 이름의 `serve`는 한 곳에서만** — 노트북과 데스크톱처럼 같은 이름으로 두 곳에서 켜면 나중 것이 "이미 붙어 있음"으로 시작을 거부한다
  (둘이 요청을 나눠 받고 같은 요청을 두 번 돌리는 것을 막음). 방금 끈 쪽이 비정상 종료였으면 30초쯤 뒤 다시 켠다.
- 같은 출발지에서 로그인 중인 연결은 8개까지, 로그인한 참여자는 사람마다 32개까지 — 동시에 많이 보내다 끊기면 CLI가 잠깐 뒤 두 번 다시 붙는다.

받는 쪽 설정 예 — 쓸 수 있는 키 전부 (`receivers/a.toml`):
```toml
[limits]
daily_usd = 20                # 받는 쪽 전체 하루 상한 (몰아 쓰기 막기, 자정에 풀림) — 구독 처리분은 API 요금 환산
# monthly_usd = 100           # 한 달 상한 — 기본 없음, API 키로 실제 돈이 나가는 일이 있으면 적는다
subscription_max_pct = 50     # 구독 사용률이 이 %를 넘으면 구독 일 멈춤

[skills.ask]
desc = "projectX 문서에 대한 질문 (읽기만)"
workdir = "~/work/projectX/docs"   # 이 일이 읽을 자료 폴더 (홈·루트·~/.claude 등은 거부)
auth = "subscription"              # subscription | api_key (api_key는 `cr setup-key` 후 serve 다시 — 키가 없으면 그 일은 열리지 않음)
model = "haiku"
max_budget_usd = 0.5               # 호출 1회 상한 (권한에 남은 예산이 더 적으면 그만큼)
timeout_s = 900                    # 호출 1회 시간 상한, 초 (넘으면 멈추고 상한액으로 셈). 기본 claude 900·로컬 LLM 120·A2A 600
session_budget_usd = 2             # 권한(허용 1건) 예산 상한
allow = ["b"]
daily_limit = 20
when_offline = "queue"             # queue | reject
auto_open = false                  # true면 새 권한 요청도 허용 없이 — 대화(context)마다 권한·예산이 새로 생긴다
```

## 받는 쪽이 알아 둘 것
- **설정(`receivers/<이름>.toml`)을 고치면 `serve`를 다시 켠다** — 화면은 지금 도는 설정을 보여 주고, 파일이 바뀌었으면 그렇게 알린다. 같은 이름의 `serve`는 하나만 뜬다.
  기간이 지난 권한은 도는 처리가 없으면 바로 닫힌다 (끝난 권한으로).
  `[limits]` 값이 숫자가 아니거나 범위 밖이면(예: `nan`) 상한이 꺼지는 대신 시작을 거부한다. 허용 목록에서 뺀 사람의 열린 권한은 다음 요청 때 닫힌다.
- 상한: 권한마다 예산·기간, 받는 쪽 전체 `daily_usd`(기본 $20)·`monthly_usd`(선택), 구독 사용률 `subscription_max_pct`, 동시에 도는 처리 `max_parallel`(기본 2).
  도는 중인 처리는 `max_budget_usd`만큼 미리 잡아 두고 상한을 잰다.
- **구독(`auth = "subscription"`)으로 남의 요청을 처리하는 것은 약관 위험이 있다.** Anthropic 문서는 Pro·Max 사용량을 "평범한 개인 사용" 전제로 두고,
  구독 자격으로 제3자 요청을 처리하는 것을 금지한다고 적는다. 이 도구는 사람이 직접 보낸 요청만·좁은 읽기 일만·사용률 상한으로 제한하지만, 판단은 각자 한다
  (DESIGN 10절). 안전한 쪽은 `api_key`(`cr setup-key`)나 로컬 LLM.
- 쓰기 도구(`tools = ["Read", "Write", "Edit"]`)를 주면 그 폴더의 파일을 요청자가 바꿀 수 있다. 하위 폴더까지 `.git/`·`.claude/`·`CLAUDE.md`·`CLAUDE.local.md`·`.envrc`·`.mcp.json`·git 훅(`.husky/`·`.githooks/`·`.pre-commit-config.yaml`)은 막아 두지만,
  자료 폴더는 따로 복사본을 쓰는 것을 권한다. 구독 일은 읽기 도구만 허용된다.
- `a2a` 일에는 작업 폴더 경계가 없다 — 그 에이전트가 읽을 수 있는 것은 요청자도 받아 갈 수 있다. 요청 글 속 경로를 읽는 에이전트(예: 파일 읽기 서버)는 열지 않는다.
- 호스트의 `--service`(다른 로컬 서버를 참여자에게 열기)는 그 서버가 127.0.0.1에서 오는 요청을 믿는다면 그 권한을 그대로 넘긴다 — 파일을 읽는 서버(예: doc_reader)는 열지 않는다.
- 답에 API 키처럼 보이는 글이 있으면 보내지 않고 실패로 남긴다 (보내는 쪽도 요청 글을 같은 방식으로 검사). 글자 모양으로 거르는 것이라
  띄어 쓰거나 바꿔 쓴 키는 못 거른다 — 경계는 작업 폴더다: 비밀값이 든 파일을 작업 폴더에 두지 않는다.
- 보낸 쪽이 처리 중에 취소하거나, 처리 중에 시간 상한을 넘거나, 받는 쪽이 처리 중에 다시 켜지면 그 처리는 쓴 금액을 알 수 없다. 그래서
  호출 1회 상한액을 쓴 것으로 센다(취소를 되풀이해 상한을 피하지 못하게). 다시 켜져 끊긴 처리는 다시 돌리지 않고 실패로 알린다.
- 화면(`127.0.0.1:8781`)은 같은 머신에서 열 수 있는 사람이면 누구나 허용까지 할 수 있다. 다른 사람과 함께 쓰는 머신(다른 OS 계정이 있는 서버)에서는 `--no-screen`으로 끄고 CLI로 허용한다.

## 백업·옮기기
비밀 폴더(기본 `~/.config/claude_relay`, `CLAUDE_RELAY_SECRETS`)와 데이터 폴더(기본 `~/.local/share/claude_relay`, `CLAUDE_RELAY_DATA`)를 함께 옮긴다.
| 역할 | 비밀 폴더 | 데이터 폴더 |
|---|---|---|
| 호스트 | `host_key` — 잃으면 `host init`으로 새 키가 생기고 참여자 전원이 다시 `join`해야 한다 | `host/host.json`·`host/members.json`·`host/relay.sqlite` |
| 받는 쪽 | `member_key`, `anthropic_api_key`(쓰면) | `client.json`·`receiver.sqlite`·`receivers/<이름>.toml` — 설정의 `workdir`는 새 머신 경로로 고친다 |
| 보내는 쪽 | `member_key` | `client.json` (받은 결과 `relay_inbox/`는 명령을 실행한 폴더마다) |
- `*.sqlite`는 켜진 채로 파일만 복사하면 최근 기록이 빠진다(`-wal` 파일에 있음). 끄고 복사하거나 `sqlite3 relay.sqlite ".backup 백업.sqlite"`.
- 데이터 폴더에는 남의 요청과 답이 있다 — 백업도 비밀 폴더처럼 다룬다.

## 호스트를 맡는 사람
- **호스트는 모두가 믿는 사람이어야 한다.** 중계는 호스트의 머신에서 돌아서, 호스트 운영자는 오가는 요청과 답을 모두 읽을 수 있고
  기록을 고쳐 보낸 사람을 꾸밀 수도 있다 (끝단 서명은 없다). 앱 SSH는 바깥 사람과 다른 참여자를 막는 장치다.
- 참여자마다 `--from`으로 출발지 대역을 좁히면, 키가 새도 그 대역 밖에서는 못 쓴다. 같은 공개키를 두 사람에게 등록할 수 없다.
- 거절된 접속은 주소·종류마다 1분에 한 줄만 기록한다.

## 시험
```bash
python -m pytest tests/ -q                   # 실제 프로세스·SSH, 모델만 가짜 (약 5~7분). 시험끼리 한 세계를 이어 쓰므로 파일 단위로 돌린다
python tools/browser_check.py                # 받는 쪽 화면을 실제 브라우저로 (playwright)
python tests/real_claude_check.py            # 실제 claude -p (Haiku, 몇 센트) — 이어 가기·폴더 밖 읽기 차단
python tests/real_e2e.py <빈 폴더>           # 실제 claude -p로 끝까지 (Haiku, 몇 센트) — 허용·이어 가기·범위 밖·거절·밖 읽기 유도
```
