# MCP 칠판 하네스 — 1·2·3단계와 4단계 준비 (칠판 · 툴 8개 · 감독 · 훅 · 프로젝트에 붙이기 · 가짜 시험)

서브에이전트끼리는 칠판 MCP 서버를 통해서만 주고받고, 메인 세션에는 한 줄로 보고한다.
메인 세션 context가 60%를 넘으면 돌던 서브에이전트는 하던 단위만 끝내고 handoff 한 줄을 남긴 뒤 멈춘다.
모두 멈추면 감독 프로그램이 새 세션을 열고, 새 세션은 칠판을 읽고 이어간다. 사람은 질문에 답할 때만 끼어든다.

이 폴더는 그중 1~3단계와 4단계 준비다.

- 1단계: 칠판 MCP 서버와 툴 8개. 진짜 Claude 대신 가짜 에이전트와 가짜 일 3개로 시험한다.
- 2단계: 감독 프로그램. Claude Agent SDK로 메인 세션을 열고 닫으며, context 사용률이 문턱을 넘으면 교대시킨다.
  가짜 메인 세션(context 사용률이 가짜로 오른다)으로 시험하고, 진짜 SDK는 연결 확인만 한다.
- 3단계: 교대 규칙 훅. 감독이 여는 SDK 세션의 Python 콜백으로, 세션 안에서 교대 규칙을 지킨다.
  가짜 에이전트·가짜 메인 세션이 같은 훅 함수를 부르고, 진짜 SDK는 서브에이전트 안에서 훅이 불리는지만 확인한다.
- 4단계 준비: 프로젝트에 붙이기(`--project`). 세션 cwd는 프로젝트이고 일 목록·칠판·지시문은 프로젝트 밖 `<프로젝트>-relay/`에 둔다.
  build·review 지시문, 역할 나누기(PreToolUse), 시간 한도(턴 끊기)를 더했다. 모두 가짜로 시험했고 진짜 실행은 아직이다.

설계 문서: `../claude_2005-mcp-relay-design.md` (4단계 준비는 9장)

## 준비

| | macOS | Windows (PowerShell) |
|---|---|---|
| 가상환경 | `python3.11 -m venv .venv` | `py -3.11 -m venv .venv` |
| 설치 | `.venv/bin/pip install -r requirements.txt` | `.venv\Scripts\pip install -r requirements.txt` |
| 시험 | `.venv/bin/python -m unittest discover -s tests -v` | `.venv\Scripts\python -m unittest discover -s tests -v` |
| 감독 데모(가짜) | `.venv/bin/python supervisor.py --fake rotation` | `.venv\Scripts\python supervisor.py --fake rotation` |
| SDK 연결 확인 | `.venv/bin/python sdk_session.py` | `.venv\Scripts\python sdk_session.py` |
| 훅 연결 확인 | `.venv/bin/python sdk_session.py --hooks` | `.venv\Scripts\python sdk_session.py --hooks` |
| 1단계 데모 | `.venv/bin/python fake_main.py` | `.venv\Scripts\python fake_main.py` |
| (4단계) 프로젝트 점검 | `.venv/bin/python supervisor.py --project <폴더> --dry-run` | `.venv\Scripts\python supervisor.py --project <폴더> --dry-run` |
| (4단계) 연결 확인 | `.venv/bin/python project_check.py` | `.venv\Scripts\python project_check.py` |
| (4단계) 진짜 실행 | `.venv/bin/python supervisor.py --project <폴더>` | `.venv\Scripts\python supervisor.py --project <폴더>` |
| 칠판 현황 대시보드 | `.venv/bin/python dashboard.py --board <칠판 폴더>` → http://127.0.0.1:8765 | `.venv\Scripts\python dashboard.py --board <칠판 폴더>` |

- Python 3.10 이상이 필요하다(mcp 조건). macOS 기본 `/usr/bin/python3`(3.9)로는 안 된다.
- mcp는 1.x로 고정한다(`mcp<2`). claude-agent-sdk는 mcp 2.x도 받으므로 이 고정이 꼭 있어야 한다.
- claude-agent-sdk(0.2.179로 시험)는 Claude Code CLI를 함께 깔아 준다(약 300MB). 연결 확인은 Claude 로그인이 필요하고
  토큰이 조금 든다(haiku로 연결 확인 $0.001 안팎, 훅 연결 확인은 작은 서브에이전트를 하나 띄워 $0.002 안팎).
  4단계 연결 확인(`project_check.py`)은 시나리오 둘(A 60% 교대 · B 하던 단위)에서 세션 여럿과 서브에이전트를 띄운다(haiku, 세션마다 $1 한도).
  A는 메인 시스템 프롬프트에 채움 글이 들어가 메인 호출마다 5만 토큰 안팎을 읽는다(캐시).
  가짜 시험과 데모, `--dry-run`은 토큰을 쓰지 않는다.
- 경로는 모두 `pathlib`, 파일은 모두 UTF-8로 읽고 쓴다. 잠금은 macOS·Linux에서 `fcntl`, Windows에서 `msvcrt`를 쓴다.
  Windows에서는 아직 돌려 보지 않았다.

## 파일

