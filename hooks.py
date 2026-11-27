#!/usr/bin/env python3
"""hooks.py — 교대 규칙을 지키는 훅. 판단은 "훅 입력(dict) → 출력(dict)" 함수이고, 칠판은 board.py로만 읽고 쓴다.

감독이 여는 SDK 세션(sdk_session.py)은 sdk_hooks()로 이 함수들을 Python 콜백으로 붙인다(감독 프로세스 안에서 돈다).
가짜 서브에이전트(fake_agent.py)와 가짜 메인 세션(fake_session.py)은 같은 함수를 같은 자리에서 직접 부른다.

  PreToolUse    단위를 잡지 않은 서브에이전트(get_task에서 거절됨 · 이미 제출함 · 아직 안 잡음)의 일 툴을 거절한다
  PostToolUse   get_task가 되면 잡힌 단위에 그 서브에이전트의 agent_id를 묶는다.
                교대 중이면 단위를 잡은 서브에이전트의 일 툴 결과에 "하던 단위만 끝내고 handoff 한 줄"을 붙인다
  SubagentStop  잡은 단위를 제출(handoff · verdict · 질문)하지 않은 서브에이전트는 멈추지 못하게 막는다
  Stop          메인이 dispatch나 session_handoff를 남기고 멈추려 하면 막는다. 백그라운드 작업이 돌면 놓아준다

- 일 툴은 칠판 툴(mcp__board__*)과 ToolSearch가 아닌 모든 툴이다. 칠판 툴 응답에는 교대 표시(drain)가 이미 실려 온다.
  ToolSearch는 미뤄 둔 툴의 스키마를 읽는 툴이라, 칠판 툴이 미뤄져 있으면 get_task보다 먼저 불린다.
- 서브에이전트 안에서 불린 툴 훅에는 agent_id가 실린다(메인에서는 없다). 여러 서브에이전트가 같이 돌 때
  누가 부른 것인지 가르는 유일한 방법이다. SubagentStop은 Claude Code 내부 에이전트에도 불리는데,
  그런 에이전트는 잡은 단위가 없으니 놓아준다.
- Claude Code는 Stop·SubagentStop이 툴 호출 없이 8번 이어서 막으면 그다음 막기를 무시하고 끝낸다
  (CLAUDE_CODE_STOP_HOOK_BLOCK_CAP). 그때는 감독의 다시 보내기 · 잡힌 단위 풀기가 안전망이다.
- 한 일(거절 · 알림 · 막기)은 칠판 기록(log.jsonl)에 "ev": "hook" 줄로 남긴다.
- (4단계) 역할 나누기: 허용 목록과 툴 묶음은 세션 전체에 걸려서, 서브에이전트에게 일 툴을 주면 메인도 쓸 수 있게 된다.
  그래서 누가 어떤 툴을 쓰는지는 PreToolUse가 가른다(role_split). roles를 넘길 때만 켜지고, 넘기지 않으면 3단계 규칙 그대로다.
"""

from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path
from typing import Any, Callable

import board as B

BOARD_TOOL = "mcp__board__"         # 칠판 툴 이름 앞머리. 이것이 아닌 툴은 모두 일 툴이다
STOP_BLOCK_CAP = 8                  # Claude Code가 이어지는 Stop·SubagentStop 막기를 받아 주는 횟수(기본값)
DRAIN_HEAD = "교대 중: 하던 단위만 끝내고"     # 교대 알림의 앞머리(가짜 에이전트가 알림을 알아보는 표시)

# 역할 나누기(4단계): 역할마다 쓰는 칠판 툴. 서브에이전트 종류(agent_type) 이름이 곧 역할이다(build · review)
MAIN_BOARD = ("next_action", "board", "session_handoff", "answer")
AGENT_BOARD = {B.BUILD: ("get_task", "submit_handoff", "raise_question"),
               "review": ("get_task", "submit_verdict", "raise_question")}
