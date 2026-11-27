"""대시보드 시험 — 칠판을 읽기만 하는지, 페이지와 /state를 내는지 본다.

python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import board as B  # noqa: E402
import dashboard as D  # noqa: E402

TWO = {"tasks": [{"id": "A", "title": "일 A", "goal": "a"},
                 {"id": "B", "title": "일 B", "goal": "b", "depends_on": ["A"]}]}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "board"
        B.init_board(self.root, TWO)

    def tearDown(self):
        self._tmp.cleanup()


class State(Base):
    def test_state_shows_the_board_without_changing_it(self):
        self.assertTrue(B.get_task(self.root, "A", "build")["ok"])
        self.assertTrue(B.bind_agent(self.root, "a1", "A", "build")["ok"])
        self.assertTrue(B.raise_question(self.root, "A", "build", "값을 무엇으로 할까?", "Seed에 없다", "10으로 한다")["ok"])
        files = {p.name: p.read_bytes() for p in self.root.iterdir()}
        s = D.state(self.root)
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, files)
        self.assertTrue(s["ok"])
        self.assertEqual([(t["id"], t["status"], t["waiting"]) for t in s["tasks"]],
                         [("A", "asked", []), ("B", "todo", ["A"])])
        self.assertEqual([(q["id"], q["answer"], q["recommend"]) for q in s["questions"]], [("Q1", None, "10으로 한다")])
        self.assertEqual(s["next"]["action"], "ask_human")
        self.assertNotIn("bind", {e["ev"] for e in s["events"]})

    def test_state_carries_the_question_kind_and_the_auto_mark(self):
        """질문 종류와 '감독이 추천을 그대로 적음' 표시가 화면까지 간다."""
        self.assertTrue(B.get_task(self.root, "A", "build")["ok"])
        self.assertTrue(B.raise_question(self.root, "A", "build", "값을 무엇으로 할까?", "", "10으로 한다", "decide")["ok"])
        self.assertTrue(B.answer(self.root, "Q1", "10으로 한다", auto=True)["ok"])
        self.assertTrue(B.get_task(self.root, "A", "build")["ok"])
        self.assertTrue(B.raise_question(self.root, "A", "build", "옛 파일을 지워 주시겠습니까?", "", "rm -r old/", "hands")["ok"])
        qs = D.state(self.root)["questions"]
        self.assertEqual([(q["id"], q["kind"], q.get("auto", False)) for q in qs],
                         [("Q1", "decide", True), ("Q2", "hands", False)])
        for words in ("사람이 보지 않은 답", "사람이 직접 할 일", "추천을 자동으로 적음"):
            self.assertIn(words, D.PAGE)

    def test_limit_wait_shows_until_the_resume_note(self):
        B.note(self.root, "limit_wait", kind="five_hour", until="11-10 11:13")
        self.assertEqual(D.state(self.root)["limit"]["until"], "11-10 11:13")
        B.note(self.root, "limit_resume", kind="five_hour")
        self.assertIsNone(D.state(self.root)["limit"])

    def test_missing_board_is_not_ok(self):
        self.assertFalse(D.state(Path(self._tmp.name) / "없음")["ok"])


class Server(Base):
    def test_page_state_and_unknown_path(self):
        server = D.make_server(self.root, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            with urllib.request.urlopen(base + "/") as res:
                self.assertIn("칠판 현황", res.read().decode("utf-8"))
            with urllib.request.urlopen(base + "/state") as res:
                s = json.loads(res.read().decode("utf-8"))
            self.assertTrue(s["ok"])
            self.assertEqual(len(s["tasks"]), 2)
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(base + "/board.json")
            self.assertEqual(err.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