| 파일 | 하는 일 |
|---|---|
| `board.py` | 칠판의 규칙과 저장. 툴 8개의 본체, 감독용 함수 4개(`peek` · `release_claims` · `close_session` · `note`), 훅용 함수 2개(`bind_agent` · `agent_units`). 감독용·훅용은 MCP 툴이 아니다. MCP 없이 돈다. 명령줄 `init` · `show` · `drain on/off` |
| `board_server.py` | 칠판 MCP 서버(stdio). 툴 8개가 `board.py`의 같은 이름 함수를 부른다 |
| `hooks.py` | 교대 규칙 훅 4개(PreToolUse · PostToolUse · SubagentStop · Stop). 판단은 "훅 입력 dict → 출력 dict" 함수이고, `sdk_hooks()`가 이것을 SDK 콜백으로 감싼다. (4단계) `role_split`: roles를 넘기면 PreToolUse가 역할 나누기까지 한다 |
| `supervisor.py` | 감독 프로그램. 메인 세션을 열고, context가 문턱을 넘으면 `drain.flag`를 만든다. 턴이 끝날 때마다 칠판을 보고 교대 · 끝 · 다시 보내기 · 사람 질문 · 잡힌 단위 정리를 한다(3단계부터는 훅을 넘긴 경우의 안전망). (4단계) 시간 한도로 턴을 끊고, `--project`로 프로젝트에 붙는다 |
| `relay.py` | (4단계) 프로젝트에 붙이기: relay 폴더 찾기, `relay.json` 읽기, 지시문 합치기(칠판 규칙 + 프로젝트 규칙), 서브에이전트 정의, 실행 전 점검(`--dry-run`) |
| `project_check.py` | (4단계) 연결 확인: 장난감 프로젝트(`runs/project-check/`)에 붙여 진짜 Claude로 끝까지 돈다(토큰이 든다). A. 60% 교대: 문턱 60% 그대로, 창을 10만 토큰으로 줄이고 메인 시스템 프롬프트에 채움 글을 넣어 54% 안팎에서 시작 → 메인 context가 진짜로 60%를 넘을 때 감독이 교대시키고 새 세션이 잇는지. B. 하던 단위 끝내고 멈춤: 스킬 미리 넣기 · 허용 규칙 · 서브에이전트 안의 프로젝트 훅 · 역할 나누기 · 일하는 도중의 교대 · 백그라운드 끔. 판정은 파일과 기록으로 한다 |
| `dashboard.py` | 칠판 현황을 브라우저로 본다(127.0.0.1, 5초마다 새로 읽음). 칠판은 읽기만 한다(`load` · `peek` · `read_log`): 완료 수 · 도는 단위 · 칠판의 다음 답 · 질문과 답 · 일마다 회차별 handoff와 판정 · 세션 한 줄 · 최근 기록 · 사용 한도 기다림 · 교대 표시. 감독과 따로 도는 프로세스다 |
| `agents/build.md` · `agents/review.md` | (4단계) 서브에이전트 지시문의 칠판 규칙 쪽(모든 프로젝트 공통). 프로젝트 규칙은 relay 폴더의 같은 이름 파일이 뒤에 붙는다 |
| `main_session.py` | 감독이 다루는 메인 세션의 모양(Event · SessionDied · MainSession). 진짜와 가짜가 같이 쓴다. (4단계) `interrupt()` |
| `sdk_session.py` | 진짜 메인 세션(Claude Agent SDK). 훅을 붙인다. 직접 돌리면 연결 확인만 한다(`--hooks`: 훅 연결 확인). (4단계) cwd · setting_sources · skills · 서브에이전트 정의 · 역할 나누기 · 비용 한도를 받는다 |
| `fake_session.py` | 가짜 메인 세션. 칠판 서버를 진짜 stdio로 띄우고 `next_action`만 따른다. context 사용률은 대본대로 가짜로 오른다. 대본의 `stop_hook`이면 턴을 끝내려 할 때 Stop 훅을 부른다. (4단계) 감독이 끊으면 턴을 끝낸다. `loop_on_wait` · `greedy` · `deaf` |
| `fake_sessions.json` | 가짜 메인 세션 대본 15개: 교대 · 문턱 · 세션 죽음 · 일찍 끝냄 · 질문 · 사람이 직접 해야 하는 일 · 제출 없이 끝남 · 백그라운드 · (3단계) Stop 훅 · 제출을 잊음 · (4단계) wait만 되풀이 · 끝나지 않는 서브에이전트 · 끝 상태 없는 백그라운드 · 역할 나누기 · 사용 한도 |
| `fake_tasks.json` | 가짜 일 3개(T1·T2·T3)와 1단계 가짜 에이전트 대본 |
| `fake_agent.py` | 가짜 서브에이전트(build·review). task_id와 role만 받고 칠판 툴로만 주고받는다. 툴마다 진짜 CLI처럼 훅을 부르고, 교대는 훅 알림으로만 안다. (4단계) `hang` · `trespass` |
| `fake_main.py` | 1단계용 가짜 메인 세션 + 가짜 감독 |
| `tests/test_board.py` | 규칙 시험 29개(MCP 없이 바로 부른다). 질문 종류와 '감독이 추천을 그대로 적은 답' 규칙 4개 포함 |
| `tests/test_flows.py` | 흐름 시험 7개(칠판 서버를 진짜 stdio로 띄운다) |
| `tests/test_supervisor.py` | 감독 시험 45개(가짜 메인 세션 + 진짜 stdio 칠판 서버). 사람 답이 없을 때 9개(추천을 그대로 적기 · 자동 한도 · 사람이 직접 해야 하는 일 · 끄기 · 어느 질문에서 시간을 재나)와 터미널 질문 13개 포함: 추천 답을 엔터로 받기 · 추천이 없으면 다시 묻기 · 미리 쳐 둔 글 버리기 · 사람이 직접 해야 하는 일은 엔터로 넘어가지 않기 · 아무것도 치지 않으면 추천대로 · 치기 시작하면 기다리기 · 가짜 터미널(pty)에서 기다리기 4개 |
| `tests/test_hooks.py` | 훅 시험 29개: 규칙 19개(가짜 훅 입력을 훅 함수에 바로) + 흐름 10개(가짜 세션 + 감독) |
| `tests/test_dashboard.py` | 대시보드 시험 5개: 칠판 파일을 바꾸지 않고 현황을 만든다 · 질문 종류와 자동 표시 · 사용 한도 기다림 표시 · 없는 칠판 · 페이지와 `/state`와 없는 주소(404) |
| `tests/test_project.py` | (4단계) 시험 39개: relay 점검 14개(일 목록의 새 일 더하기 · 사람 답을 기다리는 시간 포함) · 연결 확인의 Claude 밖 부분 5개 · SDK 끊기 1개 · 역할 나누기 규칙 6개 · 흐름 11개(시간 한도 4대본 · 첫 읽기 기준 문턱 2개 · 역할 나누기 · 사용 한도 2개) · 사용 한도 부품 2개 |

