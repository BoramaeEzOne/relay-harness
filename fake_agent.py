#!/usr/bin/env python3
"""fake_agent.py — 진짜 Claude 대신 쓰는 가짜 서브에이전트(build · review).

진짜 서브에이전트처럼 task_id와 role만 받고 칠판 툴로만 주고받는다:
  get_task → (일) → submit_handoff | submit_verdict | raise_question
메인에게 돌려주는 것은 칠판이 준 report 한 줄뿐이다.

진짜 CLI처럼 툴을 부를 때마다 교대 규칙 훅(hooks.py)을 같은 자리에서 부른다: PreToolUse → 툴 → PostToolUse,
멈출 때 SubagentStop. 훅 입력은 진짜 SDK에서 본 모양을 따른다(agent_id · agent_type, MCP 툴의 tool_response는
칠판 응답 JSON 글).
  - build 단위 하나는 일 툴 두 번이다(구현 Edit → 시험 Bash). 감독이 보는 걸음(단위 i)은 그 둘 사이에 있다.
    교대 알림은 일 툴 결과에 붙어 온다(PostToolUse). 알림을 받으면 그 단위를 마치고 paused handoff를 낸다.
    교대 표시(drain.flag)는 보지 않는다.
  - review는 일 툴 두 번(Read → 판단 → Bash) 뒤 판정을 낸다. 교대 알림을 받아도 하던 review는 끝낸다.

가짜 일의 단위, rework를 낼 review, 질문, 교대가 켜지는 시점은 fake_tasks.json의 "fake"가 정한다.
대본의 목록에 든 단위는 한 번씩 이렇게 한다:
  late_start  교대 표시가 켜진 뒤에야 뜬다(get_task가 거절한다)
  vanish      잡기만 하고 제출 없이 끝난다. SubagentStop이 막아도 듣지 않아, 막기가 한도를 넘으면 CLI처럼 풀어 준다
              (감독이 턴 끝에서 잡힌 단위를 풀어야 하는 경우)
  forget      제출을 잊고 멈추려 한다. SubagentStop이 막으면 그 이유대로 제출하고 멈춘다
  stray       get_task에서 거절된 뒤에도 일 툴을 써 본다. PreToolUse가 거절한다
  hang        (4단계) 잡은 뒤 멈춰 아무것도 보내지 않는다. 감독이 턴을 끊거나 세션을 닫으면 함께 멈춘다
  trespass    (4단계) 잡은 뒤 남의 역할 툴을 써 본다(build는 메인 툴 next_action, review는 Edit). 역할 나누기가 거절한다
대본의 roles(역할마다 일 툴)를 주면 PreToolUse가 역할 나누기까지 한다(hooks.role_split).

혼자 돌려 보기(칠판 서버를 따로 띄워 붙는다):
  python fake_agent.py --board runs/demo T1 build
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import re
import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import board as B
import hooks as H

HERE = Path(__file__).resolve().parent
SERVER = HERE / "board_server.py"
Call = Callable[[str, dict], Awaitable[dict]]
Submit = tuple[str, dict]       # 단위를 끝내는 칠판 툴과 그 인자


@asynccontextmanager
async def connect(root: Path):
    """칠판 서버를 stdio로 띄우고 툴 호출 함수를 준다. 진짜 세션에서는 .mcp.json 연결이 이 자리다."""
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER), "--board", str(root)])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            async def call(tool: str, args: dict) -> dict:
                res = await session.call_tool(tool, args)
                text = res.content[0].text if res.content else ""
                if res.isError:
                    raise RuntimeError(f"{tool} 툴 오류: {text}")
                return res.structuredContent if res.structuredContent is not None else json.loads(text)

            yield call


@dataclass
class World:
    """가짜 에이전트가 남기는 흔적(테스트가 본다)과 가짜 일의 대본."""
    root: Path
    fake: dict
    unit_s: float = 0.05        # build 단위 하나에 걸리는 시간
    review_s: float = 0.2       # review 하나에 걸리는 시간
    quiet: bool = False
    story: bool = True          # False면 대본의 교대 사건(교대 켜기·늦게 뜨기)을 하지 않는다
    hooks: bool = True          # False면 훅을 부르지 않는다(시험: 훅이 없으면 교대 알림도 없다)
    roles: dict | None = None   # (4단계) 역할 나누기. 주면 PreToolUse가 hooks.role_split까지 본다
    trace: list[dict] = field(default_factory=list)
    used: set[str] = field(default_factory=set)
    on_step: Callable[[dict], Awaitable[None]] | None = None    # 가짜 메인 세션이 걸음마다 감독에게 보여 준다

    async def step(self, ev: dict) -> None:
        """에이전트의 한 걸음(단위를 잡음·거절됨·build 단위 하나 끝)을 밖에 알린다. 진짜 SDK에서는 서브에이전트 메시지 자리다."""
        if self.on_step:
            await self.on_step(ev)

    def once(self, key: str) -> bool:
        """대본의 한 번짜리 사건이 처음이면 True."""
        if not self.story or key in self.used:
            return False
        self.used.add(key)
        return True

    def listed(self, key: str, unit: str) -> bool:
        """대본의 목록(late_start · vanish · forget · stray · hang · trespass)에 든 단위이고 아직 하지 않았으면 True."""
        return unit in self.fake.get(key, []) and self.once(f"{key}:{unit}")

    async def wait_for_drain(self, timeout: float = 10.0) -> None:
        """늦게 뜨는 에이전트의 출발 시각(대본 장치). 에이전트의 판단에는 쓰지 않는다."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while not B.drain_on(self.root):
            if loop.time() > end:
                raise RuntimeError("교대 표시가 켜지지 않았다 — 대본의 drain_after_unit을 확인한다")
            await asyncio.sleep(0.01)

    def script(self, task_id: str) -> dict:
        return self.fake.get("tasks", {}).get(task_id, {})

    def units(self, task_id: str) -> list[str]:
        return self.script(task_id).get("units") or self.fake.get("units") or ["일"]

    def say(self, text: str) -> None:
        if not self.quiet:
            print(text, flush=True)


