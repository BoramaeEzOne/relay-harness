"""가짜 에이전트 + 가짜 일 3개로 칠판 MCP 서버를 진짜 stdio로 끝까지 돌린다.

python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import board as B  # noqa: E402
import fake_main as M  # noqa: E402

SPEC = json.loads((HERE / "fake_tasks.json").read_text(encoding="utf-8"))


def briefs(world, **match):
    return [x["brief"] for x in world.trace if x["ev"] == "brief" and all(x.get(k) == v for k, v in match.items())]


class Story(unittest.TestCase):
    """S1: T1 평소 흐름 → T2 rework → T3 build 중 교대.  S2: T3를 이어서 → 모두 done."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "board"
        B.init_board(cls.root, SPEC)
        story = asyncio.run(M.run_story(cls.root, SPEC["fake"], quiet=True))
        cls.world, cls.sessions = story["world"], story["sessions"]
        cls.b, cls.log = B.load(cls.root), B.read_log(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_0_two_sessions_then_finish(self):
        self.assertEqual([s["end"] for s in self.sessions], ["stop", "finish"])
        self.assertEqual([t["status"] for t in self.b["tasks"].values()], ["done"] * 3)
        self.assertEqual(self.b["session"], {"no": 2, "closed": False})
        self.assertFalse(B.drain_on(self.root))
        self.assertEqual(B._problems(self.b), [])

    def test_1_normal_flow(self):
        """T1: build → review 3개 → 합치기 → done. done을 만든 기록은 칠판의 merge 하나뿐이다."""
        kinds = [(e["ev"], e.get("role")) for e in self.log if e.get("task") == "T1"]
        self.assertEqual(kinds[:2], [("claim", "build"), ("handoff", "build")])
        reviews = [(ev, f"review-{i}") for ev in ("claim", "verdict") for i in (1, 2, 3)]
        self.assertEqual(sorted(kinds[2:8]), sorted(reviews))
        self.assertEqual(kinds[8:], [("merge", None)])
        made_done = [(e["ev"], e["result"]) for e in self.log if e.get("task") == "T1" and e.get("task_status") == "done"]
        self.assertEqual(made_done, [("merge", "pass")])
        self.assertEqual(len(self.b["tasks"]["T1"]["rounds"]), 1)

    def test_2_rework_reason_reaches_next_brief(self):
        reason = SPEC["fake"]["tasks"]["T2"]["rework"]["reason"]
        r1, r2 = self.b["tasks"]["T2"]["rounds"]
        self.assertEqual(r1["merge"], "rework")
        self.assertEqual(r1["verdicts"]["review-2"]["reasons"], [reason])
        [first] = briefs(self.world, task="T2", role="build", round=1)
        self.assertNotIn("rework", first)
        [brief] = briefs(self.world, task="T2", role="build", round=2)
        self.assertEqual(brief["rework"], [{"round": 1, "by": "review-2", "reasons": [reason]}])
        self.assertIn(f"rework 반영: {reason}", r2["handoffs"][-1]["line"])     # build가 받아서 고쳤다
        [review_brief] = briefs(self.world, task="T2", role="review-2", round=2)
        self.assertEqual(review_brief["rework"], brief["rework"])               # review도 지난 이유를 본다
        self.assertEqual((r2["merge"], self.b["tasks"]["T2"]["status"]), ("pass", "done"))

    def test_3_rotation_resumes_where_it_stopped(self):
        paused, done = self.b["tasks"]["T3"]["rounds"][0]["handoffs"]
        self.assertEqual((paused["status"], paused["s"], done["status"], done["s"]), ("paused", 1, "done", 2))
        self.assertIn("다음:", paused["line"])
        [s1] = self.b["sessions"]
        self.assertEqual((s1["no"], s1["drain"]), (1, True))
        # S1에서 잡은 단위는 모두 S1 안에서 handoff·verdict·질문으로 닫혔다
        key = lambda e: (e["task"], e["role"], e["round"])     # noqa: E731
        claimed = {key(e) for e in self.log if e["s"] == 1 and e["ev"] == "claim"}
        closed = {key(e) for e in self.log if e["s"] == 1 and e["ev"] in ("handoff", "verdict", "question")}
        self.assertLessEqual(claimed, closed)
        # 교대 표시가 켜진 뒤로는 새로 잡힌 단위가 없다
        last_claim = max(i for i, e in enumerate(self.log) if e["s"] == 1 and e["ev"] == "claim")
        paused_at = next(i for i, e in enumerate(self.log) if e["ev"] == "handoff" and e.get("status") == "paused")
        self.assertLess(last_claim, paused_at)
        # 교대 뒤에 뜬 T2/review-3은 시작하지 않고 report 한 줄로 멈췄고, 그 단위는 S2에서 했다
        [late] = [x for x in self.world.trace if x["ev"] == "refused"]
        self.assertEqual((late["task"], late["role"]), ("T2", "review-3"))
        self.assertIn("교대", late["line"])
        self.assertEqual(self.b["tasks"]["T2"]["rounds"][0]["verdicts"]["review-3"]["s"], 2)
        # S2는 멈춘 일부터: T3 build(멈춘 handoff 한 줄을 지시서에 담아)와 거절된 T2/review-3
        self.assertEqual(self.sessions[1]["dispatches"][0],
                         [{"task_id": "T2", "role": "review-3", "round": 1},
                          {"task_id": "T3", "role": "build", "round": 1, "resume": True}])
        [brief] = briefs(self.world, task="T3", role="build", session=2)
        self.assertEqual(brief["resume"], {"line": paused["line"], "session": 1})
        # 단위는 한 번씩만: S1에서 1, S2에서 2·3
        units = [(x["unit"], x["session"]) for x in self.world.trace if x["ev"] == "unit" and x["task"] == "T3"]
        self.assertEqual(units, [(1, 1), (2, 2), (3, 2)])

    def test_4_main_gets_one_line_reports(self):
        reports = [line for s in self.sessions for line in s["reports"]]
        self.assertGreaterEqual(len(reports), 17)
        for line in reports:
            self.assertIsInstance(line, str)
            self.assertNotIn("\n", line)


class QuestionFlow(unittest.TestCase):
    """질문: build가 묻고 멈춤 → next_action이 ask_human → 사람 답 → 다음 지시서에 답이 실린다."""

    def test_question_and_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "board"
            B.init_board(root, SPEC)
            fake = {"units": ["구현"], "tasks": {"T1": {"ask": {"round": 1, "question": "날짜 형식은 YYYY-MM-DD 하나만 받나?"}}}}
            answers = {"T1/build": "YYYY-MM-DD 하나만 받는다"}
            story = asyncio.run(M.run_story(root, fake, answers, quiet=True))
            self.assertEqual([s["end"] for s in story["sessions"]], ["finish"])
            b = B.load(root)
            q = b["questions"]["Q1"]
            self.assertEqual((q["task"], q["roles"], q["answer"]), ("T1", ["build"], answers["T1/build"]))
            first, second = briefs(story["world"], task="T1", role="build")
            self.assertNotIn("answers", first)
            self.assertEqual(second["answers"], [{"id": "Q1", "q": q["text"], "a": q["answer"]}])
            self.assertIn("답 반영(Q1)", b["tasks"]["T1"]["rounds"][0]["handoffs"][-1]["line"])
            self.assertEqual([t["status"] for t in b["tasks"].values()], ["done"] * 3)


class TwoProcesses(unittest.TestCase):
    """서버 프로세스 둘이 한 칠판에서 같은 단위를 잡으면 하나만 잡는다(파일 잠금)."""

    def test_one_claim_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "board"
            B.init_board(root, SPEC)
            cmd = [sys.executable, str(HERE / "fake_agent.py"), "--board", str(root), "T1", "build"]
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            procs = [subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, encoding="utf-8", env=env)
                     for _ in range(2)]
            outs = [p.communicate(timeout=60)[0].strip() for p in procs]
            self.assertEqual(len(B.load(root)["tasks"]["T1"]["rounds"][0]["handoffs"]), 1)
            self.assertEqual(sum("시작 안 함" in out for out in outs), 1, outs)


if __name__ == "__main__":
    unittest.main()