칠판 폴더(기본 `board/`, 데모는 `runs/…/`)에는 파일이 넷 생긴다.

| 파일 | 내용 |
|---|---|
| `board.json` | 상태. 칠판 코드만 쓴다 |
| `log.jsonl` | 기록. 한 줄씩 덧붙이기만 한다. 감독이 한 일은 `"ev": "sup"`, 훅이 한 일(거절 · 알림 · 막기)은 `"ev": "hook"`, 단위에 agent_id를 묶은 것은 `"ev": "bind"` 줄이다 |
| `drain.flag` | 교대 표시. 있으면 켜짐, 없으면 꺼짐. 감독이 켜고 끈다 |
| `.lock` | 프로세스 사이 잠금용 빈 파일 |

## 감독이 하는 일

```text
메인 세션을 연다 → "칠판을 읽고 next_action을 따른다."
  ├─ 메인이 일하는 동안: 이벤트마다 context 사용률을 읽는다. 문턱(기본 60%) 이상이면 drain.flag를 만든다
  └─ 턴이 끝나면 칠판을 본다(peek: 아무것도 쓰지 않는다)
       ├─ 세션 handoff가 끝났다(메인이 stop을 받음) → 세션을 닫고 → drain.flag를 지우고 → 새 세션을 연다
       ├─ finish → 세션을 닫고 끝낸다
       ├─ 백그라운드 서브에이전트가 돈다 → 그 보고로 열리는 다음 턴을 기다린다
       └─ 그 밖(finish·stop 전에 턴을 끝냄) → 잡힌 단위가 남았으면 푼다 · 열린 질문은 이 터미널에서 묻고 답을 칠판에 적는다
                                            → "이어서 next_action을 따른다"를 다시 보낸다
세션이 handoff 없이 죽으면 → 잡힌 단위를 풀고 → 칠판 세션을 대신 닫고 → 새 세션을 연다
```

사람 질문과 AI 추천 답: 감독은 열린 질문을 하나씩 이 터미널에 보이고 `답>`에서 기다린다.

- 묻는 서브에이전트가 `raise_question`의 `recommend`에 권하는 답 한 줄을 적으면, 질문 아래에 `AI 추천:`으로 보인다.
  엔터만 치면 그 줄이 그대로 답이 되고, 다른 답을 치면 친 것이 답이다.
- 추천이 없는 질문은 빈 답을 다시 묻는다. 권할 답이 없어 비운 질문과, 칠판이 올리는 회차 한도 질문이 그렇다.
- 질문을 보이기 전에 터미널에 쳐 둔 글은 버린다. 감독이 도는 동안 친 줄이나 엔터가 다음 질문의 답이 되지 않는다.
- 답이 추천과 다르면 다음 지시서의 `answers`에 `recommend`도 실린다. "추천대로" 같은 답이 가리키는 것을 서브에이전트가 안다.

질문 종류와 사람 답이 없을 때(2026-11-16): 묻는 서브에이전트는 `raise_question`의 `kind`로 질문 종류를 고른다(MCP 툴에서는 꼭 넣는 칸이다).

| `kind` | 뜻 | 엔터만 치면 | 사람이 아무것도 치지 않으면 |
|---|---|---|---|
| `decide` | 값 · 규칙 · 방향을 정해 달라 | 추천이 답이 된다(추천이 없으면 다시 묻는다) | 추천이 있으면 `auto_after_s`(기본 180초) 뒤 감독이 추천을 그대로 적고 이어 간다. 추천이 없으면 기다린다 |
| `hands` | 사람이 직접 해야 끝나는 일(막힌 명령 돌리기 · 파일 넣기 · 권한 열기 · 눈으로 확인)을 부탁한다 | 넘어가지 않는다. `recommend`는 `사람이 할 일:`로 보이고, 하고 나서 친 답만 받는다 | 답할 때까지 기다린다 |
| 없음(`""`) | `kind` 칸이 생기기 전의 칠판에 있던 질문 | 추천이 답이 된다 | 답할 때까지 기다린다 |

