"""칠판 규칙 시험 — MCP 없이 board.py 함수를 바로 부른다.

python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import board as B  # noqa: E402

SPEC = json.loads((HERE / "fake_tasks.json").read_text(encoding="utf-8"))
TWO_FREE = {"tasks": [{"id": "A", "goal": "a"}, {"id": "B", "goal": "b"}]}     # 서로 기대지 않는 일 둘


class Base(unittest.TestCase):
    spec = SPEC

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "board"
        B.init_board(self.root, self.spec)

    def tearDown(self):
        self._tmp.cleanup()

    def ok(self, res):
        self.assertTrue(res["ok"], res)
        return res

    def refused(self, res, part):
        self.assertFalse(res["ok"], res)
        self.assertIn(part, res["error"])
        return res

    def build(self, tid="T1", status="done", line=None):
        self.ok(B.get_task(self.root, tid, "build"))
        return self.ok(B.submit_handoff(self.root, tid, status, line or f"{tid} build {status}"))

    def review(self, tid, role, verdict="pass", reasons=None):
        self.ok(B.get_task(self.root, tid, role))
        return self.ok(B.submit_verdict(self.root, tid, role, verdict, f"{tid} {role} {verdict}", reasons))

    def status(self, tid):
        return B.load(self.root)["tasks"][tid]["status"]


class DoneOnlyByBoard(Base):
    """일의 done은 칠판이 review 3개를 합쳐서만 만든다."""

    def test_build_done_is_not_task_done(self):
        self.assertEqual(self.build()["task_status"], "reviewing")

    def test_done_needs_all_reviews_pass(self):
        self.build()
        self.review("T1", "review-1")
        self.review("T1", "review-2")
        self.assertEqual(self.status("T1"), "reviewing")
        res = self.review("T1", "review-3")
        self.assertEqual((res["merged"], self.status("T1")), ("pass → done", "done"))

    def test_one_rework_opens_next_round(self):
        self.build()
        self.review("T1", "review-1")
        self.review("T1", "review-2", "rework", ["X가 없다"])
        self.assertEqual(self.review("T1", "review-3")["merged"], "rework → r2")
        t1 = B.load(self.root)["tasks"]["T1"]
        self.assertEqual((t1["status"], len(t1["rounds"])), ("todo", 2))

    def test_agent_values_cannot_make_done(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        for bad in ("완료", "pass", "DONE", "reviewing"):
            self.refused(B.submit_handoff(self.root, "T1", bad, "끝"), "status")
        self.ok(B.submit_handoff(self.root, "T1", "done", "끝"))
        self.ok(B.get_task(self.root, "T1", "review-1"))
        for bad in ("done", "완료", "ask"):
            self.refused(B.submit_verdict(self.root, "T1", "review-1", bad, "끝"), "verdict")
        self.assertEqual(self.status("T1"), "reviewing")

    def test_hand_written_done_stops_the_board(self):
        """board.json에 손으로 done을 적어 넣으면 칠판이 쓰지 않고 멈춘다."""
        b = B.load(self.root)
        b["tasks"]["T1"]["status"] = "done"
        (self.root / B.BOARD_NAME).write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            B.next_action(self.root)


class Claims(Base):
    def test_submit_needs_claim(self):
        self.refused(B.submit_handoff(self.root, "T1", "done", "끝"), "get_task")
        self.build()
        self.refused(B.submit_verdict(self.root, "T1", "review-1", "pass", "끝"), "get_task")

    def test_no_double_claim(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        res = self.refused(B.get_task(self.root, "T1", "build"), "이미")
        self.assertTrue(res["stop"])
        self.assertNotIn("\n", res["report"])

    def test_review_waits_for_build_and_depends_on(self):
        self.refused(B.get_task(self.root, "T1", "review-1"), "build handoff")
        self.refused(B.get_task(self.root, "T2", "build"), "T1")

    def test_unknown(self):
        self.refused(B.get_task(self.root, "T9", "build"), "T9")
        self.refused(B.get_task(self.root, "T1", "review-9"), "role")


class ParallelBuilds(Base):
    spec = TWO_FREE

    def test_one_build_at_a_time(self):
        self.ok(B.get_task(self.root, "A", "build"))
        self.refused(B.get_task(self.root, "B", "build"), "build 수")
        self.assertEqual(B.next_action(self.root)["action"], "wait")

    def test_paused_build_goes_first(self):
        """build 자리가 하나면 새 일(B)보다 멈춘 일(A)을 먼저 잇는다."""
        self.build("A", "paused", "반 끝 → 다음: 나머지")
        self.assertEqual(B.next_action(self.root)["units"],
                         [{"task_id": "A", "role": "build", "round": 1, "resume": True}])


class OneLine(Base):
    def test_handoff_lines(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        self.refused(B.submit_handoff(self.root, "T1", "done", "첫 줄\n둘째 줄"), "한 줄")
        self.refused(B.submit_handoff(self.root, "T1", "done", "   "), "비어")
        self.refused(B.submit_handoff(self.root, "T1", "done", "가" * 201), "200자")
        self.refused(B.submit_handoff(self.root, "T1", "paused", "반쯤 함"), "다음:")
        self.ok(B.submit_handoff(self.root, "T1", "paused", "테스트 끝 → 다음: 구현"))

    def test_rework_reasons_and_question_mark(self):
        self.build()
        self.ok(B.get_task(self.root, "T1", "review-1"))
        self.refused(B.submit_verdict(self.root, "T1", "review-1", "rework", "고쳐라"), "reasons")
        self.refused(B.submit_verdict(self.root, "T1", "review-1", "rework", "고쳐라", ["a\nb"]), "한 줄")
        self.refused(B.raise_question(self.root, "T1", "review-1", "기준은 KST로 한다"), "물음표")
        self.ok(B.raise_question(self.root, "T1", "review-1", "기준 시간대는 KST인가?"))

    def test_session_handoff_line(self):
        self.refused(B.session_handoff(self.root, "a\nb"), "한 줄")


class Drain(Base):
    def test_drain_then_new_session(self):
        """교대: 새 단위는 거절 → 하던 단위는 마침 → 세션 handoff → stop → 표시를 끄면 새 세션."""
        self.ok(B.get_task(self.root, "T1", "build"))           # 교대 전에 잡은 단위
        B.set_drain(self.root, True, "시험")
        act = B.next_action(self.root)
        self.assertEqual((act["action"], act["working"], act["drain"]), ("wait", ["T1/build"], True))
        self.assertIn("하던 단위만", act["drain_msg"])
        self.refused(B.session_handoff(self.root, "S1 끝"), "실행 중")
        res = self.ok(B.submit_handoff(self.root, "T1", "paused", "테스트 끝 → 다음: 구현"))
        self.assertTrue(res["drain"])
        res = self.refused(B.get_task(self.root, "T1", "build"), "교대")
        self.assertTrue(res["stop"])
        self.assertEqual(B.next_action(self.root)["action"], "session_handoff")
        self.ok(B.session_handoff(self.root, "교대 — T1 paused"))
        self.assertEqual(B.next_action(self.root)["action"], "stop")
        self.refused(B.session_handoff(self.root, "또"), "닫힌")
        B.set_drain(self.root, False)
        view = self.ok(B.board(self.root))
        self.assertEqual((view["session"], view["last_session_handoff"]), (2, "S1: 교대 — T1 paused"))
        act = B.next_action(self.root)
        self.assertEqual(act["units"], [{"task_id": "T1", "role": "build", "round": 1, "resume": True}])
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["brief"]["resume"], {"line": "테스트 끝 → 다음: 구현", "session": 1})


class Questions(Base):
    def test_question_answer_brief(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        q = "형식은 YYYY-MM-DD 하나인가?"
        self.assertEqual(self.ok(B.raise_question(self.root, "T1", "build", q, "accept에 없다"))["question_id"], "Q1")
        self.assertEqual(self.status("T1"), "asked")
        self.refused(B.get_task(self.root, "T1", "build"), "Q1")
        act = B.next_action(self.root)
        self.assertEqual((act["action"], act["questions"][0]["id"]), ("ask_human", "Q1"))
        self.ok(B.answer(self.root, "Q1", "하나만 받는다"))
        self.refused(B.answer(self.root, "Q1", "또"), "이미")
        self.refused(B.answer(self.root, "Q9", "x"), "Q9")
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["brief"]["answers"], [{"id": "Q1", "q": q, "a": "하나만 받는다"}])

    def test_same_question_shares_id(self):
        self.build()
        self.ok(B.get_task(self.root, "T1", "review-1"))
        self.ok(B.get_task(self.root, "T1", "review-3"))
        q1 = self.ok(B.raise_question(self.root, "T1", "review-1", "시간대는 KST인가?"))
        q2 = self.ok(B.raise_question(self.root, "T1", "review-3", "시간대는 KST인가?", "", "KST로 한다"))
        self.assertEqual(q1["question_id"], q2["question_id"])
        self.assertEqual(B.peek(self.root)["questions"][0]["recommend"], "KST로 한다")   # 먼저 물은 쪽에 추천이 없으면 채운다
        self.ok(B.answer(self.root, q1["question_id"], "KST"))
        units = B.load(self.root)["tasks"]["T1"]["rounds"][-1]["units"]
        self.assertEqual((units["review-1"], units["review-3"]), ("open", "open"))

    def test_recommend_goes_with_the_question(self):
        """묻는 에이전트의 추천 답: 열린 질문과 함께 나가고, 답이 추천과 다를 때만 다음 지시서에 실린다."""
        self.ok(B.get_task(self.root, "T1", "build"))
        q = "형식은 YYYY-MM-DD 하나인가?"
        self.refused(B.raise_question(self.root, "T1", "build", q, "", "하나만\n받는다"), "한 줄")
        self.refused(B.raise_question(self.root, "T1", "build", q, "", "하나만 받을까?"), "recommend")
        self.ok(B.raise_question(self.root, "T1", "build", q, "accept에 없다", "하나만 받는다"))
        self.assertEqual(B.next_action(self.root)["questions"][0]["recommend"], "하나만 받는다")
        self.assertEqual(B.peek(self.root)["questions"][0]["recommend"], "하나만 받는다")
        self.ok(B.answer(self.root, "Q1", "추천대로 하되 빈 글자는 None"))
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["brief"]["answers"], [{"id": "Q1", "q": q, "a": "추천대로 하되 빈 글자는 None",
                                                    "recommend": "하나만 받는다"}])
        self.ok(B.raise_question(self.root, "T1", "build", "빈 줄은 건너뛰나?", "", "건너뛴다"))
        self.ok(B.answer(self.root, "Q2", "건너뛴다"))                    # 엔터로 받은 답은 추천과 같다
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["brief"]["answers"][1], {"id": "Q2", "q": "빈 줄은 건너뛰나?", "a": "건너뛴다"})

    def test_board_written_before_recommend_still_reads(self):
        """recommend 칸이 생기기 전에 쓴 칠판(질문에 그 칸이 없다)도 그대로 읽고 잇는다."""
        self.ok(B.get_task(self.root, "T1", "build"))
        self.ok(B.raise_question(self.root, "T1", "build", "형식은 하나인가?"))
        b = B.load(self.root)
        self.assertEqual(b["questions"]["Q1"]["recommend"], "")
        del b["questions"]["Q1"]["recommend"]
        B._write(self.root, b)
        self.assertEqual(B.peek(self.root)["questions"][0]["recommend"], "")
        self.ok(B.answer(self.root, "Q1", "하나"))
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["brief"]["answers"], [{"id": "Q1", "q": "형식은 하나인가?", "a": "하나"}])

    def test_kind_goes_with_the_question(self):
        """질문 종류: decide(정해 달라) · hands(사람이 직접 해 달라). 열린 질문과 함께 나가고, 모르는 종류는 거절한다."""
        self.ok(B.get_task(self.root, "T1", "build"))
        q = "형식은 YYYY-MM-DD 하나인가?"
        self.refused(B.raise_question(self.root, "T1", "build", q, "", "하나만 받는다", "choose"), "kind")
        self.ok(B.raise_question(self.root, "T1", "build", q, "", "하나만 받는다", "decide"))
        self.assertEqual(B.next_action(self.root)["questions"][0]["kind"], "decide")
        self.assertEqual(B.peek(self.root)["questions"][0]["kind"], "decide")
        self.assertEqual(B.load(self.root)["questions"]["Q1"]["kind"], "decide")

    def test_hands_wins_when_two_roles_ask_the_same(self):
        self.build()
        self.ok(B.get_task(self.root, "T1", "review-1"))
        self.ok(B.get_task(self.root, "T1", "review-3"))
        q = "화면을 눈으로 확인해 주시겠습니까?"
        self.ok(B.raise_question(self.root, "T1", "review-1", q, "", "", "decide"))
        self.ok(B.raise_question(self.root, "T1", "review-3", q, "", "", "hands"))
        self.assertEqual(B.peek(self.root)["questions"][0]["kind"], "hands")

    def test_auto_answer_only_for_decide_with_a_recommendation(self):
        """감독이 추천을 그대로 적는 답(auto): 추천이 있는 decide 질문만 되고 추천 그대로만 적힌다. 표시가 지시서까지 간다."""
        self.ok(B.get_task(self.root, "T1", "build"))
        q = "형식은 YYYY-MM-DD 하나인가?"
        self.ok(B.raise_question(self.root, "T1", "build", q, "", "하나만 받는다", "decide"))
        self.assertEqual(B.peek(self.root)["questions"][0]["autos"], 0)
        self.refused(B.answer(self.root, "Q1", "둘 다 받는다", auto=True), "추천 답")
        res = self.ok(B.answer(self.root, "Q1", "하나만 받는다", auto=True))
        self.assertIn("추천을 자동으로 적음", res["report"])
        q1 = B.load(self.root)["questions"]["Q1"]
        self.assertEqual((q1["answer"], q1["auto"]), ("하나만 받는다", True))
        self.assertTrue([e for e in B.read_log(self.root) if e["ev"] == "answer"][-1]["auto"])
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["brief"]["answers"], [{"id": "Q1", "q": q, "a": "하나만 받는다", "auto": B.AUTO_NOTE}])
        # 사람이 직접 해야 하는 일 · 추천이 없는 질문 · 종류가 없는 질문은 자동으로 적히지 않는다
        for kind, rec in (("hands", "rm -r old/"), ("decide", ""), ("", "건너뛴다")):
            asked = self.ok(B.raise_question(self.root, "T1", "build", f"[{kind}|{rec}] 이대로 되나?", "", rec, kind))
            qid = asked["question_id"]
            self.refused(B.answer(self.root, qid, rec or "아무 답", auto=True), "auto")
            self.assertEqual(B.peek(self.root)["questions"][0]["autos"], 1)      # 이 회차에 자동으로 적은 것은 Q1 하나다
            self.ok(B.answer(self.root, qid, "사람 답"))
            self.assertNotIn("auto", B.load(self.root)["questions"][qid])
            self.assertNotIn("auto", self.ok(B.get_task(self.root, "T1", "build"))["brief"]["answers"][-1])

    def test_board_written_before_kind_still_reads(self):
        """kind 칸이 생기기 전에 쓴 칠판(질문에 그 칸이 없다)도 그대로 읽는다. 종류가 없는 질문은 자동으로 적히지 않는다."""
        self.ok(B.get_task(self.root, "T1", "build"))
        self.ok(B.raise_question(self.root, "T1", "build", "형식은 하나인가?", "", "하나만 받는다"))
        b = B.load(self.root)
        self.assertEqual(b["questions"]["Q1"]["kind"], "")
        del b["questions"]["Q1"]["kind"]
        B._write(self.root, b)
        look = B.peek(self.root)["questions"][0]
        self.assertEqual((look["kind"], look["autos"]), ("", 0))
        self.refused(B.answer(self.root, "Q1", "하나만 받는다", auto=True), "auto")
        self.ok(B.answer(self.root, "Q1", "하나만 받는다"))

    def test_paused_build_stays_paused_after_answer(self):
        self.build(status="paused", line="테스트 끝 → 다음: 구현")
        self.ok(B.get_task(self.root, "T1", "build"))
        self.ok(B.raise_question(self.root, "T1", "build", "구현은 표준 라이브러리만 쓰나?"))
        self.ok(B.answer(self.root, "Q1", "그렇다"))
        self.assertEqual(B.next_action(self.root)["units"][0].get("resume"), True)


class RoundLimit(Base):
    def test_after_max_rounds_ask_human(self):
        """3회차까지 rework면 4회차는 사람 답을 기다린다. 혼자 계속 돌지 않는다."""
        for rnd in (1, 2, 3):
            self.build()
            self.review("T1", "review-1", "rework", [f"r{rnd} 이유"])
            self.review("T1", "review-2")
            res = self.review("T1", "review-3")
        self.assertIn("사람에게 Q1", res["merged"])
        self.assertEqual(self.status("T1"), "asked")
        q = B.load(self.root)["questions"]["Q1"]
        self.assertEqual((q["by"], q["roles"], q["round"]), ("board", ["build"], 4))
        self.assertTrue(q["text"].endswith("?"))
        self.assertEqual(B.next_action(self.root)["action"], "ask_human")
        self.assertEqual((q["kind"], q["recommend"]), ("decide", ""))       # 추천이 없어 감독이 대신 답할 수 없다
        self.refused(B.answer(self.root, "Q1", "아무 답", auto=True), "auto")
        self.ok(B.answer(self.root, "Q1", "r1 이유는 빼고 나머지만 본다"))
        got = self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(got["round"], 4)
        self.assertEqual([x["round"] for x in got["brief"]["rework"]], [1, 2, 3])
        self.assertEqual(got["brief"]["answers"][0]["a"], "r1 이유는 빼고 나머지만 본다")


class Pure(Base):
    def test_next_action_same_answer_no_write(self):
        path = self.root / B.BOARD_NAME
        before = path.read_bytes()
        first, second = B.next_action(self.root), B.next_action(self.root)
        self.assertEqual(first, second)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(first["units"], [{"task_id": "T1", "role": "build", "round": 1}])


class Lock(Base):
    def test_other_process_waits(self):
        """다른 프로세스가 잠금을 쥐고 있으면 칠판 호출은 기다린다."""
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import board as B; from pathlib import Path\n"
                "with B._locked(Path(sys.argv[2])):\n    print('locked', flush=True); time.sleep(1.0)\n")
        proc = subprocess.Popen([sys.executable, "-c", code, str(HERE), str(self.root)],
                                stdout=subprocess.PIPE, text=True)
        self.assertEqual(proc.stdout.readline().strip(), "locked")
        start = time.monotonic()
        B.next_action(self.root)
        self.assertGreater(time.monotonic() - start, 0.7)
        proc.wait(timeout=10)
        proc.stdout.close()


class AddTasks(Base):
    """[감독] 일 목록에 새로 넣은 일만 칠판에 더한다. 있던 일과 그 기록은 그대로다."""
    spec = {"tasks": [{"id": "A", "goal": "a"}]}
    more = {"tasks": [{"id": "A", "goal": "바뀐 a"}, {"id": "C", "goal": "c", "depends_on": ["A"]},
                      {"id": "D", "goal": "d", "depends_on": ["C"]}]}

    def test_adds_only_new_tasks_after_done_ones(self):
        self.build("A")
        for rv in B.DEFAULT_CONFIG["reviewers"]:
            self.review("A", rv)
        self.assertEqual(self.ok(B.add_tasks(self.root, self.more))["added"], ["C", "D"])
        b = B.load(self.root)
        self.assertEqual((b["tasks"]["A"]["goal"], b["tasks"]["A"]["status"]), ("a", "done"))     # 있던 일은 그대로
        self.assertEqual([self.status(t) for t in "CD"], ["todo", "todo"])
        self.assertEqual(B.next_action(self.root)["units"], [{"task_id": "C", "role": "build", "round": 1}])
        self.assertEqual(self.ok(B.add_tasks(self.root, self.more))["added"], [])      # 다시 불러도 늘지 않는다
        self.assertEqual([e["tasks"] for e in B.read_log(self.root) if e["ev"] == "add"], [["C", "D"]])

    def test_unknown_dependency_or_cycle_is_refused_and_changes_nothing(self):
        before = B.load(self.root)["tasks"]
        self.refused(B.add_tasks(self.root, {"tasks": [{"id": "C", "goal": "c", "depends_on": ["Z"]}]}),
                     "depends_on에 없는 일")
        self.refused(B.add_tasks(self.root, {"tasks": [{"id": "C", "goal": "c", "depends_on": ["D"]},
                                                        {"id": "D", "goal": "d", "depends_on": ["C"]}]}),
                     "depends_on이 돈다")
        self.assertEqual(B.load(self.root)["tasks"], before)


if __name__ == "__main__":
    unittest.main()
