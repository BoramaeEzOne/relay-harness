"""감독 시험 — 가짜 메인 세션(fake_session.py)으로 감독(supervisor.py)을 끝까지 돌린다. 칠판 서버는 진짜 stdio로 뜬다.

python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import board as B  # noqa: E402
import fake_session as F  # noqa: E402
import supervisor as S  # noqa: E402

SPEC = json.loads((HERE / "fake_tasks.json").read_text(encoding="utf-8"))
TOOLS = {"next_action", "board", "session_handoff", "answer", "get_task", "submit_handoff", "submit_verdict",
         "raise_question"}


class Story(unittest.TestCase):
    """대본 하나로 감독을 한 번 끝까지 돌리고, 메서드마다 한 가지씩 본다."""
    script: str | dict = ""
    threshold = 60.0
    settings: dict = {}

    @classmethod
    def ask(cls):
        """사람 자리. 기본은 대본의 answers로 답한다. 사람이 자리에 없는 이야기는 이것을 바꾼다."""
        return cls.fake.answer

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "board"
        cls.fake = F.FakeRun.start(cls.root, cls.script)
        cls.said: list[str] = []
        sup = S.Supervisor(cls.root, cls.fake.open, cls.ask(), S.Settings(threshold=cls.threshold, **cls.settings),
                           say=cls.said.append)
        cls.result = asyncio.run(sup.run())
        cls.recs = cls.result["sessions"]
        cls.b, cls.log = B.load(cls.root), B.read_log(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def sup(self, act):
        return [e for e in self.log if e["ev"] == "sup" and e["act"] == act]

    def at(self, pred):
        """기록에서 조건에 맞는 첫 줄의 자리."""
        return next(i for i, e in enumerate(self.log) if pred(e))

    def briefs(self, **match):
        return [x["brief"] for x in self.fake.world.trace
                if x["ev"] == "brief" and all(x.get(k) == v for k, v in match.items())]

    def units(self, task):
        return [(x["unit"], x["session"]) for x in self.fake.world.trace if x["ev"] == "unit" and x["task"] == task]

    def assert_clean_finish(self):
        self.assertEqual(self.result["end"], "finish", self.result["why"])
        self.assertEqual([t["status"] for t in self.b["tasks"].values()], ["done"] * 3)
        self.assertEqual(self.b["claims"], {})
        self.assertFalse(B.drain_on(self.root))
        self.assertEqual(B._problems(self.b), [])


class Rotation(Story):
    """교대: 문턱 넘음 → drain.flag → 모두 멈춤 → 세션 handoff → 새 세션 → 멈춘 일부터 이어서 → finish."""
    script = "rotation"

    def test_0_two_sessions_then_finish(self):
        self.assert_clean_finish()
        self.assertEqual([r["end"] for r in self.recs], ["rotate", "finish"])
        self.assertEqual(self.b["session"], {"no": 2, "closed": False})

    def test_1_supervisor_sets_drain_at_threshold(self):
        [on] = self.sup("drain_on")
        self.assertEqual((on["k"], on["percent"], on["threshold"]), (1, 61.0, 60.0))
        first = self.recs[0]
        self.assertEqual(first["drain_at"], 61.0)
        self.assertTrue(all(p < 60 for p in first["readings"][:-1]), first["readings"])
        self.assertEqual(self.recs[1]["drain_at"], None)
        # 교대 표시를 켠 것은 감독이다. 가짜 에이전트가 스스로 켜는 대본(drain_after_unit)은 쓰지 않았다
        self.assertFalse(any(k.startswith("drain:") for k in self.fake.world.used))

    def test_2_all_stop_then_session_handoff(self):
        drain_at = self.at(lambda e: e["ev"] == "sup" and e["act"] == "drain_on")
        paused = self.at(lambda e: e["ev"] == "handoff" and e.get("status") == "paused")
        handoff = self.at(lambda e: e["ev"] == "session_handoff")
        self.assertLess(drain_at, paused)
        self.assertLess(paused, handoff)
        self.assertIn("다음: 2/3", self.log[paused]["line"])
        # 교대 뒤로 S1에서 새로 잡힌 단위가 없고, S1에서 잡은 단위는 모두 S1 안에서 닫혔다
        self.assertFalse(any(e["ev"] == "claim" and e["s"] == 1 for e in self.log[drain_at:]))
        key = lambda e: (e["task"], e["role"], e["round"])     # noqa: E731
        claimed = {key(e) for e in self.log if e["s"] == 1 and e["ev"] == "claim"}
        closed = {key(e) for e in self.log if e["s"] == 1 and e["ev"] in ("handoff", "verdict", "question")}
        self.assertLessEqual(claimed, closed)
        # 교대 표시가 켜진 뒤에 뜬 T2/review-3은 시작하지 않았다
        [late] = [x for x in self.fake.world.trace if x["ev"] == "refused"]
        self.assertEqual((late["task"], late["role"]), ("T2", "review-3"))

    def test_3_supervisor_closes_clears_and_opens(self):
        rotate = self.at(lambda e: e["ev"] == "sup" and e["act"] == "rotate")
        off = self.at(lambda e: e["ev"] == "sup" and e["act"] == "drain_off")
        opened = self.at(lambda e: e["ev"] == "session_open")
        handoff = self.at(lambda e: e["ev"] == "session_handoff")
        self.assertLess(handoff, rotate)
        self.assertLess(rotate, off)
        self.assertLess(off, opened)
        self.assertEqual(self.log[opened]["s"], 2)
        first, second = self.fake.sessions
        self.assertTrue(first.closed["drain"])                      # 표시를 지우기 전에 세션을 닫았다
        self.assertLess(first.closed["at"], second.opened_at)       # 닫은 뒤에 새 세션을 열었다
        self.assertEqual(first.calls[-1], "next_action")            # S1은 stop을 받고 끝났다
        self.assertEqual(second.prompts[0], S.FIRST_PROMPT)
        self.assertEqual(second.calls[:2], ["board", "next_action"])     # 새 세션은 칠판부터 읽는다

    def test_4_new_session_resumes_where_it_stopped(self):
        second = self.fake.sessions[1]
        self.assertEqual(second.dispatches[0], [{"task_id": "T2", "role": "review-3", "round": 1},
                                                {"task_id": "T3", "role": "build", "round": 1, "resume": True}])
        paused = self.b["tasks"]["T3"]["rounds"][0]["handoffs"][0]
        [brief] = self.briefs(task="T3", role="build", session=2)
        self.assertEqual(brief["resume"], {"line": paused["line"], "session": 1})
        self.assertEqual(self.units("T3"), [(1, 1), (2, 2), (3, 2)])     # 단위 1은 다시 하지 않았다


class Threshold(unittest.TestCase):
    """문턱은 바꿀 수 있다. 낮추면 더 일찍 교대한다."""

    def run_with(self, threshold):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "board"
            fake = F.FakeRun.start(root, "threshold")
            sup = S.Supervisor(root, fake.open, fake.answer, S.Settings(threshold=threshold), say=lambda line: None)
            result = asyncio.run(sup.run())
            self.assertEqual(result["end"], "finish", result["why"])
            self.assertEqual([t["status"] for t in B.load(root)["tasks"].values()], ["done"] * 3)
            return result["sessions"]

    def test_lower_threshold_drains_earlier(self):
        low, high = self.run_with(30), self.run_with(60)
        for recs, threshold in ((low, 30), (high, 60)):
            for rec in recs:
                if rec["drain_at"] is not None:     # 문턱을 처음 넘은 읽기에서 켰다
                    self.assertGreaterEqual(rec["drain_at"], threshold)
                    self.assertTrue(all(p < threshold for p in rec["readings"][:-1]), rec["readings"])
        self.assertLess(len(low[0]["readings"]), len(high[0]["readings"]))
        self.assertGreater(len(low), len(high))


class Crash(Story):
    """세션이 handoff 없이 죽음: 감독이 잡힌 단위를 풀고 칠판 세션을 대신 닫은 뒤 새 세션이 이어서 한다."""
    script = "crash"

    def test_0_recovers_and_finishes(self):
        self.assert_clean_finish()
        self.assertEqual([r["end"] for r in self.recs], ["crash", "finish"])
        self.assertIn("T1/build#1", self.recs[0]["why"])
        self.assertEqual(self.recs[0]["released"], ["T1/build"])

    def test_1_claim_released_and_session_closed_by_supervisor(self):
        [rel] = [e for e in self.log if e["ev"] == "release"]
        self.assertEqual((rel["task"], rel["role"], rel["claimed_in"]), ("T1", "build", 1))
        self.assertIn("handoff 없이", rel["why"])
        closed = self.at(lambda e: e["ev"] == "session_close")
        self.assertEqual((self.log[closed]["s"], self.log[closed]["by"]), (1, "sup"))
        self.assertLess(self.at(lambda e: e["ev"] == "release"), closed)
        self.assertLess(closed, self.at(lambda e: e["ev"] == "session_open"))
        [s1] = self.b["sessions"]
        self.assertEqual(s1["by"], "sup")
        self.assertIn("풀린 단위: T1/build", s1["line"])
        first, second = self.fake.sessions
        self.assertLess(first.closed["at"], second.opened_at)       # 죽은 세션을 닫은 뒤에 새 세션을 열었다

    def test_2_next_session_redoes_with_note(self):
        [brief] = self.briefs(task="T1", role="build", session=2)
        self.assertNotIn("resume", brief)                   # 멈춘 handoff가 없으니 처음부터
        self.assertEqual(len(brief["released"]), 1)
        self.assertTrue(brief["released"][0].startswith("S1: 세션이 handoff 없이 끝남"))
        self.assertEqual(self.units("T1"), [(1, 1), (1, 2), (2, 2), (3, 2)])


class EarlyEnd(Story):
    """메인이 finish·stop 전에 턴을 끝냄: 감독이 이어서 하라고 다시 보낸다."""
    script = "early_end"

    def test_reprompted_and_finished(self):
        self.assert_clean_finish()
        [rec] = self.recs
        self.assertEqual(rec["end"], "finish")
        self.assertEqual(rec["prompts"], [S.FIRST_PROMPT, S.REPROMPT])
        [again] = self.sup("reprompt")
        self.assertEqual(again["action"], "dispatch")
        self.assertEqual(self.sup("drain_on"), [])
        self.assertEqual(rec["released"], [])


class GiveUp(Story):
    """메인이 칠판을 건드리지 않고 턴을 끝내기만 하면 3번 다시 보낸 뒤 사람에게 넘긴다."""
    script = {"agents": {"units": ["구현"]}, "main": {"early_end": [{"after_calls": 0}]}}

    def test_stops_after_idle_turns(self):
        self.assertEqual(self.result["end"], "give_up")
        self.assertIn("3번", self.result["why"])
        [rec] = self.recs
        self.assertEqual(rec["prompts"], [S.FIRST_PROMPT, S.REPROMPT, S.REPROMPT])
        self.assertEqual([t["status"] for t in self.b["tasks"].values()], ["todo"] * 3)


class StartsOverThreshold(Story):
    """새 세션이 처음부터 문턱 이상이면 교대해도 같다. 교대 표시를 켜지 않고 멈춰 사람에게 넘긴다."""
    script = {"agents": {"units": ["구현"]}, "main": {"context": {"start": 70, "per_call": 1}}}

    def test_stops_without_rotating(self):
        self.assertEqual(self.result["end"], "give_up")
        self.assertIn("처음부터", self.result["why"])
        [rec] = self.recs
        self.assertEqual(rec["readings"], [71.0])
        self.assertEqual(self.sup("drain_on"), [])
        self.assertFalse(B.drain_on(self.root))
        self.assertEqual(self.fake.sessions[0].dispatches, [])


class Question(Story):
    """사람 질문: 메인은 ask_human에서 턴을 끝내고, 감독이 사람에게 물어 답을 칠판에 적는다."""
    script = "question"

    def test_0_supervisor_asks_and_writes_answer(self):
        self.assert_clean_finish()
        [q] = self.fake.asked
        self.assertEqual((q["id"], q["task"], q["roles"]), ("Q1", "T1", ["build"]))
        self.assertEqual(q["recommend"], "YYYY-MM-DD 하나만 받는다")     # build가 적은 추천 답이 감독의 질문까지 온다
        self.assertEqual(self.b["questions"]["Q1"]["answer"], "YYYY-MM-DD 하나만 받는다")
        [again] = self.sup("reprompt")
        self.assertEqual(again["action"], "ask_human")      # 메인은 ask_human에서 턴을 끝냈다
        self.assertIn("Q1", " ".join(again["fixed"]))
        self.assertEqual(self.recs[0]["answered"], ["Q1"])

    def test_1_answer_reaches_next_brief(self):
        first, second = self.briefs(task="T1", role="build")
        self.assertNotIn("answers", first)
        self.assertEqual(second["answers"], [{"id": "Q1", "q": "날짜 형식은 YYYY-MM-DD 하나만 받나?",
                                              "a": "YYYY-MM-DD 하나만 받는다"}])


class Hands(Story):
    """사람이 직접 해야 끝나는 일(kind=hands): 감독은 시간을 재지 않고 묻고, 사람이 한 뒤 친 답을 적는다."""
    script = "hands"

    def test_human_answer_is_written_without_a_clock(self):
        self.assert_clean_finish()
        [q] = self.fake.asked
        self.assertEqual((q["id"], q["kind"], q["recommend"]), ("Q1", "hands", "프로젝트 폴더에서 돌린다: rm -r old/"))
        self.assertNotIn("auto_after", q)
        q1 = self.b["questions"]["Q1"]
        self.assertEqual((q1["answer"], q1.get("auto")), ("지웠다", None))
        self.assertEqual(([e["qid"] for e in self.sup("answer")], self.sup("auto_answer")), (["Q1"], []))
        self.assertEqual(self.result["auto_answers"], [])


class Away(Story):
    """사람이 자리에 없다: 감독은 시간을 재는 질문(auto_after가 실려 온다)에서 답을 못 받으면 추천을 그대로 적는다."""
    human: dict = {}        # 시간을 재지 않는 질문에 사람이 하는 답(질문 번호 → 답)

    @classmethod
    def ask(cls):
        async def away(q: dict):
            cls.fake.asked.append(q)
            return S.AUTO if q.get("auto_after") else cls.human.get(q["id"])
        return away


def asks(*rows: dict) -> dict:
    """T1 build가 rows를 차례로 묻는 대본."""
    return {"agents": {"units": ["구현"], "tasks": {"T1": {"ask": list(rows)}}},
            "main": {"context": {"start": 8, "per_call": 1}}}


class AutoAnswer(Away):
    """사람 답이 없으면 추천이 있는 '정할 것' 질문은 추천을 그대로 적고 이어 간다. 그 답에는 표시가 남는다."""
    script = asks({"question": "날짜 형식은 YYYY-MM-DD 하나만 받나?", "why": "accept에 형식 목록이 없다",
                   "recommend": "YYYY-MM-DD 하나만 받는다"})

    def test_0_recommendation_is_written_and_the_run_finishes(self):
        self.assert_clean_finish()
        [q] = self.fake.asked
        self.assertEqual((q["id"], q["kind"], q["auto_after"]), ("Q1", "decide", 180.0))    # 기본은 켜져 있고 3분이다
        q1 = self.b["questions"]["Q1"]
        self.assertEqual((q1["answer"], q1["auto"]), ("YYYY-MM-DD 하나만 받는다", True))
        self.assertEqual((self.recs[0]["answered"], self.recs[0]["auto_answered"]), (["Q1"], ["Q1"]))

    def test_1_logged_apart_from_a_human_answer(self):
        [auto] = self.sup("auto_answer")
        self.assertEqual((auto["qid"], auto["after_s"]), ("Q1", 180.0))
        self.assertEqual(self.sup("answer"), [])                # 사람 답으로 적히지 않았다
        [again] = self.sup("reprompt")
        self.assertIn("Q1 사람 답이 없어 추천을 그대로 적었다", again["fixed"])
        self.assertTrue(next(e for e in self.log if e["ev"] == "answer")["auto"])

    def test_2_next_brief_says_no_human_saw_it(self):
        first, second = self.briefs(task="T1", role="build")
        self.assertNotIn("answers", first)
        self.assertEqual(second["answers"], [{"id": "Q1", "q": "날짜 형식은 YYYY-MM-DD 하나만 받나?",
                                              "a": "YYYY-MM-DD 하나만 받는다", "auto": B.AUTO_NOTE}])

    def test_3_finish_report_lists_it(self):
        self.assertEqual(self.result["auto_answers"], [{"id": "Q1", "task": "T1", "round": 1,
                                                        "text": "날짜 형식은 YYYY-MM-DD 하나만 받나?",
                                                        "answer": "YYYY-MM-DD 하나만 받는다"}])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            S._finish(self.result, self.root)
        self.assertIn("[사람이 보지 않은 답] 사람 답이 없어 추천을 그대로 적은 질문 1개", out.getvalue())
        self.assertIn("Q1 · T1 r1: 날짜 형식은 YYYY-MM-DD 하나만 받나?", out.getvalue())


class AutoAnswerLimit(Away):
    """같은 일이 같은 회차에 추천을 두 번 자동으로 받고도 또 물으면, 세 번째 질문부터는 사람 답을 기다린다."""
    script = asks({"question": "형식은 하나만 받나?", "recommend": "하나만 받는다"},
                  {"question": "빈 줄은 건너뛰나?", "recommend": "건너뛴다"},
                  {"question": "앞뒤 빈칸은 떼나?", "recommend": "뗀다"})
    human = {"Q3": "떼지 않는다"}

    def test_third_question_waits_for_the_human(self):
        self.assert_clean_finish()
        self.assertEqual([(q["id"], q.get("auto_after"), q["autos"]) for q in self.fake.asked],
                         [("Q1", 180.0, 0), ("Q2", 180.0, 1), ("Q3", None, 2)])
        qs = self.b["questions"]
        self.assertEqual([qs[i].get("auto", False) for i in ("Q1", "Q2", "Q3")], [True, True, False])
        self.assertEqual(qs["Q3"]["answer"], "떼지 않는다")
        [hold] = self.sup("auto_hold")
        self.assertEqual((hold["qid"], hold["task"], hold["autos"]), ("Q3", "T1", 2))
        self.assertTrue(any("Q3는 사람 답을 기다린다" in line for line in self.said))
        self.assertEqual([a["id"] for a in self.result["auto_answers"]], ["Q1", "Q2"])


class HandsWait(Away):
    """사람이 직접 해야 끝나는 일은 추천(할 일)이 있어도 시간을 재지 않는다. 사람이 없으면 감독이 멈춘다."""
    script = asks({"kind": "hands", "question": "옛 파일을 직접 지워 주시겠습니까?", "recommend": "rm -r old/"})

    def test_supervisor_stops_instead_of_answering(self):
        [q] = self.fake.asked
        self.assertEqual((q["kind"], q.get("auto_after")), ("hands", None))
        self.assertEqual((self.result["end"], self.result["why"]), ("give_up", "사람 답을 받지 못했다"))
        self.assertIsNone(self.b["questions"]["Q1"]["answer"])
        self.assertEqual((self.sup("auto_answer"), self.result["auto_answers"]), ([], []))


class AutoAnswerOff(Away):
    """--auto-after 0: 추천이 있는 '정할 것' 질문도 사람 답을 기다린다."""
    script = asks({"question": "형식은 하나만 받나?", "recommend": "하나만 받는다"})
    settings = {"auto_after_s": 0}

    def test_every_question_waits(self):
        [q] = self.fake.asked
        self.assertNotIn("auto_after", q)
        self.assertEqual(self.result["end"], "give_up")
        self.assertIsNone(self.b["questions"]["Q1"]["answer"])


class AutoWait(unittest.TestCase):
    """어느 질문에서 시간을 재나: 추천이 있는 decide 질문뿐이다."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "board"
        B.init_board(self.root, SPEC)
        self.said: list[str] = []

    def tearDown(self):
        self._tmp.cleanup()

    def wait(self, q, **settings):
        sup = S.Supervisor(self.root, None, None, S.Settings(**settings), say=self.said.append)
        return sup._auto_wait({"id": "Q1", "task": "T1", **q}, {"k": 1})

    def test_only_decide_with_a_recommendation_is_timed(self):
        ok = {"kind": "decide", "recommend": "하나만 받는다"}
        self.assertEqual(self.wait(ok), 180.0)
        self.assertEqual(self.wait(ok, auto_after_s=45), 45)
        self.assertEqual(self.wait(ok, auto_after_s=0), 0.0)
        for q in ({"kind": "hands", "recommend": "rm -r old/"}, {"kind": "decide", "recommend": ""},
                  {"kind": "", "recommend": "하나만 받는다"}, {"recommend": "하나만 받는다"}):
            self.assertEqual(self.wait(q), 0.0, q)
        self.assertEqual(self.said, [])
        self.assertEqual(self.wait({**ok, "autos": 1}), 180.0)
        self.assertEqual(self.wait({**ok, "autos": 2}), 0.0)                    # 한도(auto_max 2)
        self.assertIn("Q1는 사람 답을 기다린다", self.said[-1])
        self.assertEqual(self.wait({**ok, "autos": 2}, auto_max=3), 180.0)