- 시간은 질문을 보인 때부터 잰다. 글자를 하나라도 치기 시작하면 더 재지 않고 답이 끝날 때까지 기다린다. 그래서 자리에 있으면서 생각할 시간이 필요하면 아무 글자나 먼저 친다.
- 칠판이 올리는 회차 한도 질문은 추천이 없어 늘 사람을 기다린다.
- 같은 일의 같은 회차에서 추천을 2번(`Settings.auto_max`) 자동으로 적었는데 또 물으면, 추천으로 풀리지 않는 일로 보고 그 질문부터는 사람을 기다린다.
- 감독이 적은 답에는 칠판 질문에 `"auto": true`가 남는다. 기록은 `"act": "auto_answer"`(사람 답은 `"answer"`), 다음 지시서의 `answers`에는 `auto` 칸(사람이 본 답이 아니라는 말), 대시보드에는 `사람이 보지 않은 답` 띠와 표시가 붙고, 감독의 끝 보고가 `[사람이 보지 않은 답]`으로 모아 보여 준다.
- 끄기: `--auto-after 0` 또는 `relay.json`의 `"auto_after_s": 0`. 그러면 모든 질문에서 사람 답을 기다린다(전과 같다). 시간 바꾸기: `--auto-after 600`. 명령줄이 `relay.json`보다 먼저다.
- 터미널이 아니면(입력을 파이프로 주거나 닫았을 때) 시간을 재지 않고 전처럼 읽는다. Windows에서는 키가 눌린 것을 `msvcrt.kbhit`으로 본다(이 길은 macOS에서 시험하지 못했다).

멈추고 사람에게 넘기는 때: 칠판을 그대로 둔 채 턴이 3번 이어서 끝남, 세션이 3번 이어서 죽음, 세션을 20번 열어도 안 끝남,
교대 중이 아닌데 보낼 단위도 질문도 없음, 사람 답을 받지 못함(입력이 닫힘),
새 세션의 첫 읽기부터 문턱 이상(교대해도 같으니 문턱이 너무 낮은 것이다),
(4단계) 교대한 세션이 제출(handoff · verdict · 질문)을 하나도 남기지 못함(보내자마자 문턱을 넘었다 — 역시 문턱이 너무 낮다).

(4단계) 문턱은 `--threshold`(%) 대신 `--threshold-above N`으로도 정한다. 첫 세션의 첫 읽기 + N%p가 문턱이 된다.
창 크기(모델마다 다르다)를 몰라도 메인 context가 그만큼 늘면 교대한다. 너무 작게 잡으면 위의 "제출 없이 교대"로 멈춘다.

(4단계) 시간 한도. 감독은 다음 이벤트를 기다리는 동안 시간을 잰다.

| 그때 | 감독이 하는 일 | 기본값(명령줄) |
|---|---|---|
| 메인이 칠판을 바꾸지 않은 채 툴 결과를 이어 받는다(wait만 되풀이) | 그 턴을 끊는다(interrupt) → 턴 끝 정리(잡힌 단위 풀기) → 다시 보내기에 "턴을 끊었다"를 싣는다 | 8번 (`--max-idle-calls`) |
| 턴이 열린 채 이벤트가 없다(끝나지 않는 서브에이전트) | 그 턴을 끊는다 → 위와 같이 정리한다 | 900초 (`--quiet`) |
| 백그라운드 보고를 기다리는데 아무것도 오지 않는다(끝 상태 메시지가 오지 않는 작업) | 세션이 죽은 것으로 본다 → 잡힌 단위를 풀고 칠판 세션을 대신 닫고 새 세션을 연다 | 900초 (`--quiet`) |
| 끊었는데 턴이 끝나지 않는다 | 세션이 죽은 것으로 본다(위와 같다) | 60초 (`Settings.grace_s`) |
| 턴이 사용 한도(구독 5시간 · 주간)에 걸려 끝났다 | 잡힌 단위를 풀고, 풀리는 시각 + 여유까지 기다렸다가 "사용 한도가 풀려 이어서 한다"를 싣고 다시 보낸다. 빈 턴으로 세지 않는다. 시각은 SDK 한도 이벤트(`RateLimitEvent.resets_at`)에서, 없으면 메시지의 "resets 7:10pm"에서 읽는다 | 여유 120초, 12시간보다 늦게 풀리면 멈춤(`Settings.limit_*`) |

(4단계) `--fake usage_limit`: 턴 셋이 이어서 한도에 걸린다. 앞의 둘은 기다렸다 잇고, 셋째(메시지에만 시각이 있음)는 12시간이 넘으면 멈춘다.

## 훅이 하는 일 (3단계)

감독이 여는 SDK 세션에 Python 콜백으로 붙는다(`hooks.py`, 감독 프로세스 안에서 돈다). 누가 부른 툴인지는 훅 입력의
`agent_id`로 가른다. 서브에이전트 안에서 불린 툴 훅에만 실린다.

| 훅 | 언제 | 하는 일 |
|---|---|---|
| PostToolUse | 서브에이전트의 get_task가 됐을 때 | 잡힌 단위에 그 서브에이전트의 agent_id를 묶는다(`claims["T3/build"].agent`) |
| PostToolUse | 교대 중, 단위를 잡은 서브에이전트의 일 툴 결과 | "하던 단위만 끝내고 handoff 한 줄(다음: …)을 남긴다"를 붙인다 |
| PreToolUse | 단위를 잡지 않은 서브에이전트(거절됨 · 이미 제출함 · 아직 안 잡음)의 일 툴 | 거절한다. 일 툴은 칠판 툴(`mcp__board__*`)이 아닌 모든 툴이다 |
| SubagentStop | 잡은 단위를 제출(handoff · verdict · 질문)하지 않고 멈추려 할 때 | 막는다. 어떻게 제출하는지를 이유로 준다 |
| Stop | 메인이 dispatch나 session_handoff를 남기고 멈추려 할 때 | 막는다. ask_human · wait · stop · finish와 백그라운드 작업이 돌 때는 놓아준다 |

