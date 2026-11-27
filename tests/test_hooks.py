"""훅 시험(3단계) — 훅 판단 함수(hooks.py)에 가짜 훅 입력을 넣고, 가짜 세션으로 감독을 끝까지 돌린다.

가짜 훅 입력은 진짜 SDK 훅 연결 확인(sdk_session.py --hooks)에서 본 모양을 따른다. 서브에이전트 안에서 불린 툴 훅에는
agent_id · agent_type이 실리고(메인에서는 없다), MCP 툴의 tool_response는 칠판 응답 JSON 글이다.

python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import board as B  # noqa: E402
import fake_session as F  # noqa: E402
import hooks as H  # noqa: E402
import supervisor as S  # noqa: E402
from sdk_session import SdkMainSession  # noqa: E402

SPEC = json.loads((HERE / "fake_tasks.json").read_text(encoding="utf-8"))
ONE = {"config": {"reviewers": ["review-1"]}, "tasks": [{"id": "A", "goal": "a"}]}    # 일 하나, review 하나
GET_TASK = H.BOARD_TOOL + "get_task"


def sub_input(event: str, agent: str, **fields) -> dict:
    """서브에이전트 안에서 불린 훅 입력."""
    return {"session_id": "s1", "transcript_path": "/t/s1.jsonl", "cwd": str(HERE), "permission_mode": "dontAsk",
            "agent_id": agent, "agent_type": "general-purpose", "hook_event_name": event, **fields}


def main_input(event: str, **fields) -> dict:
    """메인에서 불린 훅 입력(agent_id 없음)."""
    return {"session_id": "s1", "transcript_path": "/t/s1.jsonl", "cwd": str(HERE), "permission_mode": "dontAsk",
            "hook_event_name": event, **fields}


def as_text(res: dict) -> str:
    """MCP 툴의 tool_response: 칠판 응답 JSON 글(진짜 SDK에서 본 모양)."""
    return json.dumps(res, ensure_ascii=False, separators=(",", ":"))


class HookRules(unittest.TestCase):
    """훅 판단 함수에 가짜 훅 입력을 바로 넣는다."""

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

    def claim(self, agent, task="T1", role="build"):
        """서브에이전트가 get_task를 부른다: 칠판 툴 → PostToolUse 훅."""
        res = B.get_task(self.root, task, role)
        out = H.post_tool_use(self.root, sub_input("PostToolUse", agent, tool_name=GET_TASK,
                                                   tool_input={"task_id": task, "role": role}, tool_response=as_text(res)))
        self.assertEqual(out, {})
        return res

    def pre(self, agent, tool):
        inp = sub_input("PreToolUse", agent, tool_name=tool, tool_input={}) if agent else \
            main_input("PreToolUse", tool_name=tool, tool_input={})
        return H.decision(H.pre_tool_use(self.root, inp))

    def post(self, agent, tool="Bash"):
        inp = sub_input("PostToolUse", agent, tool_name=tool, tool_input={}, tool_response={"stdout": ""}) if agent else \
            main_input("PostToolUse", tool_name=tool, tool_input={}, tool_response={"stdout": ""})
        return H.post_tool_use(self.root, inp)

    def sub_stop(self, agent, active=False):
        return H.subagent_stop(self.root, sub_input("SubagentStop", agent, stop_hook_active=active,
                                                    agent_transcript_path="/t/a.jsonl", last_assistant_message="끝"))

    def main_stop(self, background=()):
        tasks = [{"id": x, "type": "subagent", "status": "running", "description": x} for x in background]
        return H.stop(self.root, main_input("Stop", stop_hook_active=False, background_tasks=tasks, session_crons=[]))

    def hook_rows(self, hook):
        return [e for e in B.read_log(self.root) if e["ev"] == "hook" and e["hook"] == hook]

    # PostToolUse: 묶기 --------------------------------------------------------------

    def test_get_task_binds_agent_to_its_unit(self):
        self.ok(self.claim("A"))
        self.assertEqual(B.load(self.root)["claims"]["T1/build"]["agent"], "A")
        self.assertEqual(B.agent_units(self.root, "A"), ["T1/build"])
        [bind] = [e for e in B.read_log(self.root) if e["ev"] == "bind"]
        self.assertEqual((bind["unit"], bind["agent"]), ("T1/build", "A"))

    def test_refused_get_task_binds_nothing(self):
        self.assertFalse(self.claim("R", "T1", "review-1")["ok"])          # build handoff 전 review
        self.assertEqual(B.load(self.root)["claims"], {})
        self.assertEqual(B.agent_units(self.root, "R"), [])

    def test_refused_agent_cannot_take_an_unbound_claim(self):
        """A가 잡았지만 A의 PostToolUse보다 거절된 B의 PostToolUse가 먼저 돈다: 묶기는 get_task 응답의 ok만 본다."""
        got_a = B.get_task(self.root, "T1", "build")
        got_b = B.get_task(self.root, "T1", "build")
        self.assertFalse(got_b["ok"])
        for agent, res in (("B", got_b), ("A", got_a)):
            H.post_tool_use(self.root, sub_input("PostToolUse", agent, tool_name=GET_TASK,
                                                 tool_input={"task_id": "T1", "role": "build"}, tool_response=as_text(res)))
        self.assertEqual(B.load(self.root)["claims"]["T1/build"]["agent"], "A")
        self.assertEqual((B.agent_units(self.root, "A"), B.agent_units(self.root, "B")), (["T1/build"], []))

    def test_main_thread_get_task_binds_nothing(self):
        res = B.get_task(self.root, "T1", "build")
        H.post_tool_use(self.root, main_input("PostToolUse", tool_name=GET_TASK, tool_input={"task_id": "T1", "role": "build"},
                                              tool_response=as_text(res)))
        self.assertNotIn("agent", B.load(self.root)["claims"]["T1/build"])

    def test_bind_needs_a_claim_and_one_owner(self):
        self.assertIn("잡힌 단위가 아니다", B.bind_agent(self.root, "A", "T1", "build")["error"])
        self.ok(self.claim("A"))
        self.assertIn("다른 서브에이전트", B.bind_agent(self.root, "B", "T1", "build")["error"])
        self.assertEqual(B.agent_units(self.root, "B"), [])

    def test_release_drops_the_binding(self):
        self.ok(self.claim("A"))
        self.ok(B.release_claims(self.root, "서브에이전트가 제출 없이 끝남"))
        self.assertEqual(B.agent_units(self.root, "A"), [])
        self.assertEqual(self.sub_stop("A"), {})
        [rel] = [e for e in B.read_log(self.root) if e["ev"] == "release"]
        self.assertEqual(rel["agent"], "A")

    # PostToolUse: 교대 알림 ----------------------------------------------------------

    def test_drain_reminder_goes_to_the_unit_holder_on_work_tools(self):
        self.ok(self.claim("A"))
        self.assertEqual(self.post("A"), {})                                # 교대 중이 아니면 붙이지 않는다
        B.set_drain(self.root, True, "context 61%")
        note = self.post("A", "Edit")["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(note.startswith(H.DRAIN_HEAD))
        self.assertIn("handoff 한 줄(다음: …)", note)
        self.assertIn("T1/build", note)
        self.assertIn("paused", note)
        self.assertEqual(self.post("A", H.BOARD_TOOL + "board"), {})       # 칠판 툴 응답에는 drain이 이미 실린다
        self.assertEqual(self.post(None), {})                               # 메인
        self.assertEqual(self.post("C"), {})                                # 단위를 잡지 않은 서브에이전트
        [row] = self.hook_rows("PostToolUse")
        self.assertEqual((row["act"], row["agent"], row["units"], row["tool"]), ("remind", "A", ["T1/build"], "Edit"))

    def test_review_reminder_says_finish_the_verdict(self):
        self.ok(self.claim("A"))
        self.ok(B.submit_handoff(self.root, "T1", "done", "T1 build 끝"))
        self.ok(self.claim("R", "T1", "review-1"))
        B.set_drain(self.root, True, "context 61%")
        note = self.post("R")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("T1/review-1", note)
        self.assertIn("submit_verdict", note)
        self.assertNotIn("paused", note)

    # PreToolUse: 단위 없는 서브에이전트의 일 툴 -----------------------------------------

    def test_work_tools_need_a_unit(self):
        self.assertEqual(self.pre("A", "Edit"), "deny")                     # 아직 get_task 전
        self.assertIsNone(self.pre("A", GET_TASK))                          # 칠판 툴은 보지 않는다
        self.assertIsNone(self.pre(None, "Bash"))                           # 메인은 보지 않는다
        self.ok(self.claim("A"))
        self.assertIsNone(self.pre("A", "Edit"))
        B.set_drain(self.root, True, "context 61%")
        self.assertIsNone(self.pre("A", "Edit"))                            # 교대 중에도 하던 단위는 끝낸다
        self.ok(B.submit_handoff(self.root, "T1", "paused", "T1 1/3 끝 → 다음: 2/3"))
        self.assertEqual(self.pre("A", "Edit"), "deny")                     # 이미 제출함
        [row, *_] = self.hook_rows("PreToolUse")
        self.assertEqual((row["act"], row["agent"], row["tool"]), ("deny", "A", "Edit"))

    def test_refused_agent_cannot_work(self):
        B.set_drain(self.root, True, "context 61%")
        res = self.claim("R")
        self.assertFalse(res["ok"])
        self.assertTrue(res["stop"])
        out = H.pre_tool_use(self.root, sub_input("PreToolUse", "R", tool_name="Read", tool_input={"file_path": "a.py"}))
        spec = out["hookSpecificOutput"]
        self.assertEqual(spec["permissionDecision"], "deny")
        self.assertIn("report 한 줄만", spec["permissionDecisionReason"])

    # SubagentStop: 제출 전에는 못 멈춘다 -----------------------------------------------

    def test_stop_is_blocked_until_handoff(self):
        self.ok(self.claim("A"))
        out = self.sub_stop("A")
        self.assertEqual(out["decision"], "block")
        self.assertIn("T1/build", out["reason"])
        self.assertIn("submit_handoff", out["reason"])
        self.assertEqual(self.sub_stop("A", active=True)["decision"], "block")     # 이어서 막을 때도 막는다(한도는 CLI가 센다)
        self.ok(B.submit_handoff(self.root, "T1", "done", "T1 build 끝"))
        self.assertEqual(self.sub_stop("A"), {})
        self.assertEqual([r["again"] if "again" in r else False for r in self.hook_rows("SubagentStop")], [False, True])

    def test_verdict_and_question_count_as_submission(self):
        self.ok(self.claim("A"))
        self.ok(B.submit_handoff(self.root, "T1", "done", "T1 build 끝"))
        self.ok(self.claim("R", "T1", "review-1"))
        self.assertIn("submit_verdict", self.sub_stop("R")["reason"])
        self.ok(B.submit_verdict(self.root, "T1", "review-1", "pass", "확인"))
        self.assertEqual(self.sub_stop("R"), {})
        self.ok(self.claim("Q", "T1", "review-2"))
        self.ok(B.raise_question(self.root, "T1", "review-2", "경계값은 포함하나?"))
        self.assertEqual(self.sub_stop("Q"), {})

    def test_agents_without_a_unit_may_stop(self):
        self.assertFalse(self.claim("R", "T1", "review-1")["ok"])
        self.assertEqual(self.sub_stop("R"), {})                            # get_task에서 거절됨
        inner = sub_input("SubagentStop", "x1", agent_type="", stop_hook_active=False, agent_transcript_path="")
        self.assertEqual(H.subagent_stop(self.root, inner), {})            # Claude Code 내부 에이전트

    def test_parallel_agents_are_kept_apart(self):
        """review 둘이 같이 돈다: 막기 · 거절 · 알림이 agent_id로 갈린다."""
        self.ok(self.claim("A"))
        self.ok(B.submit_handoff(self.root, "T1", "done", "T1 build 끝"))
        self.ok(self.claim("R1", "T1", "review-1"))
        self.ok(self.claim("R2", "T1", "review-2"))
        B.set_drain(self.root, True, "context 61%")
        self.ok(B.submit_verdict(self.root, "T1", "review-1", "pass", "확인"))
        self.assertEqual(self.sub_stop("R1"), {})
        self.assertIn("T1/review-2", self.sub_stop("R2")["reason"])
        self.assertNotIn("T1/review-1", self.sub_stop("R2")["reason"])
        self.assertEqual((self.pre("R1", "Read"), self.pre("R2", "Read")), ("deny", None))
        self.assertEqual(self.post("R1"), {})
        self.assertIn("T1/review-2", self.post("R2")["hookSpecificOutput"]["additionalContext"])

    # Stop: 메인이 일찍 멈추기 ------------------------------------------------------

    def test_main_stop_blocked_while_dispatch_or_session_handoff_is_left(self):
        out = self.main_stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn("dispatch", out["reason"])
        self.assertIn("T1/build", out["reason"])
        self.assertEqual(self.main_stop(background=["a1 T1/build"]), {})   # 백그라운드로 돌면 놓아준다
        B.set_drain(self.root, True, "context 61%")
        out = self.main_stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn("session_handoff", out["reason"])
        self.ok(B.session_handoff(self.root, "교대 — 새 세션은 board부터"))
        self.assertEqual(self.main_stop(), {})                              # stop: 교대 마침
        self.assertEqual([r["action"] for r in self.hook_rows("Stop")], ["dispatch", "session_handoff"])

    def test_main_stop_let_go_on_wait_and_ask_human(self):
        self.ok(B.get_task(self.root, "T1", "build"))
        self.assertEqual(B.peek(self.root)["next"]["action"], "wait")
        self.assertEqual(self.main_stop(), {})                              # 잡힌 단위는 감독이 턴 끝에서 맡는다
        self.ok(B.raise_question(self.root, "T1", "build", "날짜 형식은 하나만 받나?"))
        self.assertEqual(B.peek(self.root)["next"]["action"], "ask_human")
        self.assertEqual(self.main_stop(), {})                              # 감독이 사람에게 묻는다

    def test_main_stop_let_go_on_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "board"
            B.init_board(root, ONE)
            self.ok(B.get_task(root, "A", "build"))
            self.ok(B.submit_handoff(root, "A", "done", "끝"))
            self.ok(B.get_task(root, "A", "review-1"))
            self.ok(B.submit_verdict(root, "A", "review-1", "pass", "확인"))
            self.assertEqual(B.peek(root)["next"]["action"], "finish")
            self.assertEqual(H.stop(root, main_input("Stop", stop_hook_active=False, background_tasks=[])), {})

    # 모양 · SDK 콜백 --------------------------------------------------------------

    def test_tool_result_reads_every_shape(self):
        real = ('{"ok":true,"session":1,"drain":false,"last_session_handoff":null,"tasks":["T1 done r1"],'
                '"working":[],"questions":[],"done":"1/1"}')                # 진짜 SDK에서 본 board 툴의 tool_response
        self.assertEqual(H.tool_result(real)["done"], "1/1")
        got = {"ok": True, "task_id": "T1"}
        for shape in (got, as_text(got), [{"type": "text", "text": as_text(got)}],
                      {"content": [{"type": "text", "text": as_text(got)}]}, {"structuredContent": got}):
            self.assertEqual(H.tool_result(shape), got, shape)
        for bad in ("not json", None, 3, [], {"x": 1}):
            self.assertIsNone(H.tool_result(bad), bad)

    def test_sdk_hooks_call_the_same_rules(self):
        seen = []
        hooks = H.sdk_hooks(self.root, record=lambda inp, out: seen.append((inp["hook_event_name"], H.decision(out))))
        self.assertEqual(set(hooks), {"PreToolUse", "PostToolUse", "SubagentStop", "Stop"})
        [matcher] = hooks["PreToolUse"]
        self.assertIsNone(matcher.matcher)                                  # 모든 툴
        out = asyncio.run(matcher.hooks[0](sub_input("PreToolUse", "A", tool_name="Edit", tool_input={}),
                                           "toolu_1", {"signal": None}))
        self.assertEqual(H.decision(out), "deny")
        self.assertEqual(seen, [("PreToolUse", "deny")])
        self.assertEqual(set(SdkMainSession(self.root).options().hooks), set(hooks))
        self.assertIsNone(SdkMainSession(self.root, hooks=False).options().hooks)


# 흐름: 가짜 세션으로 감독을 끝까지 돌린다 ---------------------------------------------

def variant(name: str, main: dict | None = None, agents: dict | None = None, **top) -> dict:
    """fake_sessions.json 대본 하나를 고친 사본."""
    script = copy.deepcopy(F.load_script(name))
    script.setdefault("main", {}).update(main or {})
    script.setdefault("agents", {}).update(agents or {})
    script.update(top)
    return script


class Run(unittest.TestCase):
    """대본 하나로 감독을 한 번 끝까지 돌리고, 메서드마다 한 가지씩 본다."""
    script: str | dict = ""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "board"
        cls.fake = F.FakeRun.start(cls.root, cls.script)
        sup = S.Supervisor(cls.root, cls.fake.open, cls.fake.answer, S.Settings(), say=lambda line: None)
        cls.result = asyncio.run(sup.run())
        cls.recs = cls.result["sessions"]
        cls.b, cls.log = B.load(cls.root), B.read_log(cls.root)
        cls.trace = cls.fake.world.trace

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def hook_rows(self, hook, act=None):
        return [e for e in self.log if e["ev"] == "hook" and e["hook"] == hook and act in (None, e["act"])]

    def sup(self, act):
        return [e for e in self.log if e["ev"] == "sup" and e["act"] == act]

    def at(self, pred):
        return next(i for i, e in enumerate(self.log) if pred(e))

    def traced(self, ev, **match):
        return [x for x in self.trace if x["ev"] == ev and all(x.get(k) == v for k, v in match.items())]

    def units(self, task):
        return [(x["unit"], x["session"]) for x in self.traced("unit", task=task)]

    def assert_finish(self):
        self.assertEqual(self.result["end"], "finish", self.result["why"])
        self.assertEqual([t["status"] for t in self.b["tasks"].values()], ["done"] * 3)
        self.assertEqual(self.b["claims"], {})
        self.assertEqual(B._problems(self.b), [])


class RotationByHooks(Run):
    """2단계 교대 시험을 훅만으로: 가짜 build는 drain.flag를 보지 않고 PostToolUse 알림으로만 멈춘다.
    훅 넷을 모두 켠다(메인 Stop 훅 포함). 교대 뒤에 떠서 거절된 T2/review-3은 일 툴을 써 본다(stray)."""
    script = variant("rotation", main={"stop_hook": True}, agents={"stray": ["T2/review-3"]})

    def test_0_same_rotation_as_step_2(self):
        self.assert_finish()
        self.assertEqual([r["end"] for r in self.recs], ["rotate", "finish"])
        paused, done = self.b["tasks"]["T3"]["rounds"][0]["handoffs"]
        self.assertEqual((paused["status"], paused["s"], done["status"], done["s"]), ("paused", 1, "done", 2))
        self.assertIn("다음: 2/3", paused["line"])
        self.assertEqual(self.units("T3"), [(1, 1), (2, 2), (3, 2)])
        [late] = self.traced("refused")
        self.assertEqual((late["task"], late["role"]), ("T2", "review-3"))

    def test_1_build_paused_on_the_hook_reminder(self):
        drain_at = self.at(lambda e: e["ev"] == "sup" and e["act"] == "drain_on")
        remind_at = self.at(lambda e: e["ev"] == "hook" and e.get("units") == ["T3/build"])
        paused_at = self.at(lambda e: e["ev"] == "handoff" and e.get("status") == "paused")
        self.assertLess(drain_at, remind_at)
        self.assertLess(remind_at, paused_at)
        [bind] = [e for e in self.log if e["ev"] == "bind" and e["unit"] == "T3/build" and e["s"] == 1]
        self.assertEqual(self.log[remind_at]["agent"], bind["agent"])
        [told] = self.traced("told", task="T3", role="build")
        self.assertEqual(told["agent"], bind["agent"])
        # 알림은 교대 표시가 켜진 S1 안에서만, 단위를 잡은 서브에이전트에게만 갔다
        reminds = [i for i, e in enumerate(self.log) if e["ev"] == "hook" and e["act"] == "remind"]
        self.assertTrue(all(i > drain_at and self.log[i]["s"] == 1 for i in reminds))
        self.assertNotIn(("T2", "review-3"), {(x["task"], x["role"]) for x in self.traced("told")})

    def test_2_every_claim_is_bound_to_one_agent(self):
        claims = sorted((e["s"], f"{e['task']}/{e['role']}") for e in self.log if e["ev"] == "claim")
        binds = sorted((e["s"], e["unit"]) for e in self.log if e["ev"] == "bind")
        self.assertEqual(claims, binds)
        agents = [e["agent"] for e in self.log if e["ev"] == "bind"]
        self.assertEqual(len(set(agents)), len(agents))                     # 에이전트 하나 = 단위 하나

    def test_3_refused_agent_was_denied_work_tools(self):
        [denied] = self.traced("denied")
        self.assertEqual((denied["task"], denied["role"], denied["tool"]), ("T2", "review-3", "Read"))
        [row] = self.hook_rows("PreToolUse", "deny")
        self.assertEqual((row["agent"], row["s"]), (denied["agent"], 1))

    def test_4_nobody_was_kept_from_stopping(self):
        self.assertEqual(self.hook_rows("SubagentStop"), [])                # 모두 제출한 뒤에 멈췄다
        self.assertEqual([s.stop_blocks for s in self.fake.sessions], [[], []])     # 메인은 stop · finish에서 멈췄다
        self.assertEqual(self.sup("reprompt"), [])
        self.assertEqual([e for e in self.log if e["ev"] == "release"], [])


class RotationWithoutHooks(Run):
    """훅을 끄면 같은 교대 대본에서 T3 build가 멈추지 않는다. 단위 사이의 교대 확인은 훅 알림뿐이다."""
    script = variant("rotation", hooks=False)

    def test_build_runs_through_without_the_reminder(self):
        self.assert_finish()
        self.assertEqual(len(self.sup("drain_on")), 1)                      # 교대 표시는 켜졌다
        [done] = self.b["tasks"]["T3"]["rounds"][0]["handoffs"]
        self.assertEqual((done["status"], done["s"]), ("done", 1))
        self.assertEqual(self.units("T3"), [(1, 1), (2, 1), (3, 1)])
        self.assertEqual([e for e in self.log if e["ev"] in ("hook", "bind")], [])


class StopHookEarlyEnd(Run):
    """메인 Stop 훅: 메인이 dispatch를 남기고 턴을 끝내려 하면 막는다 → 메인이 이어서 하고 한 턴에 끝난다."""
    script = "stop_hook"

    def test_main_kept_going_in_one_turn(self):
        self.assert_finish()
        [rec] = self.recs
        self.assertEqual(rec["prompts"], [S.FIRST_PROMPT])                  # 감독은 다시 보내지 않았다
        self.assertEqual(self.sup("reprompt"), [])
        [row] = self.hook_rows("Stop", "block")
        self.assertEqual(row["action"], "dispatch")
        [session] = self.fake.sessions
        [reason] = session.stop_blocks
        self.assertIn("T2/build", reason)
        self.assertEqual(session.forced, 0)


class StopHookCap(Run):
    """메인이 Stop 훅을 듣지 않으면: 8번 이어 간 뒤의 막기는 CLI처럼 무시되고 턴이 끝난다.
    그때 감독의 다시 보내기가 안전망이다(빈 턴 3번이면 사람에게 넘긴다)."""
    script = {"agents": {"units": ["구현"]},
              "main": {"early_end": [{"after_calls": 0}], "stop_hook": True, "stubborn": True}}

    def test_cap_then_supervisor_reprompts(self):
        self.assertEqual(self.result["end"], "give_up")
        [rec] = self.recs
        self.assertEqual(rec["prompts"], [S.FIRST_PROMPT, S.REPROMPT, S.REPROMPT])
        [session] = self.fake.sessions
        self.assertEqual(session.forced, 3)
        self.assertEqual(len(session.stop_blocks), 3 * (H.STOP_BLOCK_CAP + 1))
        self.assertEqual(len(self.hook_rows("Stop", "block")), 3 * (H.STOP_BLOCK_CAP + 1))


class ForgetfulAgent(Run):
    """SubagentStop 훅: 판정을 제출하지 않고 멈추려던 T1/review-2를 막는다 → 그 이유대로 제출하고 멈춘다."""
    script = "forget"

    def test_blocked_once_then_submitted(self):
        self.assert_finish()
        [rec] = self.recs
        self.assertEqual(rec["prompts"], [S.FIRST_PROMPT])
        [blocked] = self.traced("stop_blocked")
        self.assertEqual((blocked["task"], blocked["role"]), ("T1", "review-2"))
        self.assertIn("submit_verdict", blocked["reason"])
        [row] = self.hook_rows("SubagentStop", "block")
        self.assertEqual((row["agent"], row["units"]), (blocked["agent"], ["T1/review-2"]))
        row_at = self.at(lambda e: e["ev"] == "hook" and e["hook"] == "SubagentStop")
        verdict_at = self.at(lambda e: e["ev"] == "verdict" and e["task"] == "T1" and e["role"] == "review-2")
        self.assertLess(row_at, verdict_at)                                 # 막힌 뒤에 제출했다
        self.assertEqual(self.b["tasks"]["T1"]["rounds"][0]["verdicts"]["review-2"]["s"], 1)
        self.assertEqual([e for e in self.log if e["ev"] == "release"], [])  # 감독이 풀 단위가 없었다


class VanishUnderCap(Run):
    """제출 없이 끝남(vanish)은 이제 훅도 넘긴 경우다: SubagentStop을 듣지 않으면 8번 이어 간 뒤 CLI가 끝내고,
    감독이 턴 끝에서 그 단위를 푼다(안전망)."""
    script = "vanish"

    def test_cap_then_supervisor_releases(self):
        self.assert_finish()
        blocks = self.traced("stop_blocked", task="T1", role="review-2")
        self.assertEqual(len(blocks), H.STOP_BLOCK_CAP + 1)
        [forced] = self.traced("stop_forced")
        self.assertEqual(len(self.hook_rows("SubagentStop", "block")), H.STOP_BLOCK_CAP + 1)
        [rel] = [e for e in self.log if e["ev"] == "release"]
        self.assertEqual((rel["task"], rel["role"], rel["agent"]), ("T1", "review-2", forced["agent"]))
        [again] = self.sup("reprompt")
        self.assertEqual(again["action"], "wait")


if __name__ == "__main__":
    unittest.main()