class AskTerminal(unittest.TestCase):
    """터미널 질문: 추천 답이 있으면 질문 아래에 보이고 엔터로 받는다. 없으면 빈 답은 다시 묻는다."""
    Q = {"id": "Q1", "task": "T1", "roles": ["build"], "text": "형식은 하나인가?", "why": "accept에 없다"}

    def ask(self, q, typed, key=..., terminal=True):
        """typed의 줄을 차례로 친 것처럼 묻는다. 돌려주는 값: 받은 답, 보인 답> 줄들, 터미널에 찍힌 글.
        key는 시간을 재는 동안 일어난 일이다(wait_key가 돌려줄 값). 주지 않으면 시간을 재면 안 되는 질문이다."""
        lines, prompts, out = iter(typed), [], io.StringIO()
        self.waited: list[float] = []

        def fake_input(prompt=""):
            prompts.append(prompt)
            try:
                return next(lines)
            except StopIteration:
                raise EOFError from None

        async def fake_wait_key(timeout):
            self.waited.append(timeout)
            if key is ...:
                raise AssertionError("이 질문에서는 시간을 재지 않는다")
            return key

        with mock.patch("builtins.input", fake_input), mock.patch.object(S, "wait_key", fake_wait_key), \
                mock.patch.object(S, "on_terminal", lambda: terminal), contextlib.redirect_stdout(out):
            got = asyncio.run(S.ask_terminal(q))
        return got, prompts, out.getvalue()

    def test_enter_takes_the_recommendation(self):
        q = {**self.Q, "recommend": "하나만 받는다"}
        got, prompts, out = self.ask(q, [""])
        self.assertEqual(got, "하나만 받는다")
        self.assertIn("AI 추천: 하나만 받는다", out)
        self.assertIn("엔터 = 추천대로", prompts[0])
        self.assertEqual(self.ask(q, ["  둘 다 받는다 "])[0], "둘 다 받는다")     # 친 답이 추천보다 먼저다

    def test_without_a_recommendation_an_empty_answer_asks_again(self):
        for q in (self.Q, {**self.Q, "recommend": ""}):
            got, prompts, out = self.ask(q, ["", "하나"])
            self.assertEqual((got, len(prompts)), ("하나", 2))
            self.assertNotIn("추천", out + prompts[0])
        self.assertIsNone(self.ask(self.Q, [])[0])                               # 입력이 닫혔다

    def test_hands_question_is_not_passed_by_enter(self):
        """사람이 직접 해야 끝나는 일: 추천 칸은 '사람이 할 일'로 보이고, 엔터만으로는 넘어가지 않는다. 시간도 재지 않는다."""
        q = {**self.Q, "kind": "hands", "text": "옛 파일을 직접 지워 주시겠습니까?", "recommend": "rm -r old/",
             "auto_after": 180.0}
        got, prompts, out = self.ask(q, ["", "지웠다"])
        self.assertEqual((got, prompts), ("지웠다", ["  답> ", "  답> "]))
        self.assertIn("사람이 직접 해야 하는 일", out)
        self.assertIn("사람이 할 일: rm -r old/", out)
        self.assertNotIn("추천", out)
        self.assertEqual(self.waited, [])

    def test_nobody_typing_takes_the_recommendation_as_auto(self):
        """시간을 재는 질문: 그동안 아무것도 치지 않으면 AUTO(감독이 추천을 그대로 적는다). 줄은 읽지 않는다."""
        q = {**self.Q, "kind": "decide", "recommend": "하나만 받는다", "auto_after": 180.0}
        got, prompts, out = self.ask(q, [], key=None)
        self.assertIs(got, S.AUTO)
        self.assertEqual((prompts, self.waited), ([], [180.0]))
        self.assertIn("3분 동안 아무것도 치지 않으면 추천대로 적는다", out)
        self.assertIn("  답(엔터 = 추천대로)> ", out)
        self.assertIn("3분 동안 답이 없어 추천대로 적는다", out)

    def test_typing_stops_the_clock(self):
        """치기 시작하면 더 재지 않고 줄이 끝날 때까지 기다린다. 사람이 친 답과 엔터는 사람 답이다(AUTO가 아니다)."""
        q = {**self.Q, "kind": "decide", "recommend": "하나만 받는다", "auto_after": 90.0}
        got, prompts, out = self.ask(q, ["둘 다 받는다"], key="")          # 친 글자는 터미널에 남아 input이 읽는다
        self.assertEqual((got, prompts, self.waited), ("둘 다 받는다", [""], [90.0]))
        self.assertIn("90초 동안 아무것도 치지 않으면", out)
        self.assertEqual(self.ask(q, ["다 받는다"], key="둘 ")[0], "둘 다 받는다")   # 기다리는 동안 읽은 앞부분을 잇는다
        got, prompts, out = self.ask(q, [], key="둘 다 받는다\n")           # 줄이 이미 끝났다
        self.assertEqual((got, prompts), ("둘 다 받는다", []))
        got, prompts, out = self.ask(q, [], key="\n")                      # 엔터 = 사람이 추천을 받았다
        self.assertEqual((got, prompts), ("하나만 받는다", []))
        self.assertIn("추천대로 적는다", out)
        self.assertEqual(self.ask(q, [""], key="")[0], "하나만 받는다")
        self.assertIsNone(self.ask(q, [], key="")[0])                       # 치다가 입력이 닫혔다

    def test_no_clock_without_a_recommendation(self):
        got, prompts, out = self.ask({**self.Q, "kind": "decide", "auto_after": 180.0}, ["", "하나"])
        self.assertEqual((got, len(prompts), self.waited), ("하나", 2, []))
        self.assertNotIn("아무것도 치지 않으면", out)

    def test_keys_typed_while_waiting_become_text(self):
        self.assertEqual(S._typed("안녕 abc".encode()), "안녕 abc")
        self.assertEqual(S._typed(b"ab\x7fc"), "ac")                            # 지우기
        self.assertEqual(S._typed(b"\x1b[A\x1b[1;5Cx\x04"), "x")                # 화살표 · Ctrl 글자는 뺀다
        self.assertEqual(S._typed("첫 줄\n미리 친 줄\n".encode()), "첫 줄\n")     # 첫 줄바꿈까지만
        self.assertEqual(S._typed(b"\n"), "\n")

    def test_not_a_terminal_reads_as_before(self):
        """터미널이 아니면(파이프 · 시험 · 닫힌 입력) 시간을 재지 않고 전처럼 줄을 읽는다. 입력이 닫히면 None이다."""
        q = {**self.Q, "kind": "decide", "recommend": "하나만 받는다", "auto_after": 180.0}
        got, prompts, out = self.ask(q, [""], terminal=False)
        self.assertEqual((got, prompts, self.waited), ("하나만 받는다", ["  답(엔터 = 추천대로)> "], []))
        self.assertNotIn("아무것도 치지 않으면", out)
        self.assertIsNone(self.ask(q, [], terminal=False)[0])
        with mock.patch.object(sys, "stdin", io.StringIO("")):
            self.assertFalse(S.on_terminal())
            self.assertEqual(asyncio.run(S.wait_key(60)), "")

    @unittest.skipIf(sys.platform == "win32", "pty는 POSIX에만 있다")
    def test_lines_typed_before_the_question_are_dropped(self):
        """감독이 도는 동안 터미널에 친 줄(엔터 포함)은 다음 질문의 답이 되지 않는다."""
        import pty
        import select
        master, slave = pty.openpty()
        try:
            os.write(master, "\n이어가\n".encode())
            self.assertTrue(select.select([slave], [], [], 2.0)[0])         # 터미널 입력에 쌓여 있다
            with open(slave, closefd=False) as tty_in, mock.patch.object(sys, "stdin", tty_in):
                S.drop_typed_ahead()
            self.assertFalse(select.select([slave], [], [], 0.2)[0])        # 버렸다
        finally:
            os.close(master)
            os.close(slave)