Claude Code는 Stop · SubagentStop이 툴 호출 없이 8번 이어서 막으면 그다음 막기를 무시하고 끝낸다. 그때는 위 감독의
다시 보내기 · 잡힌 단위 풀기가 받는다(안전망).

## 프로젝트에 붙이기 (4단계 준비)

`supervisor.py --project <프로젝트 폴더>`로 돌린다. 프로젝트 폴더가 메인 세션과 서브에이전트의 cwd가 된다.
일 목록·칠판·지시문은 프로젝트 밖 relay 폴더(기본 `<프로젝트>-relay/`, `--relay`로 바꾼다)에 둔다.
서브에이전트가 일 툴로 칠판 파일을 고치지 못하게 하려는 것이다.

```text
<프로젝트>-relay/
  tasks.json        일 목록(board.py init이 읽는 모양: config + tasks)
  relay.json        세션 설정(없으면 기본값)
  agents/build.md   build 지시문의 프로젝트 쪽
  agents/review.md  review 지시문의 프로젝트 쪽
  board/            칠판. 처음 시작할 때 tasks.json으로 만든다(있으면 이어서 한다. --reset이면 새로 만든다)
```

| `relay.json` 칸 | 뜻 | 기본값 |
|---|---|---|
| `setting_sources` | 읽을 설정. 프로젝트의 훅·권한(`.claude/settings.json`)과 스킬을 지키려면 `["project"]` | `[]`(아무것도 읽지 않는다) |
| `skills` | 메인 세션의 스킬 목록 거르개(SDK `skills`). 목록에 없는 스킬은 모델에게 보이지 않는다 | 없음 |
| `allow` | 허용 규칙(세션 전체, dontAsk). 경로·명령을 좁힌다. 예: `Edit(/src/**)`, `Bash(bin/test *)`. `/경로`는 세션 작업 폴더(= 프로젝트) 기준이다 | 역할 툴 이름 그대로(제한 없음). 읽기 전용 툴은 뺀다 |
| `background` | 서브에이전트를 백그라운드로 띄우는 것을 허용하나 | `false`: CLI에 `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`을 준다. 메인이 늘 기다린다 |
| `auto_after_s` | 추천이 있는 '정할 것'(`kind=decide`) 질문에서 사람을 기다리는 초. 그동안 아무것도 치지 않으면 감독이 추천을 그대로 적는다. `0`이면 모든 질문에서 사람 답을 기다린다. 명령줄 `--auto-after`가 먼저다 | 180 |
| `roles.build` · `roles.review` | 역할마다 `tools`(툴 이름만), `skills`(시작할 때 미리 넣는 스킬), `max_turns` | build: Read·Grep·Glob·Edit·Write·Bash, review: Read·Grep·Glob |
| `models` | `main` · `build` · `review` 모델. 명령줄(`--model` · `--build-model` · `--review-model`)이 먼저다 | 메인은 CLI 기본값, 서브에이전트는 메인과 같다 |
| `effort` | `main` · `build` · `review`의 effort(low · medium · high · xhigh · max). 메인은 SDK `effort`, 서브에이전트는 AgentDefinition `effort`. 명령줄(`--effort` · `--build-effort` · `--review-effort`)이 먼저다 | 모델 기본값 |

허용 규칙을 쓸 때 알아 둘 것(Claude Code 권한 문서, 2026-11-09 확인):

- Read · Grep · Glob은 작업 폴더 안에서는 규칙 없이 돌고, 밖은 dontAsk가 거절한다. `Read`처럼 이름만 쓴 규칙은 작업 폴더 밖까지
  모두 허용하므로 넣지 않는다(점검이 주의로 알린다). macOS에서는 Grep · Glob이 기본 툴 묶음에서 빠지지만, 툴 묶음(`tools`)에
  이름을 넣으면 돌아온다(이 코드가 넣는다).
- Edit 규칙은 Write · NotebookEdit까지 덮는다. `Write(경로)` 규칙은 아무것도 하지 않는다.
- Bash 규칙은 적힌 그대로 앞부분을 맞춘다: `Bash(harness/bin/run-tests *)`는 `./harness/bin/run-tests`나 절대경로를 덮지 않는다.
  `&&` · `;` · `|`로 이은 명령은 모든 부분이 허용돼야 한다. `ls` · `cat` 같은 읽기 전용 명령은 규칙 없이 돈다.

- 서브에이전트 지시문 = 이 폴더 `agents/<역할>.md`(칠판 규칙) + relay의 `agents/<역할>.md`(프로젝트 규칙). SDK `agents=`로 넘긴다.
  서브에이전트 정의의 tools = 역할의 칠판 툴(build: get_task · submit_handoff · raise_question,
  review: get_task · submit_verdict · raise_question) + `roles.<역할>.tools`.
- 허용 규칙과 툴 묶음은 세션 전체에 걸린다(서브에이전트가 물려받는다). 그래서 누가 무엇을 쓰는지는 PreToolUse의
  역할 나누기가 가른다.

| 누가 | 쓸 수 있는 것 | 거절하는 것 |
|---|---|---|
| 메인 | 칠판 툴 4개(next_action · board · session_handoff · answer), Agent(subagent_type이 build·review일 때), ToolSearch | 일 툴 전부, 서브에이전트용 칠판 툴, 다른 종류의 Agent |
| build | get_task(role=build) · submit_handoff · raise_question, `roles.build.tools`, `roles.build.skills`의 Skill, ToolSearch | 메인 툴, submit_verdict, review role의 get_task, 역할 밖 툴 |
| review | get_task(role=review 이름) · submit_verdict · raise_question, `roles.review.tools`, ToolSearch | 메인 툴, submit_handoff, role=build의 get_task, 역할 밖 툴(기본은 Edit·Write·Bash) |
| 그 밖의 서브에이전트 | ToolSearch | 칠판 툴과 일 툴 전부 |