AGENT_TOOLS = ("Agent", "Task")     # 서브에이전트를 띄우는 툴(Task는 예전 이름). 메인만 쓴다
ANY_ROLE = ("ToolSearch",)          # 누구나 쓴다: 미뤄 둔 툴의 스키마를 읽는 툴


def _is_board(tool: str) -> bool:
    return tool.startswith(BOARD_TOOL)


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _note(root: str | Path, hook: str, act: str, agent: str | None, **fields: Any) -> None:
    B.note(root, act, ev="hook", hook=hook, agent=agent, **fields)


def tool_result(resp: Any) -> dict | None:
    """MCP 툴 결과(tool_response)에서 칠판이 돌려준 dict를 꺼낸다. 글 블록 목록 · JSON 글 · dict를 모두 받는다."""
    if isinstance(resp, dict):
        if "ok" in resp:
            return resp
        for key in ("structuredContent", "content", "result", "text"):
            if key in resp:
                return tool_result(resp[key])
        return None
    if isinstance(resp, list):
        return tool_result("".join(c.get("text", "") for c in resp if isinstance(c, dict)))
    if isinstance(resp, str):
        try:
            return tool_result(json.loads(resp))
        except ValueError:
            return None
    return None


def drain_reminder(units: list[str]) -> str:
    """교대 중 일 툴 결과에 붙이는 알림. 잡은 단위가 build인지 review인지에 따라 끝내는 법이 다르다."""
    todo = []
    for unit in units:
        role = unit.split("/", 1)[1]
        if role == B.BUILD:
            todo.append(f"{unit}: 남은 단위가 있으면 submit_handoff(status='paused', line='… → 다음: …'), "
                        "마지막 단위였으면 status='done'")
        else:
            todo.append(f"{unit}: 하던 review를 끝내고 submit_verdict")
    return f"{DRAIN_HEAD} handoff 한 줄(다음: …)을 남긴다. 새 단위는 시작하지 않는다 — " + " / ".join(todo)


def _submit_how(units: list[str]) -> str:
    how = {B.BUILD: "submit_handoff(status='done', 단위 사이에서 멈추면 'paused'와 '다음: …')"}
    return " / ".join(f"{u}: {how.get(u.split('/', 1)[1], 'submit_verdict(verdict, line, reasons)')}" for u in units)


def role_split(inp: dict, roles: dict) -> str | None:
    """[역할 나누기] 이 툴을 부른 쪽이 써도 되는 툴인가. 안 되면 거절 이유를 돌려준다.
    roles = {"build": {"tools": [...], "skills": [...]}, "review": {...}}: 역할마다 쓰는 일 툴(relay.py가 만든다).
      메인         칠판 툴 4개(MAIN_BOARD) · Agent(subagent_type이 roles의 이름일 때만) · ToolSearch
      서브에이전트  자기 역할의 칠판 툴 · 자기 역할의 일 툴 · ToolSearch. get_task의 role은 역할과 맞아야 한다
                    (build 종류는 role=build, review 종류는 review 이름). Skill은 자기 역할의 skills만
      그 밖의 서브에이전트(roles에 없는 종류)는 칠판 툴도 일 툴도 쓰지 않는다"""
    agent, kind, tool = inp.get("agent_id"), inp.get("agent_type") or "", inp.get("tool_name", "")
    args = inp.get("tool_input") or {}
    if tool in ANY_ROLE:
        return None
    if not agent:
        if _is_board(tool):
            if tool[len(BOARD_TOOL):] in MAIN_BOARD:
                return None
            return ("메인은 칠판 툴 가운데 next_action · board · session_handoff · answer만 쓴다. "
                    "get_task · submit_* · raise_question은 서브에이전트가 쓴다.")
        if tool in AGENT_TOOLS:
            sub = args.get("subagent_type")
            if sub in roles:
                return None
            return f"서브에이전트는 subagent_type을 {' · '.join(roles)} 가운데 하나로 띄운다(받은 값: {sub or '없음'})."
        return ("메인은 일 툴을 쓰지 않는다. next_action이 시키는 대로 서브에이전트를 띄우고 report 한 줄만 받는다. "
                f"({tool}은 서브에이전트의 툴이다)")
    role = roles.get(kind)
    if role is None:
        return f"칠판 하네스의 서브에이전트(종류: {' · '.join(roles)})가 아니다(받은 종류: {kind or '없음'}). 툴을 쓰지 않는다."
    if _is_board(tool):
        name = tool[len(BOARD_TOOL):]
        mine = AGENT_BOARD[B.BUILD if kind == B.BUILD else "review"]
        if name not in mine:
            return f"{kind} 서브에이전트가 쓰는 칠판 툴은 {' · '.join(mine)}다({name}은 쓰지 않는다)."
        if name == "get_task" and (kind == B.BUILD) != (args.get("role") == B.BUILD):
            want = "role='build'" if kind == B.BUILD else "role=review 이름(review-1 등)"
            return f"{kind} 서브에이전트는 {want}로 get_task를 부른다(받은 role: {args.get('role') or '없음'})."
        return None
    if tool == "Skill":
        if args.get("skill") in role.get("skills", []):
            return None
        return f"{kind} 서브에이전트가 쓰는 스킬은 {' · '.join(role.get('skills') or ['없음'])}다."
    if tool not in role.get("tools", []):
        return f"{kind} 서브에이전트가 쓰는 일 툴은 {' · '.join(role.get('tools') or ['없음'])}다({tool}은 쓰지 않는다)."
    return None