@unittest.skipIf(sys.platform == "win32", "pty는 POSIX에만 있다")
class WaitKey(unittest.TestCase):
    """치기 시작하는 것을 기다린다(pty로 본다). 기다리는 동안 바꾼 터미널 설정은 나갈 때 되돌린다."""

    def setUp(self):
        import pty
        self.master, self.slave = pty.openpty()
        self.tty = open(self.slave, closefd=False)
        patch = mock.patch.object(sys, "stdin", self.tty)
        patch.start()
        self.addCleanup(patch.stop)
        self.before = self.mode()

    def tearDown(self):
        self.tty.close()
        os.close(self.master)
        os.close(self.slave)

    def mode(self):
        import termios
        attrs = termios.tcgetattr(self.slave)
        attrs[3] &= ~getattr(termios, "PENDIN", 0)      # 줄 편집으로 돌아올 때 커널이 켜 두는 표시는 뺀다
        return attrs

    def wait(self, timeout=5.0, typed=None, after=0.3):
        """typed를 after초 뒤에 친 것처럼 넣고 기다린다. 돌려주는 값: _wait_key의 값, 그동안 찍힌 글."""
        out = io.StringIO()
        timer = threading.Timer(after, os.write, (self.master, typed)) if typed is not None else None
        if timer:
            timer.start()
        try:
            with contextlib.redirect_stdout(out):
                got = S._wait_key(timeout, threading.Event())
        finally:
            if timer:
                timer.join()
        return got, out.getvalue()

    def line(self):
        import select
        self.assertTrue(select.select([self.slave], [], [], 2.0)[0])
        return os.read(self.slave, 4096).decode()

    def test_nothing_typed_runs_out(self):
        started = time.monotonic()
        self.assertEqual(self.wait(timeout=0.5), (None, ""))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(self.mode(), self.before)

    def test_a_cut_wait_puts_the_terminal_back(self):
        """기다리다 끊겨도(Ctrl-C · 감독이 멈춤) 실이 곧 끝나고 터미널 설정이 되돌아온다."""
        async def cut():
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(S.wait_key(60), 0.4)

        started = time.monotonic()
        asyncio.run(cut())
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(self.mode(), self.before)

    @unittest.skipUnless(S.REINPUT, "읽지 않은 글자를 커널이 줄 편집 안으로 다시 넣는 터미널(macOS · BSD)에서만 본다")
    def test_first_key_stays_in_the_line(self):
        """치기 시작한 글자는 읽지 않고 둔다. 이어서 친 글과 한 줄이 되고, 지우기도 된다."""
        self.assertEqual(self.wait(typed="안".encode()), ("", ""))
        self.assertEqual(self.mode(), self.before)
        os.write(self.master, "b\x7f녕\n".encode())
        self.assertEqual(self.line(), "안녕\n")

    def test_first_keys_are_read_where_the_kernel_does_not_put_them_back(self):
        """그 밖의 터미널(Linux): 기다리는 동안 친 앞부분을 읽어 돌려주고, 꺼 둔 echo 대신 찍는다."""
        with mock.patch.object(S, "REINPUT", False):
            self.assertEqual(self.wait(typed="둘 ".encode()), ("둘 ", "둘 "))
            self.assertEqual(self.mode(), self.before)
            got, out = self.wait(typed="한 줄\n미리 친 줄\n".encode())
        self.assertEqual((got, out), ("한 줄\n", "한 줄\n"))
        self.assertEqual(self.mode(), self.before)