class Agent:
    """가짜 서브에이전트 하나의 툴 부르기. 진짜 CLI처럼 툴마다 PreToolUse → 툴 → PostToolUse 훅을,
    멈출 때 SubagentStop 훅을 부른다. 훅이 무엇을 알려 주었는지만 보고 움직인다."""

    def __init__(self, world: World, call: Call, task_id: str, role: str):
        self.world, self.call = world, call
        self.task, self.role = task_id, role
        self.id = uuid.uuid4().hex[:17]                     # 진짜 CLI의 agent_id 자리(16진 17자)
        self.type = B.BUILD if role == B.BUILD else "review"
        self.told = False                                   # 교대 알림을 받았나

    def _hook(self, rule: Callable[[Path, dict], dict], event: str, **fields) -> dict:
        if not self.world.hooks:
            return {}
        return rule(self.world.root, {"session_id": "fake", "transcript_path": "", "cwd": str(HERE),
                                      "permission_mode": "dontAsk", "agent_id": self.id, "agent_type": self.type,
                                      "hook_event_name": event, **fields})

    def _trace(self, ev: str, **fields) -> None:
        self.world.trace.append({"ev": ev, "task": self.task, "role": self.role, "agent": self.id, **fields})

    async def board(self, tool: str, args: dict) -> dict:
        """칠판 툴(MCP). PostToolUse에 실리는 tool_response는 진짜처럼 칠판 응답 JSON 글이다."""
        async def run() -> tuple[dict, str]:
            res = await self.call(tool, args)
            return res, json.dumps(res, ensure_ascii=False, separators=(",", ":"))
        return await self._use(H.BOARD_TOOL + tool, args, run)

    async def work(self, tool: str, args: dict) -> dict:
        """일 툴. 가짜라서 하는 일은 없고 훅만 부른다."""
        async def run() -> tuple[dict, dict]:
            return {"ok": True}, {"stdout": "", "stderr": "", "interrupted": False}
        return await self._use(tool, args, run)

    async def _use(self, tool: str, args: dict, run: Callable[[], Awaitable[tuple]]) -> dict:
        use_id = f"toolu_{uuid.uuid4().hex[:24]}"
        pre = self._hook(functools.partial(H.pre_tool_use, roles=self.world.roles), "PreToolUse",
                         tool_name=tool, tool_input=args, tool_use_id=use_id)
        spec = pre.get("hookSpecificOutput") or {}
        if spec.get("permissionDecision") == "deny":
            self._trace("denied", tool=tool, why=spec.get("permissionDecisionReason", ""))
            return {"ok": False, "denied": spec.get("permissionDecisionReason", "")}
        res, response = await run()
        post = self._hook(H.post_tool_use, "PostToolUse", tool_name=tool, tool_input=args,
                          tool_response=response, tool_use_id=use_id)
        if ((post.get("hookSpecificOutput") or {}).get("additionalContext") or "").startswith(H.DRAIN_HEAD):
            self.told = True
            self._trace("told", tool=tool)
        return res

    async def stop(self, submit: Submit | None = None) -> dict | None:
        """멈춘다. SubagentStop 훅이 막으면 그 이유대로 submit(잡은 단위 제출)을 하고 다시 멈춘다. 그 제출 결과를 돌려준다.
        submit이 없으면(듣지 않음) 다시 멈추려 하고, 툴 호출 없이 이어진 막기가 한도를 넘으면 CLI처럼 그다음 막기를 무시한다."""
        res, blocked, active = None, 0, False
        while True:
            out = self._hook(H.subagent_stop, "SubagentStop", stop_hook_active=active, agent_transcript_path="",
                             last_assistant_message="", background_tasks=[], session_crons=[])
            if out.get("decision") != "block":
                return res
            self._trace("stop_blocked", reason=out.get("reason", ""))
            if blocked >= H.STOP_BLOCK_CAP:
                self._trace("stop_forced")
                return res
            blocked, active = blocked + 1, True
            if submit:
                res = await self.board(*submit)
                submit, blocked = None, 0               # 툴을 부르면 다시 센다