# 훅 4개 ---------------------------------------------------------------------------

def pre_tool_use(root: str | Path, inp: dict, roles: dict | None = None) -> dict:
    """[PreToolUse] 단위를 잡지 않은 서브에이전트의 일 툴은 거절한다. 메인 · 칠판 툴은 보지 않는다.
    (4단계) roles를 주면 먼저 역할 나누기(role_split)를 본다: 메인의 일 툴, 남의 역할 툴은 단위를 잡았어도 거절한다."""
    agent, tool = inp.get("agent_id"), inp.get("tool_name", "")
    if roles is not None:
        why = role_split(inp, roles)
        if why:
            _note(root, "PreToolUse", "deny", agent, tool=tool, rule="role", kind=inp.get("agent_type") or None)
            return _deny(why)
    if not agent or _is_board(tool) or tool in ANY_ROLE:    # ToolSearch는 get_task 전에도 쓴다(칠판 툴 스키마 읽기)
        return {}
    if B.agent_units(root, agent):
        return {}
    _note(root, "PreToolUse", "deny", agent, tool=tool)
    return _deny("칠판 단위를 잡지 않은 서브에이전트는 일 툴을 쓰지 않는다. get_task가 거절했거나(stop) 이미 제출했으면 "
                 "받은 report 한 줄만 돌려주고 멈춘다. 아직 잡지 않았으면 get_task(task_id, role)부터 부른다.")


def post_tool_use(root: str | Path, inp: dict) -> dict:
    """[PostToolUse] get_task가 되면 단위에 agent_id를 묶는다. 교대 중이면 단위를 잡은 서브에이전트의 일 툴 결과에 알림을 붙인다."""
    agent, tool = inp.get("agent_id"), inp.get("tool_name", "")
    if not agent:
        return {}
    if tool == BOARD_TOOL + "get_task":
        got = tool_result(inp.get("tool_response"))
        args = inp.get("tool_input") or {}
        if got and got.get("ok"):
            B.bind_agent(root, agent, args.get("task_id", ""), args.get("role", ""))
        return {}
    if _is_board(tool) or not B.drain_on(root):
        return {}
    units = B.agent_units(root, agent)
    if not units:
        return {}
    _note(root, "PostToolUse", "remind", agent, tool=tool, units=units)
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": drain_reminder(units)}}