역할 나누기를 지나도 3단계 규칙(단위를 잡지 않은 서브에이전트의 일 툴 거절)은 그대로 걸린다. 거절은 `log.jsonl`에
`"ev": "hook"`, `"rule": "role"` 줄로 남는다(3단계 규칙의 거절에는 `rule`이 없다).
PreToolUse 콜백은 `on_failure="block"`으로 붙인다(SDK 0.2.177+). 판단이 오류를 내면 그 툴을 막는다. SDK 기본은 "결정 없이
지나감"이라, 역할 나누기가 죽으면 메인이 허용 목록의 일 툴을 쓰게 되기 때문이다. 다른 훅 셋은 기본 그대로다.

`--dry-run`은 세션을 열지 않고 위 설정을 모두 보여 준 뒤 점검한다. 문제가 있으면 진짜 실행도 시작하지 않는다.
점검: 프로젝트 폴더가 있는지, relay가 프로젝트와 겹치지 않는지, 일 목록이 칠판 규칙에 맞는지(같은 init 규칙),
역할 이름·tools 모양, 스킬 파일이 있는지(`setting_sources`에 project가 있어야 한다). 주의로 알리는 것: 프로젝트 쪽 지시문이 없음,
refs 파일이 없음, `allow`가 없음, 프로젝트에 `.claude/settings.json`이 있는데 project 설정을 읽지 않음.

## 감독 시험이 확인하는 것

| 시험 | 대본 | 확인하는 것 |
|---|---|---|
| 교대 | rotation | S1의 T3 build 단위 1 뒤 context가 61% → 감독이 drain.flag를 켠다 → 돌던 review는 끝내고, 늦게 뜬 T2/review-3은 시작하지 않고, T3는 `다음: 2/3`을 남긴다 → 세션 handoff → 감독이 세션을 닫고 표시를 지운 뒤 새 세션을 연다 → S2가 T3를 2/3부터 잇고 finish |
| 문턱 | threshold | 문턱 30과 60으로 각각 끝까지 돈다. 문턱 이상을 처음 읽은 때 켜고, 30이 더 일찍·더 자주 교대한다 |
| 세션 죽음 | crash | S1이 T1 build 단위 1 뒤 handoff 없이 죽는다 → 감독이 T1/build를 풀고 S1을 대신 닫는다 → S2가 T1을 처음부터 한다(지시서 `released`에 이유가 실린다) |
| 일찍 끝냄 | early_end | 메인이 finish·stop 전에 턴을 끝낸다 → 감독이 이어서 하라고 다시 보낸다 |
| 빈 턴 | 시험 안 대본 | 칠판을 그대로 둔 채 턴이 3번 이어서 끝나면 멈추고 사람에게 넘긴다 |
| 처음부터 문턱 이상 | 시험 안 대본 | 새 세션의 첫 읽기부터 문턱 이상이면 교대 표시를 켜지 않고 멈춘다 |
| 사람 질문 | question | 메인은 ask_human에서 턴을 끝낸다 → 감독이 사람에게 묻고 `board.answer`로 적는다 → 다음 지시서에 답이 실린다. build가 적은 추천 답(`recommend`)이 감독의 질문까지 온다 |
| 사람이 직접 해야 하는 일 | hands | T1 build가 `kind=hands`로 부탁한다 → 감독은 시간을 재지 않고 묻는다 → 사람이 하고 나서 친 답을 적는다. 사람이 없으면 추천(할 일)이 있어도 대신 답하지 않고 멈춘다 |
| 사람 답이 없음 | 시험 안 대본 | 추천이 있는 `decide` 질문에서 사람이 치지 않는다 → 감독이 추천을 그대로 적는다(`auto` 표시, 기록 `auto_answer`) → 다음 지시서에 `auto` 칸이 실린다 → finish, 끝 보고에 그 질문이 나온다 |
| 자동 한도 | 시험 안 대본 | T1 build가 같은 회차에 세 번 묻는다 → 둘은 추천을 그대로 적고, 셋째는 사람 답을 기다린다(기록 `auto_hold`) |
| 끄기 | 시험 안 대본, `auto_after_s=0` | 추천이 있는 `decide` 질문도 사람 답을 기다린다 |
| 터미널에서 기다리기 | 가짜 터미널(pty) | 아무것도 치지 않으면 시간이 다 되고, 글자를 치면 곧 끝난다. 먼저 친 글자는 이어서 친 글과 한 줄이 되고 지울 수도 있다(macOS · BSD). 기다리다 끊겨도 터미널 설정이 되돌아온다 |
| 제출 없이 끝남 | vanish | T1/review-2가 잡기만 하고 끝난다 → 메인은 wait에서 턴을 끝낸다 → 감독이 풀고 다시 보내게 한다 |
| 백그라운드 | background | 서브에이전트가 백그라운드로 돌면 감독은 풀지도 다시 보내지도 않고 다음 턴을 기다린다 |
| 감독용 함수 | — | peek은 아무것도 쓰지 않고 세션도 열지 않는다. 풀린 build는 멈춘 자리를 지킨다. close_session은 잡힌 단위가 있으면 거절한다 |
| 툴 8개 | — | 칠판 서버가 내놓는 툴은 여전히 8개다 |

