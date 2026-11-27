#!/usr/bin/env python3
"""fake_session.py — 진짜 Claude 대신 쓰는 가짜 메인 세션. 감독은 진짜 SDK 세션과 똑같이 다룬다.

  open() → turn(prompt)가 이벤트를 하나씩 낸다 → context() · running() → close()

- 칠판 MCP 서버를 진짜 stdio로 띄우고 메인 규칙(sdk_session.MAIN_RULES)대로 next_action만 따른다.
  dispatch면 가짜 서브에이전트(fake_agent.run_agent)를 한꺼번에 띄우고 다 돌아올 때까지 기다린다.
  ask_human · wait · stop · finish를 받으면 턴을 끝낸다.
- context 사용률은 가짜로 늘어난다. 메인이 툴을 부르거나 보고 한 줄을 받을 때마다 per_call%씩,
  대본의 jumps가 정한 걸음에서는 한 번에 오른다.
- 대본(fake_sessions.json의 main)이 정하면 턴을 일찍 끝내거나(early_end), 세션이 handoff 없이 죽거나(crash),
  서브에이전트를 백그라운드로 띄우고 턴을 끝낸다(background: 보고는 다음 턴에 온다. SDK의 기본 동작).
- 서브에이전트의 걸음(잡음 · 거절됨 · build 단위 하나 끝)도 이벤트로 낸다. 감독이 그 이벤트를 다 볼 때까지
  그 에이전트는 기다린다. 그래서 같은 대본이면 교대 표시는 언제나 같은 걸음에서 켜진다.
- 가짜 서브에이전트는 언제나 교대 규칙 훅을 부른다(대본의 "hooks": false면 부르지 않는다).
  메인의 Stop 훅은 대본의 stop_hook이 켤 때만 부른다. 막히면 이유대로 이어서 하고, stubborn이면 듣지 않고 다시
  끝내려 한다. 툴 호출 없이 이어진 막기가 8번을 넘으면 진짜 CLI처럼 그다음 막기를 무시하고 턴을 끝낸다.
  (stop_hook이 없는 대본은 2단계처럼 감독의 다시 보내기를 시험한다.)
- (4단계) 감독이 interrupt()로 턴을 끊으면 도는 서브에이전트를 함께 멈추고 턴을 끝낸다(진짜 CLI의 Esc).
  대본의 loop_on_wait이면 wait을 받아도 턴을 끝내지 않고 next_action만 되풀이한다(감독이 끊어야 끝난다).
  대본의 roles를 주면 메인의 툴마다 역할 나누기(PreToolUse)를 부른다. greedy면 첫 턴에 일 툴(Read)을 한 번 써 본다.
- (4단계) 대본의 usage_limit이면 그 턴에서 툴 after_calls번 뒤 사용 한도에 걸린다: 한도 이벤트(풀리는 시각은
  resets_in초 뒤, 없으면 모름)와 한도 메시지를 내고 턴을 오류로 끝낸다(진짜 CLI가 429에서 멈추는 것과 같다).
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import AsyncIterator

import board as B
import hooks as H
from fake_agent import HERE, World, connect, run_agent
from fake_main import compose_handoff
from main_session import Event, SessionDied

SCRIPTS = HERE / "fake_sessions.json"
TASKS = HERE / "fake_tasks.json"


def load_script(name: str) -> dict:
    scripts = json.loads(SCRIPTS.read_text(encoding="utf-8"))
    if name not in scripts:
        raise KeyError(f"가짜 대본이 없다: {name} (있는 것: {', '.join(scripts)})")
    return scripts[name]


class FakeRun:
    """대본 하나로 감독을 돌릴 때의 가짜 세계. 세션이 바뀌어도 가짜 에이전트의 세계(World)는 이어진다."""

    def __init__(self, root: Path, script: dict, quiet: bool = True):
        self.root = Path(root)
        self.script = script
        self.world = World(self.root, script.get("agents", {}), quiet=quiet, hooks=script.get("hooks", True),
                           roles=script.get("roles"))
        self.sessions: list[FakeMainSession] = []
        self.asked: list[dict] = []

    @classmethod
    def start(cls, root: Path, script: str | dict, quiet: bool = True, tasks: Path = TASKS) -> "FakeRun":
        """칠판을 가짜 일 목록으로 새로 만들고 대본을 읽는다."""
        script = load_script(script) if isinstance(script, str) else script
        B.init_board(root, json.loads(Path(tasks).read_text(encoding="utf-8")), force=True)
        return cls(root, script, quiet)

    def open(self, k: int) -> "FakeMainSession":
        session = FakeMainSession(self.root, self.world, self.script.get("main", {}), k)
        self.sessions.append(session)
        return session

    async def answer(self, q: dict) -> str | None:
        """사람 대신 대본의 answers로 답한다(시험용). 대본에 없으면 None."""
        self.asked.append(q)
        return self.script.get("answers", {}).get(q["id"])


def _step_key(ev: dict) -> str:
    """대본이 걸음을 가리키는 이름: 'T3/build#1'(build 단위 1 끝), 'T1/review-2@claim', '…@refused'."""
    unit = f"{ev['task']}/{ev['role']}"
    return f"{unit}#{ev['unit']}" if ev["ev"] == "unit" else f"{unit}@{ev['ev']}"


def _step_say(ev: dict) -> str:
    unit = f"{ev['task']}/{ev['role']}"
    return {"claim": f"{unit} 잡음", "refused": f"{unit} 시작 안 함"}.get(ev["ev"], f"{unit} 단위 {ev.get('unit')} 끝")


def _result_say(name: str, res: dict) -> str:
    if name == "next_action":
        if res["action"] == "dispatch":
            return "next_action → dispatch " + ", ".join(
                f"{u['task_id']}/{u['role']}" + (" (이어서)" if u.get("resume") else "") for u in res["units"])
        return f"next_action → {res['action']} — {res['why']}"
    if name == "board":
        return f"board → S{res['session']} {res['done']} done · 지난 handoff: {res['last_session_handoff'] or '없음'}"
    return f"{name} → {res.get('report') or res.get('error', '')}"


class FakeMainSession:
    """가짜 메인 세션 하나(감독이 연 k번째 세션). 칠판 서버 프로세스 하나와 MCP 연결 하나를 쓴다."""

    def __init__(self, root: Path, world: World, main: dict, k: int):
        self.root, self.world, self.k = Path(root), world, k
        ctx = main.get("context", {})
        mine = lambda items: [x for x in items if x.get("session", 1) == k]     # noqa: E731
        self.pct = float(ctx.get("start", 5))
        self.per_call = float(ctx.get("per_call", 1))
        self.jumps = {x["at"]: float(x["to"]) for x in mine(ctx.get("jumps", []))}
        self.crash_at = {x["at"] for x in mine(main.get("crash", []))}
        self.early = mine(main.get("early_end", []))
        self.background = bool(main.get("background"))
        self.stop_hook = bool(main.get("stop_hook"))    # 턴을 끝내려 할 때 Stop 훅을 부른다(진짜 세션처럼)
        self.stubborn = bool(main.get("stubborn"))      # Stop 훅이 막아도 듣지 않고 다시 끝내려 한다
        self.loop_on_wait = bool(main.get("loop_on_wait"))  # (4단계) wait을 받아도 턴을 끝내지 않는다
        self.greedy = bool(main.get("greedy"))          # (4단계) 첫 턴에 일 툴(Read)을 한 번 써 본다
        self.deaf = bool(main.get("deaf"))              # (4단계) 끊어도 턴이 끝나지 않는다(감독의 grace_s를 시험)
        self.usage_limits = {x.get("turn", 1): x for x in mine(main.get("usage_limit", []))}  # (4단계) 한도에 걸리는 턴
        self.stop_blocks: list[str] = []                # Stop 훅이 막은 이유(차례대로, 시험이 본다)
        self.denied: list[dict] = []                    # (4단계) 역할 나누기가 거절한 메인의 툴
        self.cuts = 0                                   # (4단계) 감독이 턴을 끊은 횟수
        self.waits = 0                                  # (4단계) next_action이 wait을 낸 횟수
        self._cut = asyncio.Event()
        self.forced = 0                                 # 막기가 한도를 넘어 CLI가 턴을 끝낸 횟수
        self._blocked = 0                               # 툴 호출 없이 이어진 막기 수
        self.turns = 0
        self.prompts: list[str | None] = []
        self.calls: list[str] = []                  # 메인이 부른 칠판 툴(차례대로)
        self.dispatches: list[list[dict]] = []
        self.call = None
        self.opened_at: float | None = None
        self.closed: dict | None = None             # 닫힌 시각과 그때 교대 표시가 켜져 있었는지(시험이 본다)
        self._stack: AsyncExitStack | None = None
        self._flight: dict | None = None            # 띄워 놓고 아직 다 돌아오지 않은 서브에이전트들

    async def open(self) -> None:
        self.opened_at = time.monotonic()
        self._stack = AsyncExitStack()
        self.call = await self._stack.enter_async_context(connect(self.root))

    async def close(self) -> None:
        await self._land()
        if self._stack:
            stack, self._stack = self._stack, None
            await stack.aclose()
        if self.closed is None:
            self.closed = {"at": time.monotonic(), "drain": B.drain_on(self.root)}

    async def context(self) -> dict:
        return {"percent": round(self.pct, 1)}

    def running(self) -> list[str]:
        if not self._flight:
            return []
        return [name for name, t in zip(self._flight["names"], self._flight["agents"]) if not t.done()]

    async def interrupt(self) -> None:
        """감독이 턴을 끊는다(진짜 SDK의 interrupt). 턴은 도는 서브에이전트를 멈추고 끝 이벤트를 낸다."""
        self.cuts += 1
        if not self.deaf:
            self._cut.set()

    def _pre(self, tool: str, args: dict) -> str | None:
        """대본의 roles가 있으면 메인의 툴에 역할 나누기(PreToolUse)를 부른다. 거절이면 그 이유."""
        if self.world.roles is None:
            return None
        out = H.pre_tool_use(self.root, {"session_id": "fake", "transcript_path": "", "cwd": str(HERE),
                                         "permission_mode": "dontAsk", "hook_event_name": "PreToolUse",
                                         "tool_name": tool, "tool_input": args, "tool_use_id": f"main-{tool}"},
                             roles=self.world.roles)
        spec = out.get("hookSpecificOutput") or {}
        if spec.get("permissionDecision") != "deny":
            return None
        self.denied.append({"tool": tool, "why": spec.get("permissionDecisionReason", "")})
        return spec.get("permissionDecisionReason", "")

    def _limit(self) -> int | None:
        """대본이 정한 이번 턴의 툴 호출 한도(넘으면 턴을 일찍 끝낸다). 없으면 None."""
        for e in self.early:
            if e.get("turn") in (None, self.turns):
                return int(e["after_calls"])
        return None

    async def _tool(self, name: str, args: dict) -> tuple[dict, Event]:
        why = self._pre(H.BOARD_TOOL + name, args)
        if why:     # 메인 칠판 툴은 거절되지 않아야 한다. 거절되면 대본이나 역할 나누기가 틀린 것이다
            raise RuntimeError(f"(가짜) 메인의 {name}이 역할 나누기에 거절됐다: {why}")
        res = await self.call(name, args)
        self.calls.append(name)
        if name == "next_action" and res.get("action") == "wait":
            self.waits += 1
        self.pct += self.per_call
        self._blocked = 0                               # 툴을 부르면 이어진 막기 수를 다시 센다
        return res, Event("tool", say=_result_say(name, res), data={"tool": name, "args": args, "result": res})

    def _may_end(self, background: list[str] | None = None) -> bool:
        """턴을 끝내려 한다. 대본의 stop_hook이면 진짜 세션처럼 Stop 훅을 부르고, 막히면 False(이어서 한다).
        툴 호출 없이 8번 이어서 막힌 뒤의 막기는 진짜 CLI처럼 무시하고 끝낸다."""
        if not self.stop_hook:
            return True
        tasks = [{"id": x, "type": "subagent", "status": "running", "description": x} for x in background or []]
        out = H.stop(self.root, {"session_id": "fake", "transcript_path": "", "cwd": str(HERE),
                                 "permission_mode": "dontAsk", "hook_event_name": "Stop",
                                 "stop_hook_active": self._blocked > 0, "last_assistant_message": "",
                                 "background_tasks": tasks, "session_crons": []})
        if out.get("decision") != "block":
            return True
        self.stop_blocks.append(out["reason"])
        if self._blocked >= H.STOP_BLOCK_CAP:
            self.forced += 1
            self._blocked = 0
            return True
        self._blocked += 1
        return False

    async def turn(self, prompt: str | None) -> AsyncIterator[Event]:
        self.turns += 1
        self.prompts.append(prompt)
        limit, n = self._limit(), 0
        if self._flight:                            # 백그라운드 보고가 와서 열린 턴
            async for ev in self._collect():
                yield ev
        todo = ["board"] if self.turns == 1 else []     # 새 세션은 칠판 요약부터 읽는다
        if self.greedy and self.turns == 1:             # 메인이 일 툴을 써 본다. 역할 나누기가 거절한다
            why = self._pre("Read", {"file_path": "README.md"})
            yield Event("tool", say=f"Read → {'거절: ' + why[:60] if why else '됨'}",
                        data={"tool": "Read", "result": {"ok": not why, "denied": why}})
        while True:
            if self._cut.is_set():                      # 감독이 턴을 끊었다: 도는 서브에이전트도 멈춘다
                self._cut.clear()
                await self._land()
                yield Event("end", say="(가짜) 감독이 턴을 끊었다 — 도는 서브에이전트도 멈췄다")
                return
            hit = self.usage_limits.get(self.turns)
            if hit and n >= int(hit.get("after_calls", 0)):     # 사용 한도: 다음 API 요청이 429로 거절된다
                resets_in = hit.get("resets_in")
                text = hit.get("text", "You've hit your 5-hour limit")
                yield Event("limit", data={"status": "rejected", "type": hit.get("type", "five_hour"), "text": text,
                                           "resets_at": time.time() + resets_in if resets_in is not None else None})
                yield Event("text", say=text, data={"text": text})
                yield Event("end", say="턴 끝(success, 오류)", data={"is_error": True})
                return
            if limit is not None and n >= limit:
                if self._may_end():
                    yield Event("end", say="(가짜) 할 일이 남았지만 턴을 끝낸다")
                    return
                yield Event("text", say=f"Stop 훅이 막았다 — {self.stop_blocks[-1][:90]}")
                if not self.stubborn:
                    limit = None                    # 이유대로 이어서 한다
                continue
            if todo:
                _, ev = await self._tool(todo.pop(0), {})
                n += 1
                yield ev
                continue
            act, ev = await self._tool("next_action", {})
            n += 1
            yield ev
            kind = act["action"]
            if kind == "dispatch":
                n += 1
                async for ev in self._launch(act["units"]):
                    yield ev
                if self.background and self._may_end(self.running()):
                    yield Event("end", say="서브에이전트를 백그라운드로 띄웠다 — 보고는 다음 턴에 온다")
                    return
                async for ev in self._collect():
                    yield ev
            elif kind == "session_handoff":
                view, ev = await self._tool("board", {})
                yield ev
                _, ev = await self._tool("session_handoff", {"line": compose_handoff(view)})
                n += 2
                yield ev
            elif kind == "wait" and self.loop_on_wait:  # 메인 규칙을 어기고 next_action만 되풀이한다
                continue
            elif self._may_end():                   # ask_human · wait · stop · finish: 메인 규칙대로 턴을 끝낸다
                yield Event("end", say=f"{kind} — 턴을 끝낸다")
                return

    async def _launch(self, units: list[dict]) -> AsyncIterator[Event]:
        """서브에이전트를 한꺼번에 띄운다. 에이전트의 걸음은 감독이 볼 때까지 기다리게 한다."""
        self.dispatches.append(units)
        names = [f"{u['task_id']}/{u['role']}" for u in units]
        for u, name in zip(units, names):               # 메인이 Agent 툴을 단위 수만큼 부른다
            kind = B.BUILD if u["role"] == B.BUILD else "review"
            why = self._pre("Agent", {"subagent_type": kind, "prompt": f"task_id={u['task_id']} role={u['role']}",
                                      "run_in_background": self.background})
            if why:
                raise RuntimeError(f"(가짜) {name}을 띄우는 Agent가 역할 나누기에 거절됐다: {why}")
        self.pct += self.per_call * len(units)
        steps: asyncio.Queue = asyncio.Queue()

        async def on_step(ev: dict) -> None:
            seen = asyncio.Event()
            await steps.put((ev, seen))
            await seen.wait()

        self.world.on_step = on_step
        agents = [asyncio.create_task(run_agent(self.call, self.world, u["task_id"], u["role"])) for u in units]
        self._flight = {"names": names, "agents": agents, "all": asyncio.gather(*agents), "steps": steps}
        yield Event("tool", say="보냄: " + ", ".join(names), data={"tool": "Agent", "units": units})

    async def _collect(self) -> AsyncIterator[Event]:
        """띄운 서브에이전트가 다 돌아올 때까지 걸음을 하나씩 내고, 돌아온 report 한 줄씩을 낸다.
        감독이 턴을 끊으면(interrupt) 그 자리에서 그만둔다. 서브에이전트를 멈추는 것은 turn()이 한다."""
        flight = self._flight
        cut = asyncio.ensure_future(self._cut.wait())
        getter = None
        try:
            while True:
                getter = asyncio.ensure_future(flight["steps"].get())
                done, _ = await asyncio.wait({getter, flight["all"], cut}, return_when=asyncio.FIRST_COMPLETED)
                if getter not in done:
                    getter.cancel()
                    if cut in done:
                        return
                    break
                ev, seen = getter.result()
                key = _step_key(ev)
                if key in self.crash_at:
                    await self._land()
                    raise SessionDied(f"(가짜) {key}에서 메인 세션이 죽었다")
                if key in self.jumps:
                    self.pct = max(self.pct, self.jumps[key])
                yield Event("agent", say=_step_say(ev), main=False, data={"step": key})
                seen.set()
        finally:
            cut.cancel()
            if getter is not None and not getter.done():
                getter.cancel()
        reports = flight["all"].result()
        await self._land()
        for line in reports:
            self.pct += self.per_call                   # 보고 한 줄씩이 메인 context에 들어온다
            yield Event("tool", say=f"보고: {line}", data={"tool": "Agent", "report": line})

    async def _land(self) -> None:
        """띄운 서브에이전트를 거둔다. 세션이 죽을 때는 아직 도는 것도 함께 죽는다(진짜 CLI와 같다)."""
        flight, self._flight = self._flight, None
        self.world.on_step = None
        if not flight:
            return
        for t in flight["agents"]:
            t.cancel()
        await asyncio.gather(*flight["agents"], return_exceptions=True)
        if flight["all"].done() and not flight["all"].cancelled():
            flight["all"].exception()                   # 결과를 읽은 것으로 둔다(경고 막기)
