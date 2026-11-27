#!/usr/bin/env python3
"""sdk_session.py — 진짜 메인 세션(Claude Agent SDK). 감독은 가짜 메인 세션과 똑같이 다룬다(main_session.py).

  open() → turn(prompt)가 SDK 메시지를 이벤트로 바꿔 하나씩 낸다 → context() · running() → close()

- 칠판 MCP 서버(board_server.py)를 stdio로 붙인다. 모델이 보는 툴 이름은 mcp__board__<툴>이다.
- 사람에게 묻는 일은 감독 터미널이 맡는다. 메인은 ask_human에서 턴을 끝내고, AskUserQuestion은 툴에서 뺀다.
  (SDK에서 AskUserQuestion은 can_use_tool 콜백으로 오고, dontAsk 모드에서는 콜백 없이 거절된다.)
- 기본은 사용자·프로젝트 설정(CLAUDE.md, 훅, 다른 MCP 서버)을 읽지 않는다: setting_sources=[], strict_mcp_config=True.
  (4단계) 프로젝트에 붙일 때는 relay.py가 cwd · setting_sources · 서브에이전트 정의 · 역할 나누기를 넘긴다.
  프로젝트 훅·권한을 지키려면 setting_sources에 "project"를 넣는다. 다른 MCP 서버는 그때도 읽지 않는다.
- Claude Code 안에서 띄워도 된다. SDK가 물려받는 환경에서 CLAUDECODE를 뺀다(claude-agent-sdk 0.2.179
  _internal/transport/subprocess_cli.py). 실습 원본처럼 env={"CLAUDECODE": ""}를 넘기지 않아도 된다.
- SDK에서 메인이 띄운 서브에이전트는 기본이 백그라운드다(보고는 다음 턴에 온다). 메인 규칙은 기다리게 띄우라고 하고
  (run_in_background: false), 그래도 백그라운드로 돈 것은 running()이 알려 준다(작업 시작 ~ 끝 상태 메시지).
- 교대 규칙 훅(hooks.py: PreToolUse · PostToolUse · SubagentStop · Stop)을 Python 콜백으로 붙인다. 콜백은 이 감독
  프로세스 안에서 돌고 칠판을 board.py로 바로 읽고 쓴다. 불린 훅은 hooked에 남는다.

직접 돌리면 연결 확인만 한다(Claude 로그인이 필요하고 토큰이 조금 든다):
  python sdk_session.py [--model haiku]     # 세션 열기 → board 툴 한 번 → context 사용률 읽기 → 닫기
  python sdk_session.py --hooks             # 세션 열기 → 작은 서브에이전트 하나가 board 툴 한 번 → 그 안의 훅이
                                            #   agent_id와 함께 불리는지, SubagentStop이 불리는지 → 닫기(일은 시키지 않는다)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterator

import board as B
import hooks as H
from main_session import Event, SessionDied

HERE = Path(__file__).resolve().parent
SERVER = HERE / "board_server.py"
TASKS = HERE / "fake_tasks.json"
MAIN_TOOLS = ("next_action", "board", "session_handoff", "answer")      # 메인이 쓰는 칠판 툴
MAIN_RULES = """\
너는 MCP 칠판 하네스의 메인 세션이다. 감독 프로그램이 이 세션을 열고 닫는다.
- 칠판 MCP 서버(board)의 next_action이 시키는 대로만 움직인다. 칠판 파일은 직접 읽거나 고치지 않는다.
- dispatch: units의 단위마다 서브에이전트 하나를 한 메시지에서 한꺼번에 띄우고, 모두 돌아올 때까지 기다린다
  (백그라운드로 띄우지 않는다. Agent 툴에 run_in_background 칸이 있으면 false). 서브에이전트에게는 task_id와 role만
  넘기고, 돌아온 report 한 줄만 받는다.
  subagent_type은 build 단위면 build, review 단위(review-1 등)면 review다. prompt는 "task_id=<task_id> role=<role>"
  한 줄이다. 그다음 다시 next_action을 부른다.
- ask_human: 턴을 끝내고 질문 번호만 한 줄로 적는다. 감독이 사람에게 묻고 답을 칠판에 적은 뒤 다시 부른다.
- wait: 띄운 서브에이전트가 모두 돌아왔는데도 wait이면 턴을 끝내고 한 줄로 적는다. 감독이 남은 단위를 정리한다.
- session_handoff: board를 읽고, 이 세션 한 줄(일마다 상태와 다음 세션이 할 것)을 session_handoff로 남긴 뒤
  next_action을 부른다.