1단계 시험(규칙 21개, 흐름 7개)이 확인하는 것은 설계 문서 5장에 있다.

## 훅 시험이 확인하는 것 (3단계)

가짜 훅 입력은 진짜 SDK 훅 연결 확인에서 본 모양을 따른다(agent_id · agent_type, MCP 툴의 tool_response는 칠판 응답 JSON 글).

| 시험 | 대본 | 확인하는 것 |
|---|---|---|
| 규칙 19개 | — | 교대 중 일 툴 → 알림, 제출 없이 멈춤 → 막힘, 단위 없는 에이전트의 일 툴 → 거절, 메인이 일찍 멈춤 → 막힘. 놓아줄 때도 본다(교대 전 · 칠판 툴 · 메인 · 내부 에이전트 · wait · ask_human · finish · 백그라운드). 같이 도는 review 둘이 섞이지 않는다. 거절된 에이전트의 훅이 먼저 돌아도 남의 단위를 가로채지 못한다 |
| 교대를 훅만으로 | rotation + 메인 Stop 훅 + stray | 2단계 교대 시험과 같은 결과. T3 build는 훅 알림을 받은 뒤 `다음: 2/3`로 멈춘다. 잡힌 단위마다 agent_id가 묶인다. 교대 뒤에 떠서 거절된 T2/review-3의 일 툴은 거절된다 |
| 훅을 끄면 | rotation, `"hooks": false` | 같은 대본에서 T3 build가 멈추지 않는다. 가짜 build는 drain.flag를 보지 않고 훅 알림으로만 멈춘다는 뜻이다 |
| Stop 훅 | stop_hook | 일찍 끝내려는 메인을 막는다 → 한 턴에 finish, 감독은 다시 보내지 않는다 |
| Stop 훅 한도 | 시험 안 대본(stubborn) | 듣지 않는 메인은 9번째 막기에서 턴이 끝나고, 감독의 다시 보내기가 받는다 |
| SubagentStop 훅 | forget | 제출을 잊은 T1/review-2가 한 번 막힌 뒤 제출한다. 감독이 풀 단위가 없다 |
| SubagentStop 한도 | vanish | 듣지 않는 서브에이전트는 9번째 막기에서 끝나고, 감독이 턴 끝에 그 단위를 푼다 |

## 4단계 준비 시험이 확인하는 것

| 시험 | 대본 | 확인하는 것 |
|---|---|---|
| relay 점검 12개 | — | 감독의 끝 보고에 세션마다 메인 context 처음 → 가장 높을 때와 비용이 나온다. relay 폴더는 프로젝트 옆에 있다. 다 갖춘 relay는 문제·주의가 없고 지시문은 칠판 규칙 + 프로젝트 규칙이다. 프로젝트 안의 relay, 도는 depends_on, 모르는 역할, 규칙이 든 tools, 칠판 툴이 든 tools, project 없는 스킬, 없는 스킬 파일은 문제다. 이름만 쓴 허용 규칙은 주의다. 세션 설정(툴 묶음 · 허용 규칙 · 서브에이전트 정의 · 모델 우선순위 · 백그라운드 끔)과 SDK 옵션(cwd = 프로젝트, 칠판 서버 = relay의 board, PreToolUse만 오류 때 막음)이 맞다. `--dry-run`은 칠판도 만들지 않고, 문제가 있으면 세션을 열지 않는다 |
| 연결 확인(Claude 밖) 5개 | — | 장난감 프로젝트 둘이 점검을 통과하고 확인 단어는 스킬에만 있다. 프로젝트 훅 스크립트가 호출을 남긴다. 돌기 전의 칠판에서는 판정(B 6개 · A 5개)이 모두 실패다. A의 판정은 가짜 교대 기록(rotation 대본)에서 모두 통과다 |
| SDK 끊기 | — | `interrupt()`가 SDK 클라이언트의 interrupt를 부른다. 열리지 않은 세션이면 SessionDied |
| 역할 나누기 규칙 6개 | — | 위 표의 쓸 수 있는 것 · 거절하는 것. 단위를 잡았어도 역할 밖 툴은 거절한다. 거절은 `rule: role`로 남는다. roles를 넘기지 않으면 3단계 규칙 그대로다. ToolSearch는 단위를 잡기 전에도 쓴다 |
| wait만 되풀이 | wait_loop | T1/review-2가 제출 없이 끝난 뒤 메인이 next_action(wait)만 부른다 → 툴 결과 8번 뒤 감독이 끊는다(wait 9번) → T1/review-2를 풀고 다시 보내기에 "턴을 끊었다"를 싣는다 → finish |
| 끝나지 않는 서브에이전트 | hang | T1/build가 잡은 뒤 멈춘다 → 1초 조용하자 끊는다 → 풀고 다시 보낸다(다음 지시서에 `released`) → finish |
| 끝 상태 없는 백그라운드 | background_hang | 백그라운드 T1/build가 멈춘다 → 1초 동안 보고가 없자 세션을 버린다(끊지 않음) → 풀고 S1을 대신 닫고 S2에서 finish |
| 끊어도 안 끝나는 세션 | 시험 안 대본(deaf) | 끊은 뒤 0.5초 안에 턴이 끝나지 않자 세션을 버린다 → S2에서 finish |
| 첫 읽기 기준 문턱 | threshold, `threshold_above=18` | 첫 읽기 12% + 18%p = 문턱 30%. 교대 표시는 모두 30%에서 켜고, 새 세션은 30% 아래에서 시작해 finish |
| 문턱이 너무 낮음 | threshold, `threshold_above=6` | 문턱 18%: S2가 단위를 보내자마자 넘어 제출 없이 교대한다 → 되풀이하지 않고 멈춘다("문턱 18%가 너무 낮다") |
| 역할 나누기 흐름 | roles | rotation에 역할 나누기를 켠다. 메인의 Read(세션마다), T1/build의 next_action, T1/review-1의 Edit가 `rule: role`로 거절된다. 거절된 T2/review-3의 Read는 3단계 규칙으로 거절된다. 교대 결과는 rotation과 같다 |