async def run_agent(call: Call, world: World, task_id: str, role: str) -> str:
    """서브에이전트 하나. 받는 것은 task_id와 role뿐이고, 돌려주는 것은 report 한 줄이다."""
    agent = Agent(world, call, task_id, role)
    unit = f"{task_id}/{role}"
    if world.listed("late_start", unit):
        await world.wait_for_drain()        # 교대 전에 보냈지만 교대 표시가 켜진 뒤에야 뜬 에이전트
    got = await agent.board("get_task", {"task_id": task_id, "role": role})
    if not got["ok"]:
        world.trace.append({"ev": "refused", "task": task_id, "role": role, "line": got["report"]})
        await world.step({"ev": "refused", "task": task_id, "role": role})
        if world.listed("stray", unit):
            await agent.work("Read", {"file_path": f"{task_id}.py"})        # 거절됐는데도 일 툴을 써 본다
        await agent.stop()
        return got["report"]
    world.trace.append({"ev": "brief", "task": task_id, "role": role, "round": got["round"],
                        "session": got["session"], "brief": got["brief"]})
    await world.step({"ev": "claim", "task": task_id, "role": role})
    if world.listed("hang", unit):
        world.trace.append({"ev": "hang", "task": task_id, "role": role, "session": got["session"]})
        await asyncio.Event().wait()        # 끝나지 않는다. 감독이 턴을 끊거나 세션을 닫으면 함께 취소된다
    if world.listed("trespass", unit):      # 남의 역할 툴을 써 본다. 역할 나누기가 켜져 있으면 거절된다
        if role == B.BUILD:
            await agent.board("next_action", {})
        else:
            await agent.work("Edit", {"file_path": f"{task_id}.py"})
    if world.listed("vanish", unit):
        world.trace.append({"ev": "vanish", "task": task_id, "role": role, "session": got["session"]})
        await agent.stop()                  # 막혀도 듣지 않는다
        return f"{unit} — (가짜) 제출 없이 끝남"
    submit = await (_build if role == B.BUILD else _review)(agent, got)
    if world.listed("forget", unit):
        world.trace.append({"ev": "forget", "task": task_id, "role": role, "session": got["session"]})
        res = await agent.stop(submit)      # 제출을 잊고 멈추려 한다 → 막히면 그 이유대로 제출한다
    else:
        res = await agent.board(*submit)
        await agent.stop()
    line = res["report"] if res else f"{unit} — (가짜) 제출 없이 끝남"
    world.trace.append({"ev": "report", "task": task_id, "role": role, "line": line})
    return line


