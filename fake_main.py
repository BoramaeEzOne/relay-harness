#!/usr/bin/env python3
"""fake_main.py — 가짜 메인 세션과 가짜 감독. 칠판 MCP 서버를 진짜 stdio로 띄워 돌린다.

메인 세션 하나 = 칠판 서버 프로세스 하나 + MCP 연결 하나. 가짜 서브에이전트는 그 연결을 같이 쓴다.
(Claude Code에서 이름으로 참조한 MCP 서버를 서브에이전트가 부모 연결로 같이 쓰는 것과 같다.)
메인은 next_action이 시키는 대로만 움직이고, 서브에이전트에게 task_id와 role만 넘기고 report 한 줄만 받는다.

  python fake_main.py     # runs/demo/에 칠판을 새로 만들고 S1 → 교대 → S2를 끝까지 돌린다
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import board as B
from fake_agent import HERE, World, connect, run_agent


def compose_handoff(view: dict) -> str:
    """메인이 남기는 세션 handoff 한 줄. 진짜 메인 세션이라면 직접 쓴다."""
    parts = [" ".join(line.split()[:3]) for line in view["tasks"]]     # "T1 done r1"
    return ("교대 — " + " · ".join(parts) + " — 새 세션은 board를 읽고 next_action부터")[:200]


def _human_answer(answers: dict | None, q: dict) -> str:
    key = f"{q['task']}/{q['roles'][0]}"
    if not answers or key not in answers:
        raise RuntimeError(f"대본에 답이 없는 질문: {q['id']} {key} {q['text']}")
    return answers[key]


def _unit_name(u: dict) -> str:
    return f"{u['task_id']}/{u['role']} r{u['round']}" + (" (이어서)" if u.get("resume") else "")


async def run_session(root: Path, world: World, answers: dict | None = None, max_steps: int = 200) -> dict:
    """메인 세션 하나를 stop이나 finish까지 돌린다."""
    async with connect(root) as call:
        view = await call("board", {})
        sno = view["session"]
        world.say(f"[S{sno}] 세션 시작 — 지난 세션 handoff: {view['last_session_handoff'] or '없음'}")
        for line in view["tasks"]:
            world.say(f"[S{sno}]   {line}")
        result: dict = {"session": sno, "dispatches": [], "reports": [], "end": None}
        for _ in range(max_steps):
            act = await call("next_action", {})
            kind = act["action"]
            if kind == "dispatch":
                units = act["units"]
                result["dispatches"].append(units)
                world.say(f"[S{sno}] 보냄: " + ", ".join(_unit_name(u) for u in units))
                reports = await asyncio.gather(*(run_agent(call, world, u["task_id"], u["role"]) for u in units))
                for line in reports:
                    result["reports"].append(line)
                    world.say(f"[S{sno}]   보고: {line}")
            elif kind == "ask_human":
                for q in act["questions"]:
                    text = _human_answer(answers, q)
                    world.say(f"[S{sno}] 사람에게 {q['id']}: {q['text']} → 답: {text}")
                    res = await call("answer", {"question_id": q["id"], "text": text})
                    world.say(f"[S{sno}]   {res['report']}")
            elif kind == "wait":
                await asyncio.sleep(0.05)
            elif kind == "session_handoff":
                res = await call("session_handoff", {"line": compose_handoff(await call("board", {}))})
                world.say(f"[S{sno}] {res['report']}")
            else:
                world.say(f"[S{sno}] {kind} — {act['why']}")
                result["end"] = kind
                return result
        raise RuntimeError(f"S{sno}: next_action을 {max_steps}번 불러도 끝나지 않았다")


async def run_story(root: Path, fake: dict, answers: dict | None = None, quiet: bool = False,
                    max_sessions: int = 5) -> dict:
    """가짜 감독: 메인 세션을 돌리고, 교대로 멈추면 교대 표시를 끄고 새 세션을 연다."""
    root = Path(root)
    world = World(root, fake, quiet=quiet)
    sessions = []
    for _ in range(max_sessions):
        s = await run_session(root, world, answers)
        sessions.append(s)
        if s["end"] != "stop" or not B.drain_on(root):
            break
        world.say(f"[감독 흉내] S{s['session']} 멈춤 확인 — 교대 표시를 끄고 새 세션을 연다")
        B.set_drain(root, False)
    return {"world": world, "sessions": sessions}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="가짜 메인 세션 + 가짜 감독으로 칠판을 끝까지 돌려 본다")
    ap.add_argument("--board", default=str(HERE / "runs" / "demo"), help="칠판 폴더(매번 새로 만든다)")
    ap.add_argument("--tasks", default=str(HERE / "fake_tasks.json"), help="일 목록 + 가짜 대본")
    args = ap.parse_args(argv)
    root = Path(args.board).resolve()
    spec = json.loads(Path(args.tasks).read_text(encoding="utf-8"))
    B.init_board(root, spec, force=True)
    fake = spec.get("fake", {})
    asyncio.run(run_story(root, fake, fake.get("answers")))
    b = B.load(root)
    print("\n[칠판 끝 상태]")
    for line in B.summary(b, B.drain_on(root))["tasks"]:
        print(f"  {line}")
    for s in b["sessions"]:
        print(f"  S{s['no']} handoff: {s['line']}")
    print(f"\n칠판: {root / B.BOARD_NAME}\n기록: {root / B.LOG_NAME}")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
