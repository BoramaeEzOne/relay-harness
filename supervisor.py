#!/usr/bin/env python3
"""supervisor.py — 감독 프로그램. 메인 세션을 열고 닫으며 칠판 하네스를 끝까지 돌린다.

메인 세션을 열고 첫 지시("칠판을 읽고 next_action을 따른다")를 보낸 뒤:
  - 메인이 일하는 동안 이벤트마다 context 사용률을 읽는다. 문턱(기본 60%) 이상이면 drain.flag를 만든다.
  - 턴이 끝나면 칠판을 본다(board.peek, 쓰지 않는다).
      세션 handoff가 끝났다(메인이 stop을 받음) → 세션을 닫고, drain.flag를 지우고, 새 세션을 연다
      finish → 세션을 닫고 끝낸다
      백그라운드 서브에이전트가 아직 돈다 → 그 보고로 열리는 다음 턴을 기다린다
      그 밖(메인이 finish·stop 전에 턴을 끝냄) → 잡힌 단위가 남았으면 푼다(서브에이전트가 제출 없이 끝남).
        열린 질문은 이 터미널에서 사람에게 묻고 답을 칠판에 적는다. 그리고 이어서 하라고 다시 보낸다
  - 세션이 handoff 없이 죽으면 잡힌 단위를 풀고 칠판 세션을 대신 닫은 뒤 새 세션을 연다.
  - (3단계) 세션 안에서는 교대 규칙 훅(hooks.py)이 먼저 지킨다: 서브에이전트에게 교대 알림, 제출 없이 멈추기 막기,
    단위 없는 서브에이전트의 일 툴 거절, 메인이 일찍 멈추기 막기. 훅은 Claude Code가 8번 이어서 막으면 풀어 주므로,
    위의 다시 보내기 · 잡힌 단위 풀기는 안전망으로 남는다.
  - (4단계) 시간 한도: 메인이 칠판을 바꾸지 않은 채 툴 결과만 이어 받으면(wait만 되풀이) 그 턴을 끊는다.
    턴이 열린 채 이벤트가 quiet_s 동안 없어도 끊는다. 백그라운드 보고를 기다리는데 quiet_s 동안 아무것도 오지 않으면
    (끝 상태가 오지 않는 작업) 세션이 죽은 것으로 보고 위의 "handoff 없이 죽음"처럼 정리한다.
  - (4단계) 사용 한도(구독 5시간 · 주간 한도): 턴이 한도에 걸려 끝나면 잡힌 단위를 풀고, 풀리는 시각까지 기다렸다가
    이어서 하라고 다시 보낸다. 기다린 턴은 칠판이 그대로인 턴으로 세지 않는다. limit_wait_max_s보다 늦게 풀리면 멈춘다.
  - 사람 답이 없을 때: 추천이 있는 '정할 것'(kind=decide) 질문은 사람이 auto_after_s(기본 180초) 동안 아무것도 치지
    않으면 추천을 그대로 답으로 적고 이어 간다(칠판에 auto 표시가 남는다). 사람이 직접 해야 끝나는 일(kind=hands) ·
    추천이 없는 질문 · 칠판이 올리는 회차 한도 질문은 사람이 답할 때까지 기다린다. 같은 일의 같은 회차에서 추천을
    auto_max번 자동으로 적었는데 또 물으면 그 질문부터도 기다린다. --auto-after 0이면 모든 질문을 기다린다.

칠판은 board.py 함수로만 읽고 쓴다(감독용 peek · release_claims · close_session · note 포함).
메인 세션은 진짜(sdk_session.py, Claude Agent SDK)와 가짜(fake_session.py)가 같은 모양이다(main_session.py):
  open() → turn(prompt)가 이벤트를 하나씩 낸다 → context() · running() · interrupt() → close()

  python supervisor.py --fake rotation                    # 가짜 메인 세션으로 교대를 끝까지 본다
  python supervisor.py --project ../snowPrj --dry-run     # (4단계) 프로젝트에 붙일 설정과 점검 결과만 본다
  python supervisor.py --project ../snowPrj               # (4단계) 진짜 실행: 세션 cwd는 프로젝트, 칠판은 <프로젝트>-relay/board
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import board as B
from main_session import Event, MainSession, SessionDied

HERE = Path(__file__).resolve().parent
FIRST_PROMPT = "칠판을 읽고 next_action을 따른다."
REPROMPT = "아직 finish나 stop이 아니다. 이어서 next_action을 부르고 그대로 따른다."
LINE_MAX = 200      # 칠판의 한 줄 한도(board.DEFAULT_CONFIG의 line_max)
LIMIT_RESUMED = "감독: 사용 한도가 풀려 이어서 한다."
RESETS = re.compile(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b", re.I)     # "… resets 7:10pm (Asia/Seoul)"
KEYS = re.compile(r"\x1b\[[0-9;?]*[A-Za-z~]|\x1b.")     # 화살표처럼 글자가 아닌 키가 보내는 것


class _Auto:
    """ask가 돌려주는 표시: 사람이 기다리는 동안 아무것도 치지 않았다 — 감독이 추천을 그대로 적는다."""

    def __repr__(self) -> str:
        return "AUTO"


AUTO = _Auto()
# 질문 하나 → 사람 답. 입력이 닫혔으면 None. 질문에 auto_after(초)가 실려 왔고 그동안 사람이 치지 않았으면 AUTO
Ask = Callable[[dict], Awaitable["str | _Auto | None"]]
Sleep = Callable[[float], Awaitable[None]]


@dataclass
class Settings:
    threshold: float = 60.0     # context 사용률(%)이 이 값 이상이면 교대 표시를 켠다
    max_sessions: int = 20      # 메인 세션을 이만큼 열어도 안 끝나면 멈춘다
    max_idle_turns: int = 3     # 칠판이 그대로인 채 턴이 이만큼 이어서 끝나면 멈춘다
    max_crashes: int = 3        # 메인 세션이 handoff 없이 이만큼 이어서 죽으면 멈춘다
    poll_gap: float = 0.0       # 서브에이전트 걸음에서 context를 읽는 최소 간격(초). 메인의 일에서는 늘 읽는다
    max_idle_calls: int = 8     # (4단계) 메인이 칠판을 바꾸지 않은 채 툴 결과를 이만큼 이어 받으면 그 턴을 끊는다
    quiet_s: float = 900.0      # (4단계) 턴이 열린 채 이벤트가 이만큼(초) 없으면 끊는다. 백그라운드를 기다리던 중이면 세션을 버린다
    grace_s: float = 60.0       # (4단계) 턴을 끊은 뒤 턴 끝을 기다리는 시간(초). 넘으면 세션이 죽은 것으로 본다
    threshold_above: float | None = None    # (4단계) 주면 첫 세션의 첫 읽기 + 이 값(%p)을 문턱으로 쓴다(threshold 대신)
    limit_wait_max_s: float = 12 * 3600     # (4단계) 사용 한도가 이보다 늦게 풀리면 기다리지 않고 멈춘다(주간 한도 등)
    limit_margin_s: float = 120.0           # (4단계) 사용 한도가 풀리는 시각보다 이만큼 더 기다린다
    limit_recheck_s: float = 900.0          # (4단계) 풀리는 시각을 모르면 이만큼 기다렸다가 다시 해 본다
    max_limit_waits: int = 8                # (4단계) 한 세션에서 한도를 이어서 기다리는 횟수 한도
    auto_after_s: float = 180.0             # 추천이 있는 '정할 것' 질문에 사람이 이만큼(초) 아무것도 치지 않으면 추천을 그대로 적는다. 0이면 늘 기다린다
    auto_max: int = 2                       # 한 일의 같은 회차에서 추천을 자동으로 적는 횟수 한도. 넘으면 그 질문부터 사람을 기다린다


def one_line(text: Any, limit: int = LINE_MAX) -> str:
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def span(seconds: float) -> str:
    """기다리는 시간을 사람이 읽는 말로: 180 → 3분, 90 → 90초."""
    return f"{seconds / 60:g}분" if seconds >= 60 and seconds % 60 == 0 else f"{seconds:g}초"


def reset_from_text(text: str, now: float | None = None) -> float | None:
    """한도 메시지('… resets 7:10pm (Asia/Seoul)')에서 풀리는 시각(epoch 초)을 읽는다. 시각은 이 컴퓨터의 시간대로
    읽고(메시지의 시간대와 같다고 본다), 이미 지났으면 다음 날이다. 시각이 없으면(날짜가 붙은 주간 한도 등) None."""
    m = RESETS.search(text or "")
    if not m:
        return None
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
    now = time.time() if now is None else now
    t = time.localtime(now)
    at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, int(m.group(2) or 0), 0, 0, 0, -1))
    return at if at > now else at + 86400


class Supervisor:
    def __init__(self, root: str | Path, open_session: Callable[[int], MainSession], ask: Ask,
                 settings: Settings | None = None, say: Callable[[str], None] = print,
                 first_prompt: str = FIRST_PROMPT, sleep: Sleep = asyncio.sleep):
        self.root = Path(root)
        self.open_session = open_session        # k(몇 번째 세션) → 아직 열지 않은 메인 세션
        self.ask = ask                          # 열린 질문 하나 → 사람 답(없으면 None)
        self.cfg = settings or Settings()
        self.say = say
        self.sleep = sleep                      # 사용 한도를 기다릴 때 쓴다(시험은 기다리지 않는 것을 넣는다)
        self.first_prompt = first_prompt        # 새 세션의 첫 지시(연결 확인이 바꾼다)
        self.sessions: list[dict] = []          # 세션마다 한 일(시험과 끝 보고가 본다)
        self.threshold = self.cfg.threshold     # 교대 문턱(%). threshold_above면 첫 읽기에서 정한다
        self._polled = 0.0

    async def run(self) -> dict:
        crashes = 0
        for k in range(1, self.cfg.max_sessions + 1):
            rec = {"k": k, "board_session": None, "turns": 0, "prompts": [], "readings": [], "drain_at": None,
                   "released": [], "answered": [], "auto_answered": [], "cuts": [], "end": None, "why": None}
            self.sessions.append(rec)
            B.note(self.root, "open", k=k)
            self.say(f"[감독] {k}번째 메인 세션을 연다 — 첫 지시: {self.first_prompt}")
            session = self.open_session(k)
            try:
                await session.open()
                rec["end"] = await self._drive(session, rec)
            except SessionDied as died:
                rec["end"], rec["why"] = "crash", one_line(died, 120)
            finally:
                await session.close()
            if rec["end"] == "crash":
                crashes += 1
                self._recover(rec)
                if crashes >= self.cfg.max_crashes:
                    return self._stop("give_up", f"메인 세션이 handoff 없이 {crashes}번 이어서 끝났다")
                continue
            crashes = 0
            if rec["end"] == "rotate":
                B.set_drain(self.root, False)
                B.note(self.root, "drain_off", k=k)
                if not self._submitted_in(rec["board_session"]):   # 보내자마자 문턱을 넘었다. 교대해도 같다
                    return self._stop("give_up", (
                        f"S{rec['board_session']} 세션이 제출을 하나도 남기지 못하고 교대했다 — 문턱 {self.threshold:g}%가 "
                        f"너무 낮다(이 세션의 첫 읽기 {rec['readings'][0] if rec['readings'] else '?'}%)"))
                self.say(f"[감독] {k}번째 메인 세션을 닫고 교대 표시를 지웠다 — 새 세션을 연다")
                continue
            return self._stop(rec["end"], rec["why"])
        return self._stop("give_up", f"메인 세션을 {self.cfg.max_sessions}번 열어도 끝나지 않았다")

    async def _drive(self, session: MainSession, rec: dict) -> str:
        """메인 세션 하나를 턴 단위로 돌린다. 돌려주는 값: rotate · finish · give_up."""
        prompt: str | None = self.first_prompt
        idle = 0
        while True:
            rec["turns"] += 1
            rec["prompts"].append(prompt)
            before = B.load(self.root)
            cuts = len(rec["cuts"])
            await self._turn(session, rec, prompt)
            if rec["why"]:                  # 새 세션이 처음부터 문턱 이상이다. 교대해도 다음 세션이 같다
                return "give_up"
            look = B.peek(self.root)
            rec["board_session"] = look["session"]
            action = look["next"]["action"]
            if look["closed"]:
                B.note(self.root, "rotate", k=rec["k"])
                self.say(f"[감독] S{look['session']} 세션 handoff를 받았다 — 메인이 stop에서 멈췄다")
                return "rotate"
            if action == "finish":
                return "finish"
            if rec.pop("limited", None):    # 사용 한도에 걸려 끝난 턴: 정리하고, 풀릴 때까지 기다렸다가 다시 보낸다
                fixed = await self._tidy(look, rec)
                if fixed is None:
                    rec["why"] = "사람 답을 받지 못했다"
                    return "give_up"
                if not await self._wait_limit(rec):
                    return "give_up"
                prompt, idle = REPROMPT + " " + LIMIT_RESUMED + "".join(f" 감독: {x}." for x in fixed), 0
                B.note(self.root, "reprompt", k=rec["k"], action=action, fixed=["사용 한도가 풀림", *fixed])
                continue
            rec["limit_waits"] = 0
            running = session.running()
            if running:     # 백그라운드 서브에이전트가 돈다. 보고가 오면 CLI가 다음 턴을 연다
                B.note(self.root, "wait_background", k=rec["k"], running=running)
                self.say(f"[감독] 백그라운드 서브에이전트 {len(running)}개가 돈다 — 그 보고로 열리는 다음 턴을 기다린다")
                prompt, idle = None, 0
                continue
            if action == "stop":        # 교대 중이 아닌데 보낼 단위도 질문도 없다
                rec["why"] = one_line(look["next"]["why"], 160)
                return "give_up"
            moved = B.load(self.root) != before
            fixed = await self._tidy(look, rec)
            if fixed is None:
                rec["why"] = "사람 답을 받지 못했다"
                return "give_up"
            idle = 0 if (moved or fixed) else idle + 1
            if idle >= self.cfg.max_idle_turns:
                rec["why"] = f"메인이 칠판을 그대로 둔 채 턴을 {idle}번 이어서 끝냈다(지금 next_action: {action})"
                return "give_up"
            fixed += [f"턴을 끊었다({one_line(c, 80)})" for c in rec["cuts"][cuts:]]
            prompt = REPROMPT + "".join(f" 감독: {x}." for x in fixed)
            B.note(self.root, "reprompt", k=rec["k"], action=action, fixed=fixed or None)
            self.say(f"[감독] 메인이 finish·stop 전에 턴을 끝냈다(지금 next_action: {action}) — 이어서 하라고 다시 보낸다")

    async def _turn(self, session: MainSession, rec: dict, prompt: str | None) -> None:
        """턴 하나의 이벤트를 끝까지 받는다. 이벤트를 하나 볼 때마다 다음 이벤트를 부른다(가짜 세션은 감독이 볼 때까지
        서브에이전트를 세워 둔다). 다음 이벤트를 기다리는 동안 시간 한도를 본다(4단계).
          - 메인이 칠판을 바꾸지 않은 채 툴 결과를 max_idle_calls번 이어 받았다(wait만 되풀이) → 턴을 끊는다
          - 턴이 열린 채 quiet_s 동안 이벤트가 없다 → 턴을 끊는다
          - 백그라운드 보고를 기다리는데(prompt None) quiet_s 동안 아무것도 없다 → 세션이 죽은 것으로 본다
          - 끊은 뒤 grace_s 안에 턴이 끝나지 않는다 → 세션이 죽은 것으로 본다"""
        turn = session.turn(prompt)
        it = turn.__aiter__()
        nxt: asyncio.Future | None = None
        cut: str | None = None
        last, calls = B.load(self.root), 0
        try:
            while True:
                if nxt is None:
                    nxt = asyncio.ensure_future(it.__anext__())
                limit = self.cfg.grace_s if cut else self.cfg.quiet_s
                done, _ = await asyncio.wait({nxt}, timeout=limit)
                if not done:
                    if cut:
                        raise SessionDied(f"턴을 끊었는데 {limit:g}초 안에 끝나지 않았다({cut})")
                    if prompt is None:
                        raise SessionDied(f"백그라운드 보고를 기다렸지만 {limit:g}초 동안 아무것도 오지 않았다"
                                          f"(돌던 작업: {', '.join(session.running()) or '없음'})")
                    cut = f"턴이 {limit:g}초 동안 조용하다"
                    await self._cut(session, rec, cut)
                    continue
                task, nxt = nxt, None
                try:
                    ev = task.result()
                except StopAsyncIteration:
                    return
                if ev.say:
                    self.say(f"[메인 {rec['k']}] {ev.say}" if ev.main else f"[  서브] {ev.say}")
                if ev.kind == "end" and isinstance(ev.data, dict) and ev.data.get("cost_usd") is not None:
                    rec["cost"] = ev.data["cost_usd"]       # SDK ResultMessage.total_cost_usd(세션의 마지막 값을 남긴다)
                if ev.kind == "limit" and isinstance(ev.data, dict):
                    self._note_limit(rec, ev.data)
                await self._watch(session, rec, ev)
                if rec["why"]:
                    return
                if cut or not (ev.main and ev.kind == "tool" and isinstance(ev.data, dict) and "result" in ev.data):
                    continue
                now = B.load(self.root)
                calls = 0 if now != last else calls + 1
                last = now
                if calls >= self.cfg.max_idle_calls:
                    action = B.peek(self.root)["next"]["action"]
                    cut = f"메인이 칠판을 바꾸지 않은 채 툴 결과를 {calls}번 이어 받았다(지금 next_action: {action})"
                    await self._cut(session, rec, cut)
        finally:
            if nxt is not None and not nxt.done():
                nxt.cancel()
                try:
                    await nxt
                except BaseException:   # 끊긴 기다림이 내는 CancelledError · 세션 오류는 여기서 버린다
                    pass
            await turn.aclose()

    async def _cut(self, session: MainSession, rec: dict, why: str) -> None:
        """도는 턴을 끊는다. 끊긴 턴은 끝 이벤트를 내고 끝나고, 턴 끝 정리(잡힌 단위 풀기 · 다시 보내기)가 이어진다."""
        rec["cuts"].append(why)
        B.note(self.root, "interrupt", k=rec["k"], why=why)
        self.say(f"[감독] {why} — 턴을 끊는다")
        try:
            await session.interrupt()
        except SessionDied:
            raise
        except Exception as exc:
            raise SessionDied(f"턴을 끊지 못했다: {one_line(exc, 120)}") from exc

    def _note_limit(self, rec: dict, info: dict) -> None:
        """사용 한도 이벤트를 적어 둔다. 풀리는 시각은 이벤트 값이 먼저, 없으면 한도 메시지에서 읽는다.
        rejected(한도에 걸림)면 턴이 끝난 뒤 _drive가 기다린다."""
        at = info.get("resets_at") or reset_from_text(info.get("text", ""))
        if at:
            rec["limit_at"] = float(at)
        if info.get("type"):
            rec["limit_kind"] = info["type"]
        if info.get("status") == "rejected":
            rec["limited"] = True

    async def _wait_limit(self, rec: dict) -> bool:
        """사용 한도에 걸렸다: 풀리는 시각 + limit_margin_s까지 기다린다. 시각을 모르면 limit_recheck_s 뒤 다시 해 본다.
        limit_wait_max_s보다 오래 기다려야 하거나 이어서 기다린 횟수가 max_limit_waits를 넘으면 False(감독이 멈춘다)."""
        kind = rec.get("limit_kind", "?")
        at = rec.pop("limit_at", None)
        now = time.time()
        wait = max(at - now, 0.0) + self.cfg.limit_margin_s if at else self.cfg.limit_recheck_s
        until = time.strftime("%m-%d %H:%M", time.localtime(now + wait))
        rec["limit_waits"] = rec.get("limit_waits", 0) + 1
        if wait > self.cfg.limit_wait_max_s or rec["limit_waits"] > self.cfg.max_limit_waits:
            rec["why"] = (f"사용 한도({kind})가 {until}쯤 풀린다 — 기다리지 않고 멈춘다. "
                          "풀린 뒤 같은 명령(기록 파일 이름만 바꿔)으로 다시 실행하면 칠판에서 이어 간다")
            return False
        B.note(self.root, "limit_wait", k=rec["k"], kind=kind, until=until, wait_s=round(wait))
        self.say(f"[감독] 사용 한도({kind})에 걸렸다 — {until}까지 기다렸다가 이어 간다")
        await self.sleep(wait)
        B.note(self.root, "limit_resume", k=rec["k"], kind=kind)
        return True

    async def _watch(self, session: MainSession, rec: dict, ev: Event) -> None:
        """context 사용률을 읽고 문턱 이상이면 교대 표시를 켠다. 이미 켜져 있으면 읽지 않는다."""
        if B.drain_on(self.root):
            return
        now = time.monotonic()
        if not ev.main and now - self._polled < self.cfg.poll_gap:
            return
        self._polled = now
        try:
            usage = await session.context()
        except SessionDied:
            raise
        except Exception as exc:        # 한 번 못 읽었다고 세션을 버리지 않는다. 다음 이벤트에서 다시 읽는다
            self.say(f"[감독] context 사용률을 읽지 못했다: {one_line(exc, 120)}")
            return
        pct = float(usage["percent"])
        rec["readings"].append(pct)
        above = self.cfg.threshold_above
        if above is not None and len(self.sessions) == 1 and len(rec["readings"]) == 1:
            self.threshold = round(pct + above, 2)      # 창 크기를 몰라도 메인 context가 그만큼 늘면 교대한다
            B.note(self.root, "threshold", k=rec["k"], first=pct, above=above, threshold=self.threshold)
            self.say(f"[감독] 첫 읽기 {pct:.2f}% + {above:g}%p — 교대 문턱을 {self.threshold:g}%로 정한다")
        if pct >= self.threshold and len(rec["readings"]) == 1:
            rec["why"] = (f"새 세션이 처음부터 context {pct:.1f}% ≥ 문턱 {self.threshold:g}%다 — "
                          "교대해도 같으니 문턱을 높인다")
            return
        if pct >= self.threshold:
            B.set_drain(self.root, True, f"context {pct:.1f}% ≥ 문턱 {self.threshold:g}%")
            B.note(self.root, "drain_on", k=rec["k"], percent=pct, threshold=self.threshold,
                   tokens=usage.get("tokens"))
            rec["drain_at"] = pct
            self.say(f"[감독] context {pct:.1f}% ≥ 문턱 {self.threshold:g}% — 교대 표시(drain.flag)를 켠다")

    async def _tidy(self, look: dict, rec: dict) -> list[str] | None:
        """메인이 일찍 끝낸 턴의 뒷정리. 한 일을 한 줄씩 돌려준다. 사람 답을 못 받으면 None."""
        fixed: list[str] = []
        if look["working"]:
            # 메인은 서브에이전트가 다 돌아올 때까지 기다린다. 턴이 끝났는데 잡힌 단위가 있으면 제출 없이 끝난 것이다
            res = B.release_claims(self.root, "서브에이전트가 제출 없이 끝남 — 감독이 풀었다")
            rec["released"] += res["released"]
            fixed.append(f"제출 없이 끝난 단위를 풀었다({', '.join(res['released'])})")
            self.say(f"[감독] 턴이 끝났는데 잡힌 단위가 남았다 — 풀었다: {', '.join(res['released'])}")
        for q in B.peek(self.root)["questions"]:
            wait = self._auto_wait(q, rec)
            text = await self.ask({**q, "auto_after": wait} if wait else q)
            if text is None:
                return None
            auto = text is AUTO
            res = B.answer(self.root, q["id"], q["recommend"] if auto else text, auto=auto)
            if not res["ok"]:
                self.say(f"[감독] {q['id']} 답을 적지 못했다: {res['error']}")
                continue
            rec["answered"].append(q["id"])
            if auto:
                rec["auto_answered"].append(q["id"])
                fixed.append(f"{q['id']} 사람 답이 없어 추천을 그대로 적었다")
                B.note(self.root, "auto_answer", k=rec["k"], qid=q["id"], after_s=wait)
            else:
                fixed.append(f"{q['id']} 사람 답을 칠판에 적었다")
                B.note(self.root, "answer", k=rec["k"], qid=q["id"])
            self.say(f"[감독] {res['report']}")
        return fixed

    def _auto_wait(self, q: dict, rec: dict) -> float:
        """이 질문에서 사람을 기다릴 시간(초). 그동안 사람이 치지 않으면 추천을 그대로 적는다. 0이면 답할 때까지 기다린다.
        자동으로 적는 것은 추천이 있는 '정할 것'(kind=decide) 질문뿐이다. 사람이 직접 해야 끝나는 일(hands) · 추천이 없는
        질문(칠판이 올리는 회차 한도 질문 포함) · 종류가 없는 옛 칠판의 질문은 기다린다. 같은 일의 같은 회차에서 추천을
        auto_max번 자동으로 적었는데 또 물으면, 추천으로 풀리지 않는 일로 보고 그 질문부터 사람을 기다린다."""
        if self.cfg.auto_after_s <= 0 or q.get("kind") != "decide" or not q.get("recommend"):
            return 0.0
        used = q.get("autos", 0)
        if used >= self.cfg.auto_max:
            B.note(self.root, "auto_hold", k=rec["k"], qid=q["id"], task=q["task"], autos=used)
            self.say(f"[감독] {q['task']}은 이 회차에 추천을 자동으로 {used}번 적었는데 또 물었다 — "
                     f"{q['id']}는 사람 답을 기다린다")
            return 0.0
        return self.cfg.auto_after_s

    def _submitted_in(self, board_session: int | None) -> bool:
        """그 칠판 세션에서 서브에이전트가 제출(handoff · verdict · 질문)을 하나라도 남겼나."""
        return any(e["ev"] in ("handoff", "verdict", "question") and e["s"] == board_session
                   for e in B.read_log(self.root))

    def _recover(self, rec: dict) -> None:
        """세션이 handoff 없이 끝났다: 잡힌 단위를 풀고, 칠판 세션을 대신 닫고, 교대 표시를 지운다."""
        look = B.peek(self.root)
        why = one_line(rec["why"], 60)
        released: list[str] = []
        if look["working"]:
            released = B.release_claims(self.root, f"세션이 handoff 없이 끝남({why})")["released"]
            rec["released"] += released
        if not look["closed"]:
            B.close_session(self.root, one_line(
                f"감독: S{look['session']} 세션이 handoff 없이 끝남({why}) — 풀린 단위: {', '.join(released) or '없음'}"
                " — 새 세션은 board를 읽고 next_action부터"))
        B.set_drain(self.root, False)
        B.note(self.root, "recover", k=rec["k"], released=released or None, why=rec["why"])
        closed = "은 이미 닫혀 있었다" if look["closed"] else "을 대신 닫았다"
        self.say(f"[감독] {rec['k']}번째 메인 세션이 끝났다({why}) — 잡힌 단위 {len(released)}개를 풀었고, "
                 f"S{look['session']} 세션{closed}")

    def _stop(self, end: str, why: str | None) -> dict:
        if end == "finish" and B.drain_on(self.root):     # 마지막 턴 끝에서 문턱을 넘었어도 할 일이 없다
            B.set_drain(self.root, False)
        B.note(self.root, end, why=why)
        b = B.load(self.root)
        view = B.summary(b, B.drain_on(self.root))
        if end == "finish":
            self.say(f"[감독] finish — 일 {view['done']} done. 세션을 닫고 끝낸다")
        else:
            self.say(f"[감독] 멈춤 — {why}. 칠판을 보고 정한다: python board.py show --board {self.root}")
        autos = [{"id": qid, "task": q["task"], "round": q["round"], "text": q["text"], "answer": q["answer"]}
                 for rec in self.sessions for qid in rec["auto_answered"] for q in [b["questions"][qid]]]
        return {"end": end, "why": why, "sessions": self.sessions, "board": view, "auto_answers": autos}


def drop_typed_ahead() -> None:
    """질문을 보이기 전에 터미널에 쳐 둔 글을 버린다. 감독이 도는 동안 친 줄이 다음 질문의 답으로 들어가지 않고,
    그때 친 엔터가 추천 답을 받아들이지도 않는다. 터미널이 아니면(시험 · 파이프) 아무것도 하지 않는다."""
    try:
        if sys.platform == "win32":
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


REINPUT = sys.platform == "darwin" or "bsd" in sys.platform     # 읽지 않은 글자를 커널이 줄 편집 안으로 다시 넣는 터미널


def _typed(data: bytes) -> str:
    """기다리는 동안 친 글자를 글로 바꾼다. 첫 줄바꿈까지만 받고(그 뒤는 미리 친 글이다), 글자가 아닌 키는 뺀다."""
    line, newline, _ = data.decode("utf-8", errors="ignore").partition("\n")
    out: list[str] = []
    for ch in KEYS.sub("", line):
        if ch in "\x7f\b":
            if out:
                out.pop()
        elif ch >= " ":
            out.append(ch)
    return "".join(out) + newline


def on_terminal() -> bool:
    """사람이 치는 터미널에서 도나. 아니면(파이프 · 시험 · 닫힌 입력) 질문에서 시간을 재지 않고 전처럼 줄을 읽는다."""
    try:
        return os.isatty(sys.stdin.fileno())
    except (AttributeError, ValueError, OSError):
        return False


def _wait_key(timeout: float, stop: threading.Event) -> str | None:
    """wait_key의 몸통(실 하나에서 돈다). 터미널을 글자 하나씩 알리게 바꿔 두고 기다린 뒤, 나갈 때 되돌린다."""
    if not on_terminal():
        return ""
    fd = sys.stdin.fileno()
    end = time.monotonic() + timeout
    if sys.platform == "win32":
        import msvcrt
        while not msvcrt.kbhit():       # 줄을 다 치기 전에도 안다. 친 글자는 그대로 두어 input이 읽는다
            if stop.is_set() or time.monotonic() >= end:
                return None
            time.sleep(0.1)
        return ""
    import select
    import termios
    try:
        old = termios.tcgetattr(fd)
        new = termios.tcgetattr(fd)
        new[3] &= ~(termios.ICANON | termios.ECHO)  # 엔터 전에도 글자가 온 것을 안다. 그동안 친 글은 아래에서 보인다
        new[6][termios.VMIN], new[6][termios.VTIME] = 1, 0
        termios.tcsetattr(fd, termios.TCSANOW, new)
    except termios.error:               # 설정을 바꿀 수 없는 터미널이다. 시간을 재지 않고 전처럼 읽는다
        return ""
    try:
        while not select.select([fd], [], [], 0.2)[0]:
            if stop.is_set() or time.monotonic() >= end:
                return None
        if REINPUT:                     # 읽지 않고 둔다. 설정을 되돌리면 커널이 다시 넣어 보이고, 지울 수도 있다
            return ""
        time.sleep(0.05)                # 붙여 넣은 글이 마저 오게 잠깐 둔다
        data = b""
        while b"\n" not in data and select.select([fd], [], [], 0)[0]:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            data += chunk
        typed = _typed(data)
        sys.stdout.write(typed)         # 꺼 둔 echo 대신 보인다. 이어서 치는 글은 터미널이 보인다
        sys.stdout.flush()
        return typed
    except (OSError, ValueError):       # 기다리는 동안 터미널이 닫혔다. 부른 쪽의 input이 닫힌 입력을 알린다
        return ""
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSANOW, old)
        except termios.error:
            pass


async def wait_key(timeout: float) -> str | None:
    """사람이 터미널에 치기 시작할 때까지 timeout초 기다린다.
    돌려주는 값: None = 그동안 아무것도 치지 않았다 / 글 = 치기 시작했다. 글은 기다리는 동안 이미 읽은 부분이고
    (줄바꿈으로 끝나면 줄이 끝났다), 나머지 줄은 부른 쪽이 input으로 읽는다. 터미널이 아니면(파이프 · 시험) 기다리지
    않고 ""를 돌려준다 — 부른 쪽이 전처럼 줄을 읽는다."""
    stop = threading.Event()
    try:
        return await asyncio.to_thread(_wait_key, timeout, stop)
    finally:
        stop.set()      # 기다리다 끊겨도(Ctrl-C) 실이 터미널 설정을 되돌리고 끝난다


async def ask_terminal(q: dict) -> str | _Auto | None:
    """열린 질문 하나를 이 터미널에서 사람에게 묻는다. 입력이 닫히면 None.
      - 묻는 에이전트가 적은 추천 답(recommend)이 있으면 함께 보이고, 빈 답(엔터)은 그 추천 답으로 받는다.
        추천이 없으면 빈 답은 다시 묻는다.
      - 사람이 직접 해야 끝나는 일(kind=hands)은 엔터로 넘어가지 않는다. recommend는 '사람이 할 일'로 보이고,
        하고 나서 친 답만 받는다.
      - 질문에 auto_after(초)가 실려 오면(감독이 싣는다) 그동안 사람이 아무것도 치지 않을 때 AUTO를 돌려준다.
        글자를 하나라도 치면 시간을 더 재지 않고 답이 끝날 때까지 기다린다. 터미널이 아니면 재지 않는다."""
    rec = q.get("recommend") or ""
    hands = q.get("kind") == "hands"
    wait = float(q.get("auto_after") or 0) if rec and not hands and on_terminal() else 0.0
    print(f"\n[사람에게 묻는다] {q['id']} · {q['task']}/{','.join(q['roles'])}"
          + (" · 사람이 직접 해야 하는 일" if hands else ""), flush=True)
    print(f"  {q['text']}", flush=True)
    if q.get("why"):
        print(f"  왜 묻나: {q['why']}", flush=True)
    if rec:
        print(f"  {'사람이 할 일' if hands else 'AI 추천'}: {rec}", flush=True)
    if hands:
        print("  직접 한 뒤 한 줄로 답한다(엔터만으로는 넘어가지 않는다)", flush=True)
    if wait:
        print(f"  {span(wait)} 동안 아무것도 치지 않으면 추천대로 적는다(치기 시작하면 답을 기다린다)", flush=True)
    drop_typed_ahead()
    prompt = "  답(엔터 = 추천대로)> " if rec and not hands else "  답> "
    while True:
        head = ""
        if wait:
            print(prompt, end="", flush=True)
            typed = await wait_key(wait)
            if typed is None:
                print(f"\n  {span(wait)} 동안 답이 없어 추천대로 적는다", flush=True)
                return AUTO
            wait, prompt, head = 0.0, "", typed     # 치기 시작했다. 이 질문은 더 재지 않는다
        try:
            text = (head if head.endswith("\n") else head + await asyncio.to_thread(input, prompt)).strip()
        except EOFError:
            return None
        if text:
            return text
        if rec and not hands:
            print("  추천대로 적는다", flush=True)
            return rec


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="감독: 메인 세션을 열고 닫으며 칠판 하네스를 끝까지 돌린다")
    ap.add_argument("--board", help="칠판 폴더 (기본: RELAY_BOARD_DIR 또는 board/, --fake면 runs/fake-<대본>)")
    ap.add_argument("--threshold", type=float, default=60.0, help="교대 문턱: context 사용률 %% (기본 60)")
    ap.add_argument("--threshold-above", type=float, metavar="%p",
                    help="(4단계) 첫 세션의 첫 읽기 + 이 값을 문턱으로 쓴다(--threshold 대신). 창 크기를 몰라도 교대를 한 번 본다")
    ap.add_argument("--fake", metavar="대본", help="가짜 메인 세션으로 돌린다: fake_sessions.json의 대본 이름. "
                                                 "칠판은 fake_tasks.json으로 새로 만든다")
    ap.add_argument("--auto-answer", action="store_true", help="--fake에서 사람 대신 대본의 answers로 답한다")
    ap.add_argument("--init", metavar="일목록.json", help="진짜 세션: 칠판을 이 일 목록으로 새로 만들고 시작한다")
    ap.add_argument("--model", help="진짜 세션(메인)의 모델 (기본: relay.json 또는 Claude Code 기본값)")
    ap.add_argument("--project", help="(4단계) 프로젝트 폴더. 세션 cwd가 되고, 일 목록·칠판·지시문은 그 옆 <이름>-relay/에 둔다")
    ap.add_argument("--relay", help="--project의 relay 폴더 (기본: <프로젝트>-relay)")
    ap.add_argument("--dry-run", action="store_true", help="--project: 세션을 열지 않고 설정과 점검 결과만 보인다")
    ap.add_argument("--reset", action="store_true", help="--project: 있던 칠판·기록을 지우고 relay의 tasks.json으로 새로 만든다")
    ap.add_argument("--build-model", help="--project: build 서브에이전트 모델 (기본: relay.json 또는 메인과 같음)")
    ap.add_argument("--review-model", help="--project: review 서브에이전트 모델 (기본: relay.json 또는 메인과 같음)")
    for who in ("", "build-", "review-"):
        ap.add_argument(f"--{who}effort", choices=["low", "medium", "high", "xhigh", "max"],
                        help=f"--project: {who.rstrip('-') or '메인'}의 effort (기본: relay.json 또는 모델 기본값)")
    ap.add_argument("--budget", type=float, help="진짜 세션: 메인 세션 하나의 비용 한도 USD (SDK max_budget_usd)")
    ap.add_argument("--quiet", type=float, default=Settings.quiet_s,
                    help=f"턴이 이 초 동안 조용하면 끊는다 (기본 {Settings.quiet_s:g})")
    ap.add_argument("--max-idle-calls", type=int, default=Settings.max_idle_calls,
                    help=f"메인이 칠판을 바꾸지 않은 채 툴 결과를 이만큼 이어 받으면 턴을 끊는다 (기본 {Settings.max_idle_calls})")
    ap.add_argument("--auto-after", type=float, metavar="초",
                    help="추천이 있는 '정할 것' 질문에 사람이 이 초 동안 아무것도 치지 않으면 추천을 그대로 적고 이어 간다. "
                         f"0이면 모든 질문에서 사람 답을 기다린다 (기본: relay.json의 auto_after_s 또는 {Settings.auto_after_s:g})")
    args = ap.parse_args(argv)
    if args.auto_after is not None and args.auto_after < 0:
        ap.error("--auto-after: 0 이상의 초")
    settings = Settings(threshold=args.threshold, quiet_s=args.quiet, max_idle_calls=args.max_idle_calls,
                        threshold_above=args.threshold_above)
    if args.auto_after is not None:
        settings.auto_after_s = args.auto_after
    if args.project:
        return run_project(args, settings)
    if args.fake:
        import fake_session as F
        root = Path(args.board).resolve() if args.board else HERE / "runs" / f"fake-{args.fake}"
        run = F.FakeRun.start(root, args.fake)
        opener: Callable[[int], MainSession] = run.open
        ask: Ask = run.answer if args.auto_answer else ask_terminal
        print(f"[감독] 가짜 대본 {args.fake}: {run.script.get('설명', '')}")
    else:
        from sdk_session import SdkMainSession
        root = B.resolve_root(args.board)
        if args.init:
            B.init_board(root, json.loads(Path(args.init).read_text(encoding="utf-8")), force=True)
        if not (root / B.BOARD_NAME).exists():
            print(f"칠판이 없다: {root / B.BOARD_NAME} — --init 일목록.json 또는 python board.py init", file=sys.stderr)
            return 1
        opener = lambda k: SdkMainSession(root, model=args.model, budget=args.budget,     # noqa: E731
                                          on_hook=lambda line: print(f"[    훅] {line}", flush=True))
        ask = ask_terminal
        settings.poll_gap = 1.0
    return _finish(asyncio.run(Supervisor(root, opener, ask, settings).run()), root)


def _finish(result: dict, root: Path) -> int:
    print("\n[칠판 끝 상태]")
    for line in result["board"]["tasks"]:
        print(f"  {line}")
    print("[메인 세션] 다음 문턱을 정할 때 본다: 세션마다 메인 context 처음 → 가장 높을 때, 비용")
    for rec in result["sessions"]:
        r = rec["readings"]
        gauge = f"{r[0]:.2f}% → {max(r):.2f}% (읽기 {len(r)}번)" if r else "읽기 없음"
        cost = f" · ${rec['cost']:.2f}" if rec.get("cost") is not None else ""
        print(f"  {rec['k']}번째: {gauge} · 끝 {rec['end']}{cost}")
    costs = [rec["cost"] for rec in result["sessions"] if rec.get("cost") is not None]
    if costs:
        print(f"  비용 합계 ${sum(costs):.2f} (세션마다 마지막 total_cost_usd)")
    autos = result.get("auto_answers") or []
    if autos:
        print(f"[사람이 보지 않은 답] 사람 답이 없어 추천을 그대로 적은 질문 {len(autos)}개 — "
              "다르게 정하려면 일 목록에 고칠 일을 더해 다시 돌린다")
        for a in autos:
            print(f"  {a['id']} · {a['task']} r{a['round']}: {a['text']}")
            print(f"      적은 답: {a['answer']}")
    print(f"칠판: {root / B.BOARD_NAME}\n기록: {root / B.LOG_NAME}")
    return 0 if result["end"] == "finish" else 2


def prepare_board(root: Path, spec: dict, reset: bool) -> str:
    """(4단계) 칠판이 없거나 --reset이면 일 목록으로 새로 만든다. 있으면 일 목록에 새로 넣은 일만 더한다.
    돌려주는 값은 감독이 알릴 한 줄(할 말이 없으면 ""). 더하지 못하면 ValueError."""
    if reset or not (root / B.BOARD_NAME).exists():
        B.init_board(root, spec, force=reset)
        return f"[감독] 칠판을 일 목록으로 만들었다: {root / B.BOARD_NAME}"
    res = B.add_tasks(root, spec)
    if not res["ok"]:
        raise ValueError(f"일 목록의 새 일을 칠판에 더하지 못했다 — {res['error']}")
    if res["added"]:
        return f"[감독] 일 목록의 새 일 {len(res['added'])}개를 칠판에 더했다: {', '.join(res['added'])}"
    return ""


def run_project(args: argparse.Namespace, settings: Settings) -> int:
    """(4단계) 프로젝트에 붙여 돌린다. 세션 cwd = 프로젝트, 칠판 = <relay>/board, 지시문·권한 = relay.py가 만든다."""
    import relay as R
    from sdk_session import SdkMainSession
    rel = R.locate(args.project, args.relay)
    plan = R.plan(rel)
    override = {"main": args.model, B.BUILD: args.build_model, "review": args.review_model}
    effort = {"main": args.effort, B.BUILD: args.build_effort, "review": args.review_effort}
    for line in R.describe(plan, plan.models(override), plan.efforts(effort)):
        print(line)
    gate = (f"첫 읽기 + {settings.threshold_above:g}%p" if settings.threshold_above is not None
            else f"{settings.threshold:g}%")
    print(f"  감독: 교대 문턱 {gate} · 턴 끊기: 칠판 그대로 툴 결과 {settings.max_idle_calls}번 / "
          f"조용함 {settings.quiet_s:g}초 · 비용 한도 {f'${args.budget:g}/세션' if args.budget else '없음'}")
    if args.auto_after is None and plan.cfg.get("auto_after_s") is not None:
        settings.auto_after_s = float(plan.cfg["auto_after_s"])     # 명령줄 값이 relay.json보다 먼저다
    print("  사람 답이 없을 때: " + (
        f"추천이 있는 '정할 것' 질문은 {span(settings.auto_after_s)} 동안 아무것도 치지 않으면 추천을 그대로 적는다"
        f"(같은 일의 같은 회차에서 {settings.auto_max}번까지). 사람이 직접 해야 하는 일과 추천이 없는 질문은 기다린다 "
        "— 모두 기다리게 하려면 --auto-after 0" if settings.auto_after_s > 0
        else "모든 질문에서 사람 답을 기다린다(--auto-after 0 또는 relay.json auto_after_s: 0)"))
    if plan.problems:
        return 1
    if args.dry_run:
        return 0
    root = rel.board
    try:
        said = prepare_board(root, plan.spec, args.reset)
    except ValueError as exc:
        print(f"[감독] {exc}", file=sys.stderr)
        return 1
    if said:
        print(said)
    kwargs = plan.session_kwargs(override, effort)
    opener = lambda k: SdkMainSession(root, budget=args.budget,     # noqa: E731
                                      on_hook=lambda line: print(f"[    훅] {line}", flush=True), **kwargs)
    settings.poll_gap = 1.0
    return _finish(asyncio.run(Supervisor(root, opener, ask_terminal, settings).run()), root)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