async def _build(agent: Agent, got: dict) -> Submit:
    """build 단위를 차례로 한다. 단위마다 구현(Edit) → 시험(Bash). 교대 알림을 받았으면 그 단위를 마치고 paused를 낸다."""
    world = agent.world
    task_id, rnd, brief, sno = got["task_id"], got["round"], got["brief"], got["session"]
    script = world.script(task_id)
    units = world.units(task_id)
    n = len(units)
    asks = script.get("ask") or []              # 질문 하나(dict) 또는 차례로 물을 질문 목록. 답을 받은 수만큼 지나간다
    asks = [asks] if isinstance(asks, dict) else asks
    answered = len(brief.get("answers", []))
    if answered < len(asks) and asks[answered].get("round", 1) == rnd:
        ask = asks[answered]
        return "raise_question", {"task_id": task_id, "role": B.BUILD, "question": ask["question"],
                                  "kind": ask.get("kind", "decide"),
                                  "why": ask.get("why", ""), "recommend": ask.get("recommend", "")}
    start = 1
    if brief.get("resume"):                     # 멈춘 handoff 한 줄의 '다음: k/n'부터 잇는다
        m = re.search(r"다음:\s*(\d+)/", brief["resume"]["line"])
        start = int(m.group(1)) if m else 1
    for i in range(start, n + 1):
        await agent.work("Edit", {"file_path": f"{task_id}.py", "unit": f"{i}/{n} {units[i - 1]}"})
        await asyncio.sleep(world.unit_s)
        world.trace.append({"ev": "unit", "task": task_id, "round": rnd, "unit": i, "session": sno})
        await world.step({"ev": "unit", "task": task_id, "role": B.BUILD, "unit": i})   # 감독이 교대 표시를 켤 수 있다
        if script.get("drain_after_unit") == i and world.once(f"drain:{task_id}"):
            B.set_drain(world.root, True, f"가짜 감독: {task_id} 단위 {i} 뒤 context 60%")
            world.say(f"[감독 흉내] context 60% — 교대 표시를 켠다 ({task_id} build 단위 {i}/{n} 중)")
        await agent.work("Bash", {"command": f"시험 {task_id} {i}/{n}"})     # 단위를 마치는 시험
        if i < n and agent.told:                # 교대 알림을 받았다: 이 단위에서 멈춘다
            line = f"{task_id} r{rnd} build {i}/{n} 단위 끝({units[i - 1]}) → 다음: {i + 1}/{n} {units[i]}"
            return "submit_handoff", {"task_id": task_id, "status": "paused", "line": line}
    notes = [f"{start}/{n}부터 이어서"] if start > 1 else []
    notes += [f"rework 반영: {x}" for rw in brief.get("rework", []) for x in rw["reasons"]]
    notes += [f"답 반영({a['id']}): {a['a']}" for a in brief.get("answers", [])]
    line = f"{task_id} r{rnd} build {n}/{n} 단위 끝" + "".join(f" | {x}" for x in notes)
    return "submit_handoff", {"task_id": task_id, "status": "done", "line": line[:200]}


async def _review(agent: Agent, got: dict) -> Submit:
    """review 하나. build 결과를 읽고(Read) 판단한 뒤 시험을 돌려(Bash) 판정을 정한다. 교대 알림을 받아도 끝낸다."""
    world = agent.world
    task_id, role, rnd, brief = got["task_id"], got["role"], got["round"], got["brief"]
    await agent.work("Read", {"file_path": f"{task_id}.py"})
    await asyncio.sleep(world.review_s)
    await agent.work("Bash", {"command": f"시험 {task_id}"})
    rw = world.script(task_id).get("rework")
    verdict, line, reasons = "pass", f"{task_id} r{rnd} {role}: build handoff 확인", []
    if rw and rw["reviewer"] == role:
        if rnd == rw.get("round", 1):
            verdict, line, reasons = "rework", f"{task_id} r{rnd} {role}: {rw['reason']}", [rw["reason"]]
        elif rw["reason"] not in brief["build_handoff"]:        # 지난 이유를 build가 받았는지 본다
            verdict, line, reasons = "rework", f"{task_id} r{rnd} {role}: 지난 rework가 반영되지 않았다", [rw["reason"]]
        else:
            line = f"{task_id} r{rnd} {role}: 지난 rework 반영 확인"
    return "submit_verdict", {"task_id": task_id, "role": role, "verdict": verdict, "line": line, "reasons": reasons}


async def _run_alone(root: Path, task_id: str, role: str, tasks_file: Path) -> str:
    spec = json.loads(tasks_file.read_text(encoding="utf-8"))
    world = World(root, spec.get("fake", {}), quiet=True, story=False)
    async with connect(root) as call:
        return await run_agent(call, world, task_id, role)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="가짜 서브에이전트 하나를 돌린다(칠판 서버를 따로 띄운다)")
    ap.add_argument("task_id")
    ap.add_argument("role")
    ap.add_argument("--board", default=str(HERE / "runs" / "demo"), help="칠판 폴더")
    ap.add_argument("--tasks", default=str(HERE / "fake_tasks.json"), help="가짜 대본이 든 일 목록")
    args = ap.parse_args(argv)
    print(asyncio.run(_run_alone(Path(args.board).resolve(), args.task_id, args.role, Path(args.tasks))))
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