class Vanish(Story):
    """서브에이전트가 제출 없이 끝남: 메인은 wait에서 턴을 끝내고, 감독이 그 단위를 풀어 다시 보내게 한다."""
    script = "vanish"

    def test_released_and_redone(self):
        self.assert_clean_finish()
        [gone] = [x for x in self.fake.world.trace if x["ev"] == "vanish"]
        self.assertEqual((gone["task"], gone["role"]), ("T1", "review-2"))
        [rel] = [e for e in self.log if e["ev"] == "release"]
        self.assertEqual((rel["task"], rel["role"]), ("T1", "review-2"))
        self.assertIn("제출 없이", rel["why"])
        [again] = self.sup("reprompt")
        self.assertEqual(again["action"], "wait")
        first, second = self.briefs(task="T1", role="review-2")
        self.assertNotIn("released", first)
        self.assertIn("제출 없이", second["released"][0])


class Background(Story):
    """백그라운드 서브에이전트(SDK 기본): 감독은 돌고 있는 단위를 풀지도, 다시 보내지도 않고 다음 턴을 기다린다."""
    script = "background"

    def test_waits_for_background_reports(self):
        self.assert_clean_finish()
        [rec] = self.recs
        self.assertIn(None, rec["prompts"])
        self.assertNotIn(S.REPROMPT, rec["prompts"])
        self.assertEqual([e for e in self.log if e["ev"] == "release"], [])
        self.assertGreaterEqual(len(self.sup("wait_background")), 1)


