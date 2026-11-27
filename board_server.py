#!/usr/bin/env python3
"""board_server.py — 칠판 MCP 서버(stdio). 툴 8개는 board.py의 같은 이름 함수를 그대로 부른다.

  메인 세션   : next_action · board · session_handoff · answer
  서브에이전트: get_task · submit_handoff(build) · submit_verdict(review) · raise_question

실행: python board_server.py [--board 칠판폴더]
mcp는 1.x로 고정한다(pip install "mcp<2"). 2.x에는 mcp.server.fastmcp가 없다.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

import board as B

INSTRUCTIONS = (
    "칠판 MCP 서버다. 메인 세션은 next_action이 시키는 대로만 움직이고, 서브에이전트에게는 task_id와 role만 넘긴다. "
    "서브에이전트는 get_task로 지시서를 받아 일하고, build는 submit_handoff, review는 submit_verdict로 끝낸 뒤 "
    "응답의 report 한 줄만 메인에게 돌려준다. 일의 status(특히 done)는 칠판만 바꾼다. "
    "응답에 drain: true가 있으면 하던 단위만 끝내고 handoff 한 줄을 남긴 뒤 멈춘다."
)


def build_server(root: Path) -> FastMCP:
    mcp = FastMCP("relay-board", instructions=INSTRUCTIONS, log_level="WARNING")

    @mcp.tool()
    def next_action() -> dict[str, Any]:
        """[메인] 지금 할 일 하나. action: dispatch(보낼 단위 목록) | ask_human | wait | session_handoff | stop | finish."""
        return B.next_action(root)

    @mcp.tool()
    def board() -> dict[str, Any]:
        """[메인] 칠판 요약: 세션 번호, 교대 여부, 지난 세션 handoff, 일마다 한 줄, 실행 중 단위, 열린 질문."""
        return B.board(root)

    @mcp.tool()
    def session_handoff(line: str) -> dict[str, Any]:
        """[메인] 이 세션을 닫으며 한 줄을 남긴다. 실행 중인 단위가 없을 때만 된다. 교대 중이면 next_action이 이것을 시킨다."""
        return B.session_handoff(root, line)

    @mcp.tool()
    def get_task(task_id: str, role: str) -> dict[str, Any]:
        """[서브에이전트] 내 단위(task_id + role: build 또는 review 이름)를 잡고 지시서를 받는다. ok가 false면 일하지 않고 report 한 줄만 돌려준다."""
        return B.get_task(root, task_id, role)

    @mcp.tool()
    def submit_handoff(task_id: str, status: Literal["done", "paused"], line: str) -> dict[str, Any]:
        """[build] build를 마치거나(done) 단위 사이에서 멈춘다(paused, line에 '다음: …'). line은 한 줄. 일의 done은 review 뒤 칠판이 정한다."""
        return B.submit_handoff(root, task_id, status, line)

    @mcp.tool()
    def submit_verdict(task_id: str, role: str, verdict: Literal["pass", "rework"], line: str,
                       reasons: list[str] | None = None) -> dict[str, Any]:
        """[review] 판정을 낸다. rework면 reasons에 고칠 것을 한 줄씩. review가 다 모이면 칠판이 합친다: 모두 pass → done, 하나라도 rework → 다음 회차(이유는 다음 지시서에)."""
        return B.submit_verdict(root, task_id, role, verdict, line, reasons)

    @mcp.tool()
    def raise_question(task_id: str, role: str, question: str, kind: Literal["decide", "hands"], why: str = "",
                       recommend: str = "") -> dict[str, Any]:
        """[서브에이전트] 사람에게 묻고 멈춘다. question은 물음표로 끝나는 한 줄. kind로 질문 종류를 고른다. decide: 값·규칙을 정해 달라는 질문이다. recommend에 네가 권하는 답을 한 줄로 적는다(사람이 엔터만 치거나 사람 답이 한동안 없으면 그대로 답이 된다. 권할 답이 없을 때만 비운다). hands: 사람이 직접 해야 끝나는 일(명령 돌리기 · 파일 넣기 · 권한 열기 · 눈으로 확인)을 부탁한다. recommend에는 사람이 할 일을 한 줄로 적는다(이미 한 것처럼 적지 않는다). 사람이 직접 답할 때까지 기다린다. 답은 다음 지시서에 실린다."""
        return B.raise_question(root, task_id, role, question, why, recommend, kind)

    @mcp.tool()
    def answer(question_id: str, text: str) -> dict[str, Any]:
        """[메인] 사람이 한 답을 칠판에 적는다. 그 질문으로 멈춘 단위가 다시 next_action에 나온다."""
        return B.answer(root, question_id, text)

    return mcp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="칠판 MCP 서버 (stdio)")
    ap.add_argument("--board", help="칠판 폴더 (기본: RELAY_BOARD_DIR 또는 이 파일 옆 board/)")
    args = ap.parse_args(argv)
    root = B.resolve_root(args.board)
    if not (root / B.BOARD_NAME).exists():
        print(f"칠판이 없다: {root / B.BOARD_NAME} — 먼저 python board.py init <일 목록.json>", file=sys.stderr)
        return 2
    build_server(root).run()        # 기본 transport = stdio
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