- stop 또는 finish: 턴을 끝낸다.
"""
PROJECT_RULES = """\
- 이 세션의 cwd는 프로젝트 폴더다. 프로젝트 훅이 넣어 주는 규약·진행 요약은 서브에이전트가 지킨다.
  메인은 그 내용으로 일을 고르거나 직접 하지 않는다. 메인이 일 툴(Read · Edit · Bash 등)을 부르면 거절된다.
"""
SMOKE_SYSTEM = "너는 감독 프로그램의 연결 확인용 세션이다. 시키는 툴 하나만 부르고 한 줄로 답한다."
SMOKE_PROMPT = "board 툴을 한 번만 부르고, 받은 session과 done 값을 한 줄로 답한다. 다른 툴은 부르지 않는다."
HOOK_SMOKE_SPEC = {"config": {"reviewers": ["review-1"]},
                   "tasks": [{"id": "T1", "title": "연결 확인", "goal": "훅 연결 확인용 칠판(일은 칠판 함수로 미리 끝낸다)"}]}
HOOK_SMOKE_SYSTEM = "너는 감독 프로그램의 훅 연결 확인용 세션이다. 시키는 서브에이전트 하나만 띄우고 그 답을 한 줄로 옮긴다."
HOOK_SMOKE_PROMPT = ("Agent 툴을 한 번만 부른다: subagent_type은 probe, run_in_background는 false, "
                     "prompt는 'board 툴을 한 번 부르고 session과 done 값을 한 줄로 답한다'. "
                     "다른 툴은 부르지 않는다. 돌아온 답을 한 줄로 옮긴다.")
PROBE_PROMPT = ("너는 훅 연결 확인용 서브에이전트다. board 툴(mcp__board__board)을 한 번만 부르고, "
                "받은 session과 done 값을 한 줄로 답한다. 다른 툴은 부르지 않는다.")


def _one_line(text: Any, limit: int = 160) -> str:
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _short(name: str) -> str:
    return name.removeprefix("mcp__board__")


def _parse(content: Any) -> Any:
    """툴 결과 내용을 읽는다. 칠판 툴은 JSON 글 하나를 돌려준다."""
    if isinstance(content, list):
        content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    if isinstance(content, str):
        try:
            return json.loads(content)
        except ValueError:
            return content
    return content


def _result_say(name: str, res: Any) -> str:
    if not isinstance(res, dict):
        return f"{_short(name)} → {_one_line(res, 120)}"
    if res.get("action") == "dispatch":
        return f"{_short(name)} → dispatch " + ", ".join(f"{u['task_id']}/{u['role']}" for u in res["units"])
    if "action" in res:
        return f"{_short(name)} → {res['action']} — {res.get('why', '')}"
    if "session" in res and "tasks" in res:
        return f"{_short(name)} → S{res['session']} {res.get('done', '')} done"
    return f"{_short(name)} → {_one_line(res.get('report') or res.get('error') or res, 120)}"


class SdkMainSession:
    """Claude Agent SDK로 연 메인 세션 하나. 칠판 서버 프로세스 하나가 이 세션에 붙는다."""

    def __init__(self, root: str | Path, *, model: str | None = None, cwd: str | Path | None = None,
                 rules: str = MAIN_RULES, system_prompt: str | None = None,
                 tools: list[str] | tuple[str, ...] = ("Agent",), allowed: list[str] | None = None,
                 hooks: bool = True, agents: dict | None = None, on_hook: Callable[[str], None] | None = None,
                 keep_inputs: bool = False, setting_sources: list[str] | tuple[str, ...] = (),
                 skills: list[str] | None = None, roles: dict | None = None, budget: float | None = None,
                 extra_hooks: dict | None = None, env: dict[str, str] | None = None, effort: str | None = None):
        self.root = Path(root).resolve()
        self.model = model
        self.cwd = Path(cwd or HERE).resolve()
        self.rules = rules
        self.system_prompt = system_prompt          # 주면 claude_code 기본 프롬프트 대신 이것만 쓴다(연결 확인용)
        self.tools = list(tools)
        self.allowed = allowed
        self.hooks = hooks                          # 교대 규칙 훅(hooks.py)을 붙인다
        self.agents = agents                        # 서브에이전트 정의(이름 → AgentDefinition 또는 그 칸의 dict)
        self.on_hook = on_hook                      # 훅이 거절·알림·막기를 했을 때 한 줄을 받는 함수(감독 터미널)
        self.keep_inputs = keep_inputs              # hooked에 훅 입력을 통째로 남긴다(연결 확인용)
        self.setting_sources = list(setting_sources)    # (4단계) 읽을 설정. 프로젝트 훅·권한을 지키려면 ["project"]
        self.skills = skills                        # (4단계) 메인의 스킬 목록 거르개(ClaudeAgentOptions.skills)
        self.roles = roles                          # (4단계) 역할 나누기(hooks.role_split). None이면 3단계 규칙 그대로
        self.budget = budget                        # (4단계) 이 세션의 비용 한도(USD). 넘으면 SDK가 턴을 끝낸다
        self.extra_hooks = extra_hooks              # (4단계) 교대 규칙 훅 옆에 더 붙일 SDK 훅(연결 확인용)
        self.env = dict(env or {})                  # (4단계) CLI 프로세스에 더 줄 환경 변수(백그라운드 끄기 등)
        self.effort = effort                        # (4단계) 메인의 effort(low · medium · high · xhigh · max)
        self.client = None
        self.init: dict = {}                        # SDK의 init 메시지(모델, 툴 목록, MCP 서버 상태)
        self.stderr: list[str] = []
        self.hooked: list[dict] = []                # 불린 훅: 이벤트 · agent_id · 툴 · 결정
        self._names: dict[str, str] = {}            # tool_use id → 툴 이름
        self._tasks: dict[str, str] = {}            # 돌고 있는 백그라운드 작업 id → 설명

    def options(self):
        from claude_agent_sdk import AgentDefinition, ClaudeAgentOptions
        server = {"type": "stdio", "command": sys.executable, "args": [str(SERVER), "--board", str(self.root)]}
        allowed = self.allowed if self.allowed is not None else [f"mcp__board__{t}" for t in MAIN_TOOLS] + self.tools
        agents = None
        if self.agents is not None:
            agents = {name: a if isinstance(a, AgentDefinition) else AgentDefinition(**a)
                      for name, a in self.agents.items()}
        extra = {"skills": self.skills} if self.skills is not None else {}
        if self.budget is not None:
            extra["max_budget_usd"] = self.budget
        if self.env:
            extra["env"] = dict(self.env)
        if self.effort:
            extra["effort"] = self.effort
        hooks = H.sdk_hooks(self.root, record=self._hooked, roles=self.roles) if self.hooks else None
        for event, matchers in (self.extra_hooks or {}).items():
            hooks = hooks or {}
            hooks[event] = list(hooks.get(event, [])) + list(matchers)
        return ClaudeAgentOptions(
            mcp_servers={"board": server},
            strict_mcp_config=True,
            setting_sources=list(self.setting_sources),
            system_prompt=self.system_prompt or {"type": "preset", "preset": "claude_code", "append": self.rules},
            tools=self.tools,
            allowed_tools=allowed,
            disallowed_tools=["AskUserQuestion"],
            permission_mode="dontAsk",              # 허용 목록 밖의 툴은 묻지 않고 거절한다
            hooks=hooks,
            agents=agents,
            model=self.model,
            cwd=str(self.cwd),
            stderr=lambda line: self.stderr.append(line),
            **extra,
        )

    def _hooked(self, inp: dict, out: dict) -> None:
        """훅 콜백이 부를 때마다 한 줄을 남긴다. 거절·알림·막기는 감독 터미널에도 보낸다."""
        row = {"event": inp.get("hook_event_name"), "agent_id": inp.get("agent_id"),
               "agent_type": inp.get("agent_type"), "tool": inp.get("tool_name"), "decision": H.decision(out)}
        if self.keep_inputs:
            row["input"] = inp
        self.hooked.append(row)
        if row["decision"] and self.on_hook:
            who = f"서브 {row['agent_type'] or '?'}" if row["agent_id"] else "메인"
            self.on_hook(f"{row['event']} {row['decision']} — {who} {_short(row['tool'] or '')}".rstrip())

    async def open(self) -> None:
        from claude_agent_sdk import ClaudeSDKClient
        self.client = ClaudeSDKClient(self.options())
        try:
            await self.client.connect()
            await self._wait_board()
        except SessionDied:
            raise
        except Exception as exc:
            raise SessionDied(f"메인 세션을 열지 못했다: {_one_line(exc, 120)}") from exc

    async def _wait_board(self, timeout: float = 30.0) -> None:
        """칠판 MCP 서버가 붙을 때까지 기다린다. 실패하면 세션을 쓰지 않는다."""
        end = time.monotonic() + timeout
        while True:
            status = await self.client.get_mcp_status()
            board = next((s for s in status.get("mcpServers", []) if s.get("name") == "board"), None)
            state = board.get("status") if board else "missing"
            if state == "connected":
                return
            if state in ("failed", "needs-auth", "disabled", "missing") or time.monotonic() > end:
                raise SessionDied(f"칠판 MCP 서버가 붙지 않았다({state}): {board.get('error', '') if board else ''}")
            await asyncio.sleep(0.2)

    async def turn(self, prompt: str | None) -> AsyncIterator[Event]:
        from claude_agent_sdk import ResultMessage
        if self.client is None:
            raise SessionDied("메인 세션이 열려 있지 않다")
        try:
            if prompt is not None:
                await self.client.query(prompt)
            stream = self.client.receive_response().__aiter__()
        except Exception as exc:
            raise SessionDied(_one_line(exc, 120)) from exc
        try:
            while True:
                try:
                    msg = await stream.__anext__()
                except StopAsyncIteration:
                    raise SessionDied("턴 끝(ResultMessage) 없이 스트림이 끝났다") from None
                except Exception as exc:            # CLI 프로세스가 죽음(ProcessError 등), 연결 끊김
                    raise SessionDied(_one_line(exc, 120)) from exc
                for ev in self._events(msg):        # SDK 오류만 SessionDied로 바꾼다. 여기서 난 오류는 그대로 올린다
                    yield ev
                if isinstance(msg, ResultMessage):
                    return
        finally:
            try:
                await stream.aclose()
            except Exception:
                pass

    def _events(self, msg: Any) -> Iterator[Event]:
        """SDK 메시지 하나 → 이벤트. 서브에이전트 안의 메시지(parent_tool_use_id 있음)는 main=False."""
        from claude_agent_sdk import (AssistantMessage, RateLimitEvent, ResultMessage, SystemMessage, TextBlock,
                                      ToolResultBlock, ToolUseBlock, UserMessage)
        from claude_agent_sdk.types import TERMINAL_TASK_STATUSES
        if isinstance(msg, AssistantMessage):
            main = msg.parent_tool_use_id is None
            for block in msg.content:
                if isinstance(block, ToolUseBlock):
                    self._names[block.id] = block.name
                    yield Event("tool", say=f"{_short(block.name)} 부름" if main else "", main=main,
                                data={"tool": block.name, "input": block.input})
                elif isinstance(block, TextBlock) and main and block.text.strip():
                    yield Event("text", say=_one_line(block.text), data={"text": block.text})
            if main and msg.error == "rate_limit":     # CLI가 만든 한도 메시지("You've hit your 5-hour limit · resets …")
                text = " ".join(b.text for b in msg.content if isinstance(b, TextBlock))
                yield Event("limit", data={"status": "rejected", "resets_at": None, "type": None, "text": text})
        elif isinstance(msg, RateLimitEvent):             # 사용 한도 상태가 바뀔 때 CLI가 보낸다(풀리는 시각 포함)
            info = msg.rate_limit_info
            say = "" if info.status == "allowed" else f"사용 한도 {info.rate_limit_type or '?'}: {info.status}"
            yield Event("limit", say=say, data={"status": info.status, "resets_at": info.resets_at,
                                                "type": info.rate_limit_type, "overage": info.overage_status,
                                                "overage_off": info.overage_disabled_reason})
        elif isinstance(msg, UserMessage):
            main = msg.parent_tool_use_id is None
            for block in msg.content if isinstance(msg.content, list) else []:
                if isinstance(block, ToolResultBlock):
                    name = self._names.get(block.tool_use_id, "?")
                    res = _parse(block.content)
                    yield Event("tool", say=_result_say(name, res) if main else "", main=main,
                                data={"tool": name, "result": res, "error": bool(block.is_error)})
        elif isinstance(msg, ResultMessage):
            yield Event("end", say=f"턴 끝({msg.subtype}{', 오류' if msg.is_error else ''})",
                        data={"subtype": msg.subtype, "is_error": msg.is_error, "result": msg.result,
                              "cost_usd": msg.total_cost_usd, "num_turns": msg.num_turns})
        elif isinstance(msg, SystemMessage):
            data = msg.data or {}
            if msg.subtype == "init":
                self.init = data
            elif msg.subtype == "task_started":
                self._tasks[data.get("task_id", "?")] = data.get("description", "")
            elif msg.subtype in ("task_notification", "task_updated"):
                status = data.get("status") or (data.get("patch") or {}).get("status")
                if status in TERMINAL_TASK_STATUSES:
                    self._tasks.pop(data.get("task_id", "?"), None)
            yield Event("agent", main=False, data={"system": msg.subtype})

    async def context(self) -> dict:
        """context 사용률. SDK의 percentage는 정수로 반올림돼 오므로(연결 확인: 3094/1000000 토큰에 0)
        totalTokens / maxTokens로 다시 계산한다. maxTokens는 사용률을 재는 창이다(자동 압축 창이 더 작으면 그것)."""
        u = await self.client.get_context_usage()
        tokens, window = u.get("totalTokens"), u.get("maxTokens")
        percent = 100 * tokens / window if tokens is not None and window else float(u["percentage"])
        return {"percent": round(percent, 2), "cli_percent": u.get("percentage"), "tokens": tokens, "max": window,
                "raw_max": u.get("rawMaxTokens"), "model": u.get("model")}

    def running(self) -> list[str]:
        return [f"{tid} {desc}".strip() for tid, desc in self._tasks.items()]

    async def interrupt(self) -> None:
        """도는 턴을 끊는다(감독의 시간 한도). 턴은 ResultMessage로 끝난다."""
        if self.client is None:
            raise SessionDied("메인 세션이 열려 있지 않다")
        await self.client.interrupt()

    async def close(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:       # 이미 죽은 세션을 닫다가 난 오류는 감독을 멈추지 않는다
                pass


async def smoke(root: Path, model: str | None) -> int:
    """연결 확인: 세션 열기 → board 툴 한 번 → context 사용률 읽기(턴 도중과 끝) → 닫기."""
    B.init_board(root, json.loads(TASKS.read_text(encoding="utf-8")), force=True)
    print(f"칠판: {root / B.BOARD_NAME} (fake_tasks.json으로 새로 만듦)")
    print(f"Claude Code 안에서 실행 중인가: CLAUDECODE={os.environ.get('CLAUDECODE', '(없음)')}")
    session = SdkMainSession(root, model=model, tools=[], allowed=["mcp__board__board"], system_prompt=SMOKE_SYSTEM,
                             hooks=False)       # 새 칠판은 dispatch라 메인 Stop 훅이 막는다. 훅은 --hooks로 따로 본다
    started = time.monotonic()
    results, mid, end = [], None, None
    try:
        await session.open()
        print(f"1. 세션 열림 — 칠판 MCP 서버 connected ({time.monotonic() - started:.1f}초)")
        async for ev in session.turn(SMOKE_PROMPT):
            if ev.say:
                print(f"   [{ev.kind}] {ev.say}")
            if ev.kind == "tool" and ev.data.get("result") is not None:
                results.append(ev.data)
                if mid is None:
                    mid = await session.context()       # 턴 도중(툴 결과를 받은 직후)에도 읽히는지
            if ev.kind == "end":
                end = ev.data
        usage = await session.context()
    finally:
        await session.close()
    board_tools = sorted(t for t in session.init.get("tools", []) if t.startswith("mcp__board__"))
    print(f"   init: 모델 {session.init.get('model')}, 칠판 툴 {len(board_tools)}개: {', '.join(map(_short, board_tools))}")
    calls = [r for r in results if r["tool"] == "mcp__board__board"]
    got = calls[0]["result"] if calls else {}
    print(f"2. board 툴 {len(calls)}번 — 받은 값: session={got.get('session')} done={got.get('done')} "
          f"drain={got.get('drain')}")
    print(f"3. context 사용률 — 턴 도중 {mid and mid['percent']}%, 턴 끝 {usage['percent']}% "
          f"({usage['tokens']} / {usage['max']} 토큰, raw {usage['raw_max']}, SDK percentage {usage['cli_percent']}, "
          f"모델 {usage['model']})")
    print(f"4. 세션 닫음 — {time.monotonic() - started:.1f}초, 비용 ${(end or {}).get('cost_usd') or 0:.4f}")
    problems = []
    if len(calls) != 1:
        problems.append(f"board 툴이 1번이 아니라 {len(calls)}번 불렸다")
    if got.get("session") != 1 or got.get("done") != "0/3":
        problems.append(f"board 결과가 칠판과 다르다: {got}")
    if mid is None:
        problems.append("턴 도중에 context 사용률을 읽지 못했다")
    if not 0 <= usage["percent"] <= 100:
        problems.append(f"context 사용률이 0~100 밖이다: {usage['percent']}")
    if not end or end.get("is_error"):
        problems.append(f"턴이 정상으로 끝나지 않았다: {end}")
    print("연결 확인 통과" if not problems else "연결 확인 실패: " + " / ".join(problems))
    return 0 if not problems else 1


def _shape(value: Any, limit: int = 160) -> str:
    """훅 입력 값의 모양 한 줄(연결 확인 보고용)."""
    return f"{type(value).__name__} {_one_line(json.dumps(value, ensure_ascii=False), limit)}"


async def smoke_hooks(root: Path, model: str | None) -> int:
    """훅 연결 확인: 세션 열기 → 작은 서브에이전트(probe) 하나가 board 툴을 한 번 부른다 → 그 안에서 PreToolUse ·
    PostToolUse 훅이 agent_id와 함께 불리는지, SubagentStop 훅이 같은 agent_id로 불리는지 → 닫기. 일은 시키지 않는다.
    붙이는 훅은 진짜 교대 규칙 훅(hooks.py)이다. 칠판은 일 하나를 칠판 함수로 미리 끝내 둔다(next_action: finish).
    그래야 메인 Stop 훅이 막지 않고, 훅 넷이 모두 아무것도 하지 않아야 맞다."""
    from claude_agent_sdk import AgentDefinition
    B.init_board(root, HOOK_SMOKE_SPEC, force=True)
    for res in (B.get_task(root, "T1", "build"), B.submit_handoff(root, "T1", "done", "연결 확인용 — 칠판 함수로 끝냄"),
                B.get_task(root, "T1", "review-1"), B.submit_verdict(root, "T1", "review-1", "pass", "연결 확인용")):
        if not res["ok"]:
            raise RuntimeError(f"연결 확인용 칠판을 만들지 못했다: {res}")
    print(f"칠판: {root / B.BOARD_NAME} (일 하나를 칠판 함수로 끝내 둠 — next_action: {B.peek(root)['next']['action']})")
    probe = AgentDefinition(description="칠판 board 툴을 한 번 부르고 한 줄로 답하는 연결 확인용 서브에이전트",
                            prompt=PROBE_PROMPT, tools=["mcp__board__board"], model=model)
    session = SdkMainSession(root, model=model, tools=["Agent"], allowed=["Agent", "mcp__board__board"],
                             system_prompt=HOOK_SMOKE_SYSTEM, agents={"probe": probe}, keep_inputs=True)
    started = time.monotonic()
    ends: list[dict] = []
    systems: list[str] = []
    try:
        await session.open()
        print(f"1. 세션 열림 — 칠판 MCP 서버 connected ({time.monotonic() - started:.1f}초)")
        prompt: str | None = HOOK_SMOKE_PROMPT
        for _ in range(3):      # 서브에이전트가 백그라운드로 돌면 그 보고로 열리는 다음 턴까지 받는다
            async for ev in session.turn(prompt):
                if ev.say:
                    print(f"   [{ev.kind}] {ev.say}")
                if ev.kind == "agent" and ev.data.get("system"):
                    systems.append(ev.data["system"])
                if ev.kind == "end":
                    ends.append(ev.data)
            if not session.running():
                break
            prompt = None
    finally:
        await session.close()
    rows = session.hooked
    (root / "hook_inputs.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sub = [r for r in rows if r["agent_id"]]
    board_calls = [r for r in sub if r["tool"] == "mcp__board__board"]
    pre = [r for r in board_calls if r["event"] == "PreToolUse"]
    post = [r for r in board_calls if r["event"] == "PostToolUse"]
    ids = {r["agent_id"] for r in board_calls}
    aid = next(iter(ids), None)
    stops = [r for r in rows if r["event"] == "SubagentStop"]
    mine = [r for r in stops if r["agent_id"] == aid]
    main_rows = [r for r in rows if not r["agent_id"] and r["event"] in ("PreToolUse", "PostToolUse")]
    main_stop = [r for r in rows if r["event"] == "Stop"]
    print(f"2. 서브에이전트 안의 board 툴 훅 — PreToolUse {len(pre)}번, PostToolUse {len(post)}번, "
          f"agent_id {sorted(ids) or '없음'}, agent_type {sorted({r['agent_type'] for r in board_calls}) or '없음'}")
    if post:
        resp = post[0]["input"].get("tool_response")
        print(f"   PostToolUse tool_response 모양: {_shape(resp)}")
        print(f"   tool_response에서 칠판 응답을 꺼냄: {H.tool_result(resp) is not None}")
    print(f"3. SubagentStop — {len(stops)}번, 같은 agent_id {len(mine)}번"
          + (f", 입력 칸: {', '.join(sorted(mine[0]['input']))}" if mine else ""))
    print(f"4. 메인 쪽 툴 훅 — {len(main_rows)}번({', '.join(sorted({_short(r['tool'] or '') for r in main_rows})) or '없음'}), "
          f"agent_id 없음 {all(not r['agent_id'] for r in main_rows)} · 메인 Stop {len(main_stop)}번")
    print(f"5. 훅 결정 — {[(r['event'], r['decision']) for r in rows if r['decision']] or '모두 아무것도 하지 않음'}")
    cost = sum(e.get("cost_usd") or 0 for e in ends)
    print(f"6. 세션 닫음 — {time.monotonic() - started:.1f}초, 비용 ${cost:.4f}, 턴 {len(ends)}개, "
          f"시스템 메시지 {sorted(set(systems)) or '없음'}")
    print(f"   훅 입력 전체: {root / 'hook_inputs.json'}")
    problems = []
    if len(post) != 1 or len(pre) != 1:
        problems.append(f"서브에이전트 안의 board 툴 훅이 한 번씩이 아니다(Pre {len(pre)}, Post {len(post)})")
    if len(ids) != 1 or not aid:
        problems.append(f"agent_id가 하나가 아니다: {sorted(map(str, ids))}")
    if any(r["agent_type"] != "probe" for r in board_calls + mine):
        problems.append("agent_type이 probe가 아니다")
    if len(mine) != 1:
        problems.append(f"SubagentStop이 같은 agent_id로 한 번 불리지 않았다({len(mine)}번)")
    if any(r["tool"] == "mcp__board__board" for r in main_rows):
        problems.append("메인이 board 툴을 직접 불렀다")
    if not main_stop:
        problems.append("메인 Stop 훅이 불리지 않았다")
    if any(r["decision"] for r in rows):
        problems.append("훅이 거절·알림·막기를 했다(이 칠판에서는 아무것도 하지 않아야 한다)")
    if not ends or ends[-1].get("is_error"):
        problems.append(f"턴이 정상으로 끝나지 않았다: {ends[-1] if ends else None}")
    print("훅 연결 확인 통과" if not problems else "훅 연결 확인 실패: " + " / ".join(problems))
    return 0 if not problems else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="진짜 SDK 메인 세션 연결 확인(토큰이 조금 든다)")
    ap.add_argument("--board", help="연결 확인용 칠판 폴더(매번 새로 만든다. 기본 runs/sdk-smoke, --hooks면 runs/sdk-hooks)")
    ap.add_argument("--model", default="haiku", help="모델(기본 haiku: 가장 싸다)")
    ap.add_argument("--hooks", action="store_true", help="훅 연결 확인: 작은 서브에이전트 하나가 board 툴을 한 번 부른다")
    args = ap.parse_args(argv)
    if args.hooks:
        return asyncio.run(smoke_hooks(Path(args.board or HERE / "runs" / "sdk-hooks").resolve(), args.model))
    return asyncio.run(smoke(Path(args.board or HERE / "runs" / "sdk-smoke").resolve(), args.model))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