class SupervisorFunctions(unittest.TestCase):
    """board.py 감독용 함수(peek · release_claims · close_session · note). MCP 툴이 아니다."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "board"
        B.init_board(self.root, SPEC)

    def tearDown(self):
        self._tmp.cleanup()

    def ok(self, res):
        self.assertTrue(res["ok"], res)
        return res

    def test_peek_writes_nothing_and_opens_no_session(self):
        self.ok(B.session_handoff(self.root, "S1 닫음"))
        path = self.root / B.BOARD_NAME
        before = path.read_bytes()
        look = B.peek(self.root)
        self.assertEqual((look["session"], look["closed"], look["next"]["action"]), (1, True, "dispatch"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(B.next_action(self.root)["action"], "dispatch")    # 툴 호출은 새 세션을 연다
        self.assertEqual(B.load(self.root)["session"], {"no": 2, "closed": False})

    def test_release_build_without_handoff_goes_open(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        res = self.ok(B.release_claims(self.root, "세션이 handoff 없이 끝남"))
        self.assertEqual(res["released"], ["T1/build"])
        b = B.load(self.root)
        self.assertEqual((b["claims"], b["tasks"]["T1"]["status"]), ({}, "todo"))
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["brief"]["released"], ["S1: 세션이 handoff 없이 끝남"])
        self.assertNotIn("resume", got["brief"])

    def test_release_resumed_build_goes_back_to_paused(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        self.ok(B.submit_handoff(self.root, "T1", "paused", "테스트 끝 → 다음: 구현"))
        self.ok(B.get_task(self.root, "T1", "build"))           # 이어서 하다가
        self.ok(B.release_claims(self.root, "서브에이전트가 제출 없이 끝남"))     # 제출 없이 끝났다
        self.assertEqual(B.next_action(self.root)["units"],
                         [{"task_id": "T1", "role": "build", "round": 1, "resume": True}])
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["brief"]["resume"]["line"], "테스트 끝 → 다음: 구현")
        self.assertEqual(got["brief"]["released"], ["S1: 서브에이전트가 제출 없이 끝남"])

    def test_release_review_goes_open_and_only_that_role_sees_it(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        self.ok(B.submit_handoff(self.root, "T1", "done", "끝"))
        self.ok(B.get_task(self.root, "T1", "review-1"))
        self.ok(B.release_claims(self.root, "서브에이전트가 제출 없이 끝남"))
        units = B.load(self.root)["tasks"]["T1"]["rounds"][-1]["units"]
        self.assertEqual(units["review-1"], "open")
        self.assertIn("released", self.ok(B.get_task(self.root, "T1", "review-1"))["brief"])
        self.assertNotIn("released", self.ok(B.get_task(self.root, "T1", "review-2"))["brief"])

    def test_close_session(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        res = B.close_session(self.root, "감독: S1이 죽음")
        self.assertFalse(res["ok"])
        self.assertIn("잡힌 단위", res["error"])
        self.ok(B.release_claims(self.root, "세션이 handoff 없이 끝남"))
        self.ok(B.close_session(self.root, "감독: S1이 죽음"))
        self.assertIn("이미 닫힌", B.close_session(self.root, "또")["error"])
        [s1] = B.load(self.root)["sessions"]
        self.assertEqual((s1["no"], s1["by"]), (1, "sup"))
        view = self.ok(B.board(self.root))          # 표시가 꺼져 있으니 다음 호출이 S2를 연다
        self.assertEqual((view["session"], view["last_session_handoff"]), (2, "S1: 감독: S1이 죽음"))

    def test_note_appends_to_log_only(self):
        path = self.root / B.BOARD_NAME
        before = path.read_bytes()
        B.note(self.root, "drain_on", percent=61.0)
        row = B.read_log(self.root)[-1]
        self.assertEqual((row["ev"], row["act"], row["s"], row["percent"]), ("sup", "drain_on", 1, 61.0))
        self.assertEqual(path.read_bytes(), before)


class EightTools(unittest.TestCase):
    """칠판 MCP 서버의 툴은 8개 그대로다. 감독용 함수는 툴로 나가지 않는다."""

    def test_server_lists_eight_tools(self):
        async def names(root):
            params = StdioServerParameters(command=sys.executable,
                                           args=[str(HERE / "board_server.py"), "--board", str(root)])
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return {t.name for t in (await session.list_tools()).tools}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "board"
            B.init_board(root, SPEC)
            self.assertEqual(asyncio.run(names(root)), TOOLS)


if __name__ == "__main__":
    unittest.main()