def subagent_stop(root: str | Path, inp: dict) -> dict:
    """[SubagentStop] 잡은 단위를 제출하지 않았으면 멈추지 못하게 막는다. 이유는 서브에이전트의 다음 지시가 된다."""
    agent = inp.get("agent_id")
    units = B.agent_units(root, agent) if agent else []
    if not units:
        return {}
    _note(root, "SubagentStop", "block", agent, units=units, again=bool(inp.get("stop_hook_active")) or None)
    return {"decision": "block",
            "reason": (f"{', '.join(units)}를 잡고 아직 제출하지 않았다 — 멈추기 전에 제출한다: {_submit_how(units)}. "
                       "사람이 정할 것이면 raise_question. 그다음 받은 report 한 줄만 돌려준다.")}


def stop(root: str | Path, inp: dict) -> dict:
    """[Stop] 메인이 dispatch나 session_handoff를 남기고 멈추려 하면 막는다.
    ask_human · wait · stop · finish와 백그라운드 작업이 도는 때는 놓아준다(감독이 턴 끝에서 맡는다)."""
    if inp.get("background_tasks"):
        return {}
    nxt = B.peek(root)["next"]
    action = nxt["action"]
    if action == "dispatch":
        names = ", ".join(f"{u['task_id']}/{u['role']}" for u in nxt["units"])
        reason = (f"아직 멈추지 않는다 — next_action이 dispatch다(보낼 단위: {names}). 단위마다 서브에이전트를 띄우고"
                  "(run_in_background: false) 다 돌아오면 다시 next_action을 부른다.")
    elif action == "session_handoff":
        reason = ("아직 멈추지 않는다 — 교대 중이고 실행 중인 단위가 없다. board를 읽고 session_handoff로 이 세션 한 줄을 "
                  "남긴 뒤 next_action을 부른다(stop이 나오면 멈춘다).")
    else:
        return {}
    _note(root, "Stop", "block", None, action=action, again=bool(inp.get("stop_hook_active")) or None)
    return {"decision": "block", "reason": reason}


RULES: dict[str, Callable[[str | Path, dict], dict]] = {
    "PreToolUse": pre_tool_use,
    "PostToolUse": post_tool_use,
    "SubagentStop": subagent_stop,
    "Stop": stop,
}


def decision(out: dict) -> str | None:
    """훅 출력의 결정 한 단어: deny · block · remind. 아무것도 하지 않았으면 None."""
    spec = out.get("hookSpecificOutput") or {}
    if spec.get("permissionDecision") == "deny":
        return "deny"
    if out.get("decision") == "block":
        return "block"
    if spec.get("additionalContext"):
        return "remind"
    return None


def sdk_hooks(root: str | Path, record: Callable[[dict, dict], None] | None = None,
              roles: dict | None = None) -> dict:
    """ClaudeAgentOptions(hooks=...)에 넣을 콜백. 판단 함수를 감독 프로세스 안에서 부른다.
    칠판 파일 잠금을 기다리는 동안 SDK 메시지 처리가 멈추지 않게 판단은 스레드에서 돌린다.
    콜백이 오류를 내면 SDK가 CLI에 오류로 돌려주고, CLI는 그 훅을 결정 없음으로 보고 이어 간다.
    (4단계) 단 PreToolUse는 on_failure="block"이다: 판단이 오류를 내면 그 툴을 막는다(SDK 0.2.177+).
    허용 목록이 세션 전체에 걸리므로, 역할 나누기가 죽었을 때 그대로 지나가면 메인이 일 툴을 쓰게 된다.
    판단 함수는 의견이 없으면 {}를 돌려준다(None을 돌려주면 막힌다).
    roles를 주면 PreToolUse가 역할 나누기까지 한다(4단계)."""
    from claude_agent_sdk import HookMatcher
    root = Path(root)
    rules = dict(RULES)
    if roles is not None:
        rules["PreToolUse"] = functools.partial(pre_tool_use, roles=roles)

    def callback(rule: Callable[[str | Path, dict], dict]):
        async def run(inp: dict, tool_use_id: str | None, context: Any) -> dict:
            out = await asyncio.to_thread(rule, root, inp)
            if record:
                record(inp, out)
            return out
        return run

    return {event: [HookMatcher(hooks=[callback(rule)], on_failure="block" if event == "PreToolUse" else None)]
            for event, rule in rules.items()}