## 손으로 돌려 보기

```bash
.venv/bin/python supervisor.py --fake rotation                  # 교대를 끝까지 본다
.venv/bin/python supervisor.py --fake question                  # 감독이 이 터미널에서 묻는다. 답을 치면 칠판에 적힌다
.venv/bin/python supervisor.py --fake question --auto-after 5   # 5초 동안 아무것도 치지 않으면 추천을 그대로 적고 이어 간다
.venv/bin/python supervisor.py --fake hands                     # 사람이 직접 해야 하는 일: 엔터로 넘어가지 않고 시간도 재지 않는다
.venv/bin/python supervisor.py --fake threshold --threshold 30  # 문턱을 바꾼다
.venv/bin/python supervisor.py --fake crash --auto-answer       # --auto-answer: 대본의 답으로 대신 답한다
.venv/bin/python supervisor.py --fake stop_hook                 # (3단계) 메인이 일찍 멈추려 하자 Stop 훅이 막는다
.venv/bin/python supervisor.py --fake forget                    # (3단계) 제출을 잊은 서브에이전트를 SubagentStop이 막는다
.venv/bin/python supervisor.py --fake wait_loop                 # (4단계) wait만 되풀이하는 메인을 감독이 끊는다
.venv/bin/python supervisor.py --fake hang --quiet 2            # (4단계) 끝나지 않는 서브에이전트 — 2초 조용하면 끊는다
.venv/bin/python supervisor.py --fake background_hang --quiet 2 # (4단계) 끝 상태가 오지 않는 백그라운드 — 세션을 버리고 잇는다
.venv/bin/python supervisor.py --fake roles                     # (4단계) 역할 나누기: 메인·서브에이전트의 남의 툴을 거절한다
.venv/bin/python supervisor.py --project <프로젝트 폴더> --dry-run  # (4단계) 프로젝트에 붙일 설정과 점검(세션을 열지 않는다)
.venv/bin/python project_check.py                               # (4단계) 연결 확인: 장난감 프로젝트로 진짜 Claude(haiku) 한 번
.venv/bin/python supervisor.py --project <프로젝트 폴더> --threshold-above 2 --budget 10   # (4단계) 진짜 실행 예
.venv/bin/python board.py show --board runs/fake-rotation       # 끝난 칠판을 본다(훅이 한 일은 log.jsonl의 "ev": "hook")
.venv/bin/python sdk_session.py                                 # 진짜 SDK 연결 확인(로그인 필요, 토큰 조금)
.venv/bin/python sdk_session.py --hooks                         # 진짜 SDK 훅 연결 확인(서브에이전트 하나, 일은 시키지 않는다)
```

1단계 손 실행:

```bash
.venv/bin/python board.py init fake_tasks.json --board runs/hand
.venv/bin/python fake_agent.py --board runs/hand T1 build      # 가짜 build 하나 → report 한 줄
.venv/bin/python board.py show --board runs/hand
.venv/bin/python board.py drain on --board runs/hand --reason "손으로 교대"
.venv/bin/python fake_agent.py --board runs/hand T1 review-1   # 교대 중이라 시작 안 함
.venv/bin/python board.py drain off --board runs/hand
```

## 다음 단계

진짜 실행(사용자 터미널에서): 첫 프로젝트는 snowPrj다(relay: `snowPrj-relay/`, 그 폴더의 README에
사람이 먼저 할 것이 있다). 순서는 연결 확인(`project_check.py`) → snowPrj 진짜 실행. 감독이 사람에게 묻는 질문은
이 터미널의 `input()`으로 받으므로, Claude Code 안이 아니라 사용자 터미널에서 돌린다.

- 4단계 준비에서 막은 것: 권한(역할 나누기 + 경로·명령을 좁힌 허용 규칙), wait만 되풀이하는 메인과 끝나지 않는 작업(시간 한도),
  끝 상태가 오지 않는 백그라운드 작업(백그라운드 끔 + 시간 한도), 너무 낮은 문턱(일 없이 교대하면 멈춤).
- 연결 확인(2026-11-09, haiku, 합계 $0.065): A(문턱 60% 그대로, 메인 context가 진짜로 60%를 넘을 때 교대) 5/5 통과,
  B(일하는 도중의 교대 · 스킬 미리 넣기 · 허용 규칙 · 서브에이전트 안의 프로젝트 훅 · 역할 나누기 · 백그라운드 끔) 6/6 통과(설계 문서 9.9).
- snowPrj 진짜 실행에서 처음 보는 것: opus로 실제 일 크기에서 메인 context가 일 하나에 얼마나 느는지(그래서 문턱),
  시간 한도 · maxTurns, 비용. 감독의 끝 보고가 세션마다 context 처음 → 가장 높을 때와 비용을 보여 준다.
- Windows에서는 아직 돌려 보지 않았다.

`runs/`와 `.venv/`는 실행하면 생기는 폴더라 옮길 때 빼도 된다.
