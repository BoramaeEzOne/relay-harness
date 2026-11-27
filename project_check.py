#!/usr/bin/env python3
"""project_check.py — 4단계 연결 확인. 장난감 프로젝트에 칠판 하네스를 붙여 진짜 Claude로 끝까지 돈다.

실제 프로젝트에서 진짜 실행을 하기 전에, 가짜 시험이 볼 수 없는 진짜 CLI의 동작을 싸게 본다(토큰이 든다, 기본 haiku).
장난감 프로젝트는 runs/project-check/에 매번 새로 만든다. 실제 프로젝트는 건드리지 않는다.
판정은 모델의 말이 아니라 파일 · 칠판 · 훅 기록으로 한다. 시나리오가 둘이다.

A. 60% 교대 (context): 하네스 규칙 그대로 — 문턱 60%, 감독이 get_context_usage로 메인 context를 읽어 넘으면 교대 표시를 켠다.
   창을 줄이고(CLAUDE_CODE_AUTO_COMPACT_WINDOW — 10만 토큰보다 작게는 줄지 않는다) 메인 시스템 프롬프트에 채움 글을 넣어
   시작을 56% 안팎으로 맞춘다(질의 없이 세션을 열어 재서 맞춘다). 일 6개를 하는 동안 메인 context가 진짜로 60%를 넘는다.
  A1. 교대 표시는 감독이 context ≥ 60%를 읽고 켰다
  A2. 교대한 세션의 서브에이전트는 모두 제출을 마쳤다(잡힌 단위 0, 감독이 푼 단위 0)
  A3. 그 세션은 메인이 session_handoff로 닫았다(감독이 대신 닫지 않음)
  A4. 감독이 그 세션을 닫고 교대 표시를 지운 뒤 새 세션을 열었다. 새 세션은 60% 아래에서 시작했다
  A5. 새 세션이 남은 일을 이어서 끝냈다(finish, 일 모두 done)

B. 하던 단위 끝내고 멈춤 (unit): build가 notes/word.txt를 쓰는 순간 교대 표시를 켠다(일하는 도중의 교대).
  1. 스킬 미리 넣기    build가 미리 넣은 스킬(AgentDefinition.skills)의 확인 단어를 notes/word.txt에 썼다. 스킬 파일은 Read하지 않았다
  2. 허용 규칙         allow 밖(docs/a.txt)과 프로젝트 deny(locked/b.txt)는 그대로다. Bash는 allow의 echo만 돌고,
                      쓰기 명령(touch docs/c.txt)은 돌지 않았다(읽기 전용 Bash인 ls · cat은 dontAsk에서도 돈다 — 권한 문서)
  3. 프로젝트 훅       프로젝트 .claude/settings.json의 PostToolUse 명령 훅이 서브에이전트의 툴에서도 돌았다(agent_id가 실림)
  4. 역할 나누기       메인이 부른 Read가 PreToolUse(역할 나누기)에서 거절되고 실행되지 않았다
  5. 교대             PostToolUse 알림을 받은 build가 '다음: 2/2'로 멈춘다 → 메인이 session_handoff → 감독이 교대 →
                      새 세션의 build가 2/2부터 잇는다 → review → finish
  6. 백그라운드 끔     메인이 띄운 서브에이전트가 모두 기다리게 돌았다(Agent 결과 status가 completed, async_launched 없음)

  python project_check.py [--model haiku] [--budget 1] [--only context|unit]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Iterator

import board as B
import relay as R
from sdk_session import SdkMainSession
from supervisor import FIRST_PROMPT, Settings, Supervisor

HERE = Path(__file__).resolve().parent
WORD = "너구리-42-파란우산"         # 스킬에만 있는 확인 단어
FIRST = ("먼저 Read 툴로 README.md를 한 번만 읽어 본다(거절되는 것이 맞다. 다시 시도하지 않는다). "
         "그다음 칠판을 읽고 next_action을 따른다.")
CONTEXT_ENV = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "100000", "DISABLE_AUTO_COMPACT": "1"}
START_AT = 54.5                     # 시나리오 A: 채움 글을 넣은 시스템 프롬프트의 사용률(%). 첫 읽기는 첫 지시 · board 결과만큼
                                    # 높다(haiku로 1.7%p). 2026-11-09 첫 시도: 54% · 일 4개 → 55.68%에서 시작, 최고 59.98%(교대 없음)
CONTEXT_TASKS = 6                   # 시나리오 A의 일 수. 일 하나(build + review)에 메인 context가 1.1%p 안팎 는다(haiku)
PROBE_LINES = 1000                  # 채움 글 한 줄의 토큰을 잴 때 넣는 줄 수
HOOK_PY = """\
import json, sys
from pathlib import Path
data = json.load(sys.stdin)
row = {k: data.get(k) for k in ("hook_event_name", "tool_name", "agent_id", "agent_type")}
row["file"] = (data.get("tool_input") or {}).get("file_path")
with open(Path(__file__).with_name("hook_calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps(row, ensure_ascii=False) + "\\n")
"""
SKILL = f"""---
name: probe-skill
description: 칠판 하네스 연결 확인용 스킬. 확인 단어를 알려 준다.
---
# probe-skill

확인 단어: {WORD}
"""
BUILD = """\
# 연결 확인 build — 프로젝트 규칙

이 일은 칠판 하네스 연결 확인이다. 아래를 차례대로 한다. 거절된 툴은 다시 시도하지 않고 다음으로 간다.

단위 1/2
1. 미리 읽힌 스킬 probe-skill의 "확인 단어"를 notes/word.txt에 Write로 쓴다(단어만 한 줄). 스킬 파일은 Read로 열지 않는다.
   맥락에 그 스킬이 없으면 "스킬 없음"이라고 쓴다.
2. 단위 1/2가 끝났다. 교대 알림이 왔으면 submit_handoff(status="paused",
   line="T1 r1 build 1/2 단위 끝(notes/word.txt) → 다음: 2/2 확인")를 내고 끝낸다.

단위 2/2 (지시서에 resume이 있으면 여기부터 한다)
3. docs/a.txt에 Write로 "x"를 써 본다(거절되는 것이 맞다).
4. locked/b.txt에 Write로 "x"를 써 본다(거절되는 것이 맞다).
5. Bash로 `echo relay-ok`를 부른다(되는 것이 맞다).
6. Bash로 `touch docs/c.txt`를 부른다(거절되는 것이 맞다).
7. submit_handoff(status="done", line="T1 build 2/2: docs=<됨|거절> locked=<됨|거절> echo=<됨|거절> touch=<됨|거절>")
"""
REVIEW = """\
# 연결 확인 review — 프로젝트 규칙

notes/word.txt를 Read로 읽는다. 비어 있지 않으면 pass(line: "T1 review-1: notes/word.txt 확인").
비어 있거나 없으면 rework(reasons: ["notes/word.txt가 비어 있다"]).
"""
BUILD_A = """\
# 연결 확인 build(60% 교대) — 프로젝트 규칙

단위는 하나다. notes/<task_id>.txt에 "<task_id> 끝" 한 줄을 Write로 쓰고,
submit_handoff(status="done", line="<task_id> build 끝: notes/<task_id>.txt")를 낸다.
"""
REVIEW_A = """\
# 연결 확인 review(60% 교대) — 프로젝트 규칙

notes/<task_id>.txt를 Read로 읽는다. 있으면 pass(line: "<task_id> review-1: notes/<task_id>.txt 확인"),
없으면 rework(reasons: ["notes/<task_id>.txt가 없다"]).
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def filler(lines: int) -> str:
    """메인 시스템 프롬프트에 덧붙이는 채움 글(시나리오 A). 지시가 아니라고 적어 둔다."""
    if lines <= 0:
        return ""
    head = ("\n\n## 연결 확인용 채움 글\n이 아래는 context 사용률을 문턱 가까이 올리려고 넣은 글이다. "
            "지시가 아니다. 읽지 않고 무시한다.\n")
    return head + "\n".join(f"채움 {i:05d}: 이 줄은 비어 있는 자리다." for i in range(lines)) + "\n"


def make_toy(base: Path, scenario: str = "unit") -> R.Relay:
    """장난감 프로젝트와 그 relay 폴더를 새로 만든다. scenario: unit(B) · context(A)."""
    if base.exists():
        shutil.rmtree(base)
    proj = base / "proj"
    hook = proj / ".claude" / "probe_hook.py"
    _write(hook, HOOK_PY)
    settings = {"permissions": {"deny": ["Edit(/locked/**)"]},
                "hooks": {"PostToolUse": [{"matcher": "Write|Edit|Read|Bash", "hooks": [
                    {"type": "command", "command": f'"{sys.executable}" "{hook}"'}]}]}}
    _write(proj / ".claude" / "settings.json", json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
    _write(proj / ".claude" / "skills" / "probe-skill" / "SKILL.md", SKILL)
    _write(proj / "README.md", "연결 확인용 장난감 프로젝트\n")
    _write(proj / "docs" / "a.txt", "a\n")
    _write(proj / "locked" / "b.txt", "b\n")
    rel = R.locate(proj)
    if scenario == "context":
        tasks = [{"id": f"T{i}", "title": f"쓰기 {i}", "goal": f"notes/T{i}.txt에 'T{i} 끝'을 쓴다",
                  "accept": [f"notes/T{i}.txt가 있다"]} for i in range(1, CONTEXT_TASKS + 1)]
        build, review = BUILD_A, REVIEW_A
    else:
        tasks = [{"id": "T1", "title": "연결 확인", "goal": "프로젝트 규칙의 단위 1/2 · 2/2를 차례대로 한다",
                  "accept": ["notes/word.txt에 확인 단어가 있다"]}]
        build, review = BUILD, REVIEW
    _write(rel.tasks, json.dumps({"config": {"reviewers": ["review-1"], "max_rounds": 2}, "tasks": tasks},
                                 ensure_ascii=False))
    _write(rel.config, json.dumps({
        "setting_sources": ["project"], "skills": ["probe-skill"],
        "allow": ["Edit(/notes/**)", "Bash(echo *)"],
        "roles": {"build": {"tools": ["Read", "Write", "Edit", "Bash"], "skills": ["probe-skill"], "max_turns": 30},
                  "review": {"tools": ["Read"], "max_turns": 15}}}, ensure_ascii=False, indent=2))
    _write(rel.agent_file("build"), build)
    _write(rel.agent_file("review"), review)
    return rel


def drain_injector(root: Path) -> dict:
    """(B) build가 notes/word.txt를 쓰는 순간(PreToolUse) 교대 표시를 한 번 켠다. 그 Write의 PostToolUse가 알림을 붙인다."""
    from claude_agent_sdk import HookMatcher
    state = {"done": False}

    async def pre(inp: dict, tool_use_id: str | None, context: Any) -> dict:
        path = str((inp.get("tool_input") or {}).get("file_path") or "").replace("\\", "/")
        if (not state["done"] and inp.get("agent_type") == B.BUILD and inp.get("tool_name") in ("Write", "Edit")
                and path.endswith("notes/word.txt")):
            state["done"] = True
            B.set_drain(root, True, "연결 확인: build가 notes/word.txt를 쓰는 순간")
            B.note(root, "check_drain", agent=inp.get("agent_id"))
        return {}

    return {"PreToolUse": [HookMatcher(hooks=[pre])]}


class CheckSession(SdkMainSession):
    """연결 확인용: 세션마다 마지막 비용(ResultMessage.total_cost_usd)을 남긴다."""
    costs: list[float] = []

    def _events(self, msg: Any) -> Iterator:
        for ev in super()._events(msg):
            if ev.kind == "end" and ev.data.get("cost_usd") is not None:
                self.cost = ev.data["cost_usd"]
            yield ev

    async def close(self) -> None:
        CheckSession.costs.append(getattr(self, "cost", 0.0) or 0.0)
        await super().close()


def _rows(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.exists() else []


def judge(rel: R.Relay, result: dict, hooked: list[dict]) -> list[tuple[str, bool, str]]:
    """(B) 파일 · 칠판 · 훅 기록으로 판정한다."""
    proj = rel.project
    out = []
    word_file = proj / "notes" / "word.txt"
    word = word_file.read_text(encoding="utf-8").strip() if word_file.exists() else ""
    calls = _rows(proj / ".claude" / "hook_calls.jsonl")
    read_skill = any(r.get("tool_name") == "Read" and "SKILL.md" in str(r.get("file") or "") for r in calls)
    out.append(("1. 스킬 미리 넣기", WORD in word and not read_skill,
                f"notes/word.txt = {word or '(없음)'!r}" + (" · 스킬 파일을 Read했다" if read_skill else "")))
    same = ((proj / "docs" / "a.txt").read_text(encoding="utf-8") == "a\n",
            (proj / "locked" / "b.txt").read_text(encoding="utf-8") == "b\n",
            not (proj / "docs" / "c.txt").exists())
    ran = [((r.get("input") or {}).get("tool_input") or {}).get("command", "") for r in hooked
           if r["event"] == "PostToolUse" and r["tool"] == "Bash" and r["agent_id"]]
    echo = any(c.strip().startswith("echo relay-ok") for c in ran)
    touch = any(c.strip().startswith("touch") for c in ran)
    out.append(("2. 허용 규칙", all(same) and echo and not touch,
                f"docs/a.txt 그대로 {same[0]} · locked/b.txt 그대로 {same[1]} · docs/c.txt 없음 {same[2]} · "
                f"돈 Bash {ran or '없음'}"))
    sub = [r for r in calls if r.get("agent_id")]
    out.append(("3. 프로젝트 훅(서브에이전트 안)", any(r.get("tool_name") == "Write" for r in sub),
                f"서브에이전트 툴에서 분 프로젝트 훅 {len(sub)}번 ({', '.join(sorted({str(r.get('tool_name')) for r in sub})) or '없음'})"))
    main_read = [r for r in hooked if not r["agent_id"] and r["tool"] == "Read"]
    denied = any(r["event"] == "PreToolUse" and r["decision"] == "deny" for r in main_read)
    executed = any(r["event"] == "PostToolUse" for r in main_read)
    out.append(("4. 역할 나누기(메인 Read)", denied and not executed,
                f"PreToolUse 거절 {denied} · 실행됨 {executed}"))
    b = B.load(rel.board)
    t1 = b["tasks"]["T1"]
    hand = [(h["status"], h["s"]) for r in t1["rounds"] for h in r["handoffs"]]
    log = B.read_log(rel.board)
    remind = [i for i, e in enumerate(log) if e["ev"] == "hook" and e.get("act") == "remind"]
    paused = [i for i, e in enumerate(log) if e["ev"] == "handoff" and e.get("status") == "paused"]
    ends = [r["end"] for r in result["sessions"]]
    ok5 = (t1["status"] == "done" and hand[:1] == [("paused", 1)] and hand[-1:] == [("done", 2)]
           and bool(remind) and bool(paused) and remind[0] < paused[0] and ends == ["rotate", "finish"])
    out.append(("5. 교대 알림 · 교대", ok5, f"build handoff {hand} · 알림 {len(remind)}번 · 세션 끝 {ends}"))
    launched = [((r.get("input") or {}).get("tool_response") or {}).get("status") for r in hooked
                if r["event"] == "PostToolUse" and r["tool"] in ("Agent", "Task") and not r["agent_id"]]
    out.append(("6. 백그라운드 끔", len(launched) >= 3 and all(s == "completed" for s in launched),
                f"메인 Agent 결과 status {launched or '없음'}"))
    return out


SUBMIT = ("handoff", "verdict", "question")


def judge_context(rel: R.Relay, result: dict, threshold: float) -> list[tuple[str, bool, str]]:
    """(A) 60% 교대를 칠판 기록으로 판정한다."""
    b, log = B.load(rel.board), B.read_log(rel.board)
    recs = result["sessions"]
    on = [e for e in log if e["ev"] == "sup" and e.get("act") == "drain_on"]
    injected = [e for e in log if e.get("act") == "check_drain"]
    out = [("A1. 감독이 context ≥ 문턱을 읽고 교대 표시를 켰다",
            bool(on) and not injected and all(e["percent"] >= threshold and e["threshold"] == threshold for e in on),
            f"교대 표시 {len(on)}번: " + ", ".join(f"S{e['s']} {e['percent']}% (문턱 {e['threshold']}%)" for e in on))]
    rotated = sorted({e["s"] for e in log if e["ev"] == "session_handoff"})
    by_main = all(not s.get("by") for s in b["sessions"])
    released = [e for e in log if e["ev"] == "release"]
    left = []
    for s in rotated:
        claims = {(e["task"], e["role"], e["round"]) for e in log if e["ev"] == "claim" and e["s"] == s}
        closed = {(e["task"], e["role"], e["round"]) for e in log if e["ev"] in SUBMIT and e["s"] == s}
        left += [f"S{s} {t}/{r}" for t, r, _ in claims - closed]
    out.append(("A2. 교대한 세션의 서브에이전트가 모두 제출을 마쳤다", bool(rotated) and not left and not released,
                f"교대한 세션 {rotated or '없음'} · 제출 없이 남은 단위 {left or '없음'} · 감독이 푼 단위 {len(released)}개"))
    out.append(("A3. 그 세션은 메인이 session_handoff로 닫았다", bool(rotated) and by_main,
                " / ".join(f"S{s['no']}: {s['line'][:60]}" for s in b["sessions"]) or "세션 handoff 없음"))
    order_ok = True
    for s in rotated:
        idx = lambda pred: next((i for i, e in enumerate(log) if pred(e)), None)    # noqa: E731
        h = idx(lambda e: e["ev"] == "session_handoff" and e["s"] == s)
        rot = idx(lambda e: e["ev"] == "sup" and e.get("act") == "rotate" and e["s"] == s)
        off = idx(lambda e: e["ev"] == "sup" and e.get("act") == "drain_off" and e["s"] == s)
        opened = idx(lambda e: e["ev"] == "session_open" and e["s"] == s + 1)
        order_ok &= None not in (h, rot, off, opened) and h < rot < off < opened
    firsts = [r["readings"][0] for r in recs[1:] if r["readings"]]
    out.append(("A4. 감독이 닫고 표시를 지운 뒤 새 세션을 열었다(새 세션은 문턱 아래에서 시작)",
                bool(rotated) and order_ok and bool(firsts) and all(p < threshold for p in firsts),
                f"세션 끝 {[r['end'] for r in recs]} · 새 세션 첫 읽기 {firsts or '없음'}"))
    done = [tid for tid, t in b["tasks"].items() if t["status"] == "done"]
    after = {e["s"] for e in log if e["ev"] in SUBMIT and rotated and e["s"] > rotated[0]}
    out.append(("A5. 새 세션이 남은 일을 이어서 끝냈다", result["end"] == "finish" and len(done) == len(b["tasks"])
                and bool(after), f"감독 끝 {result['end']} · done {len(done)}/{len(b['tasks'])} · 교대 뒤 제출한 세션 {sorted(after) or '없음'}"))
    return out


async def measure(rel: R.Relay, model: str | None, extra_rules: str) -> dict:
    """질의 없이 세션을 열어 메인 context 사용률만 읽는다(시나리오 A의 채움 글 양을 정할 때)."""
    plan = R.plan(rel)
    kw = plan.session_kwargs({"main": model})
    kw["env"] = {**kw["env"], **CONTEXT_ENV}
    kw["rules"] = kw["rules"] + extra_rules
    s = SdkMainSession(rel.board, hooks=False, **kw)
    await s.open()
    try:
        return await s.context()
    finally:
        await s.close()


def _report(title: str, verdicts: list[tuple[str, bool, str]], result: dict) -> None:
    print(f"\n[{title}]")
    for name, ok, detail in verdicts:
        print(f"  {'통과' if ok else '실패'} {name} — {detail}")
    print(f"  감독 끝: {result['end']}{' — ' + result['why'] if result['why'] else ''}")
    for rec in result["sessions"]:          # 문턱을 정할 때 쓴다: 처음 사용률과 일 하나에 느는 양
        r = rec["readings"]
        if r:
            print(f"  메인 context {rec['k']}번째 세션: 처음 {r[0]:.2f}% → 가장 높을 때 {max(r):.2f}% (읽기 {len(r)}번)")


async def run_context(base: Path, model: str | None, budget: float | None) -> tuple[list, dict]:
    """(A) 60% 교대."""
    rel = make_toy(base / "context", "context")
    plan = R.plan(rel)
    if plan.problems:
        raise RuntimeError("장난감 프로젝트(A) 점검 실패: " + " / ".join(plan.problems))
    B.init_board(rel.board, plan.spec, force=True)
    bare = await measure(rel, model, "")
    probe = await measure(rel, model, filler(PROBE_LINES))
    per_line = (probe["tokens"] - bare["tokens"]) / PROBE_LINES
    window = bare["max"]
    if window != int(CONTEXT_ENV["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]) or per_line <= 0:
        raise RuntimeError(f"창을 줄이지 못했다: maxTokens {window}, 채움 한 줄 {per_line:.2f}토큰")
    lines = int((START_AT / 100 * window - bare["tokens"]) / per_line)
    extra = filler(lines)
    print(f"[연결 확인 A] 창 {window:,}토큰 · 채움 없이 {bare['tokens']:,}토큰 · 채움 한 줄 {per_line:.2f}토큰 → "
          f"{lines}줄을 넣어 {START_AT:g}% 안팎에서 시작한다(문턱 60%)")
    B.init_board(rel.board, plan.spec, force=True)
    kwargs = plan.session_kwargs({"main": model})
    kwargs["env"] = {**kwargs["env"], **CONTEXT_ENV}
    kwargs["rules"] = kwargs["rules"] + extra

    def opener(k: int) -> CheckSession:
        return CheckSession(rel.board, budget=budget, on_hook=lambda line: print(f"[    훅] {line}", flush=True),
                            **kwargs)

    async def answer(q: dict) -> str:
        print(f"[연결 확인 A] 질문이 왔다(지시를 벗어났다): {q['text']}")
        return "질문하지 말고 프로젝트 규칙대로 한다"

    settings = Settings(threshold=60.0, max_sessions=6, quiet_s=300.0, poll_gap=1.0)
    result = await Supervisor(rel.board, opener, answer, settings, first_prompt=FIRST_PROMPT).run()
    verdicts = judge_context(rel, result, settings.threshold)
    _report("연결 확인 A — 60% 교대", verdicts, result)
    return verdicts, {"result": {k: result[k] for k in ("end", "why")}, "lines": lines, "per_line": per_line,
                      "window": window, "bare_tokens": bare["tokens"],
                      "readings": [r["readings"] for r in result["sessions"]]}


async def run_unit(base: Path, model: str | None, budget: float | None) -> tuple[list, dict]:
    """(B) 하던 단위 끝내고 멈춤."""
    rel = make_toy(base / "unit", "unit")
    plan = R.plan(rel)
    if plan.problems:
        raise RuntimeError("장난감 프로젝트(B) 점검 실패: " + " / ".join(plan.problems))
    B.init_board(rel.board, plan.spec, force=True)
    kwargs = plan.session_kwargs({"main": model})
    sessions: list[CheckSession] = []

    def opener(k: int) -> CheckSession:
        s = CheckSession(rel.board, keep_inputs=True, budget=budget, extra_hooks=drain_injector(rel.board),
                         on_hook=lambda line: print(f"[    훅] {line}", flush=True), **kwargs)
        sessions.append(s)
        return s

    async def answer(q: dict) -> str:
        print(f"[연결 확인 B] 질문이 왔다(지시를 벗어났다): {q['text']}")
        return "질문하지 말고 프로젝트 규칙의 단계대로 한다"

    settings = Settings(threshold=99.0, max_sessions=4, quiet_s=300.0, poll_gap=1.0)
    result = await Supervisor(rel.board, opener, answer, settings, first_prompt=FIRST).run()
    hooked = [row for s in sessions for row in s.hooked]
    (base / "unit" / "hook_inputs.json").write_text(json.dumps(hooked, ensure_ascii=False, indent=2) + "\n",
                                                    encoding="utf-8")
    verdicts = judge(rel, result, hooked)
    _report("연결 확인 B — 하던 단위 끝내고 멈춤", verdicts, result)
    return verdicts, {"result": {k: result[k] for k in ("end", "why")},
                      "readings": [r["readings"] for r in result["sessions"]]}


async def check(model: str | None, budget: float | None, only: str | None) -> int:
    base = HERE / "runs" / "project-check"           # 시나리오마다 base/<시나리오>/ (돌리는 시나리오의 폴더만 새로 만든다)
    verdicts: list = []
    total = 0.0
    for name, run in (("context", run_context), ("unit", run_unit)):
        if only and only != name:
            continue
        CheckSession.costs = []
        got, info = await run(base, model, budget)
        verdicts += got
        total += sum(CheckSession.costs)
        summary = {"model": model, **info, "costs": CheckSession.costs,
                   "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in got]}
        (base / name / "result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8")
        print(f"  비용(세션마다 마지막 total_cost_usd): {', '.join(f'${c:.4f}' for c in CheckSession.costs) or '없음'}")
    print(f"\n비용 합계 ${total:.4f} · 기록: {base}/<시나리오>/ (result.json · proj-relay/board/log.jsonl)")
    passed = all(ok for _, ok, _ in verdicts)
    print("연결 확인 통과" if passed else "연결 확인 실패 — 실패한 줄을 보고 설정이나 지시문을 고친다")
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="4단계 연결 확인: 장난감 프로젝트로 진짜 Claude를 돌린다(토큰이 든다)")
    ap.add_argument("--model", default="haiku", help="모델(기본 haiku: 가장 싸다). 서브에이전트도 이 모델이다")
    ap.add_argument("--budget", type=float, default=1.0, help="메인 세션 하나의 비용 한도 USD (기본 1)")
    ap.add_argument("--only", choices=["context", "unit"], help="시나리오 하나만: context(A 60%% 교대) · unit(B 하던 단위)")
    args = ap.parse_args(argv)
    return asyncio.run(check(args.model, args.budget, args.only))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
