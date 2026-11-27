"""4단계 준비 시험 — 프로젝트에 붙이기(relay.py · --project), 역할 나누기(hooks.role_split), 시간 한도(감독이 턴 끊기).

진짜 Claude는 부르지 않는다. 프로젝트 · relay 폴더는 임시 폴더에 만들고, 흐름은 가짜 세션(fake_session.py)으로 감독을 끝까지 돌린다.

python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import board as B  # noqa: E402
import fake_session as F  # noqa: E402
import hooks as H  # noqa: E402
import relay as R  # noqa: E402
import supervisor as S  # noqa: E402
from main_session import SessionDied  # noqa: E402
from sdk_session import PROJECT_RULES, SdkMainSession  # noqa: E402

TASKS = {"config": {"reviewers": ["review-1"]},
         "tasks": [{"id": "A", "title": "첫 일", "goal": "a를 만든다", "accept": ["a"], "refs": ["docs/a.md"]},
                   {"id": "B", "title": "둘째 일", "goal": "b를 만든다", "depends_on": ["A"]}]}
CONFIG = {"setting_sources": ["project"], "skills": ["skill-a"],
          "allow": ["Edit(/src/**)", "Bash(bin/test *)"],
          "roles": {"build": {"tools": ["Read", "Edit", "Write", "Bash"], "skills": ["skill-a"], "max_turns": 50},
                    "review": {"tools": ["Read", "Grep"], "max_turns": 20}},
          "models": {"build": "sonnet", "review": "sonnet"}, "effort": {"main": "max", "build": "medium"}}
ROLES = {"build": {"tools": ["Read", "Edit", "Bash"], "skills": ["skill-a"]}, "review": {"tools": ["Read", "Grep"]}}


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def make_project(tmp: Path, *, config: dict | None = CONFIG, tasks: dict | None = TASKS, agents: bool = True) -> R.Relay:
    """임시 프로젝트와 그 옆 relay 폴더. 프로젝트에는 .claude/settings.json과 스킬 하나, refs 파일을 둔다."""
    project = tmp / "proj"
    write(project / ".claude" / "settings.json", "{}")
    write(project / ".claude" / "skills" / "skill-a" / "SKILL.md", "---\nname: skill-a\n---\n")
    write(project / "docs" / "a.md", "a")
    rel = R.locate(project)
    if tasks is not None:
        write(rel.tasks, json.dumps(tasks, ensure_ascii=False))
    if config is not None:
        write(rel.config, json.dumps(config, ensure_ascii=False))
    if agents:
        write(rel.agent_file("build"), "# 프로젝트 build 규칙\n- 단위 셋")
        write(rel.agent_file("review"), "# 프로젝트 review 규칙\n- 확인 목록")
    return rel


class RelayPlan(unittest.TestCase):
    """relay 폴더를 읽고 점검한다. 세션은 열지 않는다."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_relay_sits_next_to_the_project(self):
        rel = R.locate(self.tmp / "proj")
        self.assertEqual(rel.root, (self.tmp / "proj-relay").resolve())
        self.assertEqual((rel.board, rel.tasks, rel.config),
                         (rel.root / "board", rel.root / "tasks.json", rel.root / "relay.json"))
        self.assertEqual(R.locate(self.tmp / "proj", self.tmp / "elsewhere").root, (self.tmp / "elsewhere").resolve())

    def test_complete_relay_passes(self):
        p = R.plan(make_project(self.tmp))
        self.assertEqual(p.problems, [])
        self.assertEqual(p.warnings, [])
        for role in R.ROLES:                                    # 지시문 = 칠판 규칙 + 프로젝트 규칙
            common = (R.COMMON / f"{role}.md").read_text(encoding="utf-8").strip()
            self.assertTrue(p.prompts[role].startswith(common))
            self.assertIn(f"# 프로젝트 {role} 규칙", p.prompts[role])
            self.assertEqual(p.sizes[role][0], len(common))
        self.assertIn("get_task", p.prompts["build"])
        self.assertIn("submit_verdict", p.prompts["review"])

    def test_relay_inside_the_project_is_refused(self):
        rel = make_project(self.tmp)
        inside = R.locate(rel.project, rel.project / "relay")
        write(inside.tasks, json.dumps(TASKS))
        self.assertTrue(any("겹친다" in x for x in R.plan(inside).problems))

    def test_bad_settings_are_problems(self):
        bad = {"setting_sources": [], "skills": ["skill-a", "nope"], "effort": {"build": "maximum"},
               "roles": {"build": {"tools": ["Edit(./src/**)", "mcp__board__get_task"]}, "judge": {"tools": ["Read"]}}}
        cyclic = {"tasks": [{"id": "A", "goal": "a", "depends_on": ["B"]}, {"id": "B", "goal": "b", "depends_on": ["A"]}]}
        problems = " / ".join(R.plan(make_project(self.tmp, config=bad, tasks=cyclic)).problems)
        for want in ("일 목록이 칠판 규칙에 맞지 않는다", "depends_on이 돈다", "모르는 역할이 있다: judge", "effort.build가 잘못됐다",
                     "툴 이름만 쓴다", "칠판 툴·Agent를 넣지 않는다", "setting_sources에 project", "스킬이 없다"):
            self.assertIn(want, problems)

    def test_missing_pieces_are_problems_or_warnings(self):
        rel = make_project(self.tmp, tasks=None, config={"setting_sources": []}, agents=False)
        p = R.plan(rel)
        self.assertTrue(any("일 목록이 없다" in x for x in p.problems))
        warnings = " / ".join(p.warnings)
        for want in ("프로젝트 쪽이 없다", "allow가 없어", "setting_sources에 project가 없다"):
            self.assertIn(want, warnings)
        write(rel.tasks, json.dumps({"tasks": [{"id": "A", "goal": "a", "refs": ["docs/없는.md"]}]}))
        self.assertTrue(any("refs가 프로젝트에 없다: docs/없는.md" in x for x in R.plan(rel).warnings))
        for bad in ("[]", "{\"tasks\": [\"A\"]}", "not json"):                 # 모양이 틀린 일 목록도 문제로 잡는다
            write(rel.tasks, bad)
            self.assertTrue(any("일 목록이 칠판 규칙에 맞지 않는다" in x for x in R.plan(rel).problems), bad)

    def test_session_settings(self):
        p = R.plan(make_project(self.tmp))
        kw = p.session_kwargs({"main": "opus", "review": "haiku"})
        self.assertEqual(kw["cwd"], p.relay.project)
        self.assertEqual(kw["tools"], ["Agent", "Read", "Edit", "Write", "Bash", "Grep"])
        board = [H.BOARD_TOOL + t for t in (*H.MAIN_BOARD, "get_task", "submit_handoff", "raise_question",
                                            "submit_verdict")]
        self.assertEqual(kw["allowed"], board + ["Agent", "Edit(/src/**)", "Bash(bin/test *)"])
        self.assertEqual(kw["env"], {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"})     # 기본: 백그라운드 끔
        build, review = kw["agents"]["build"], kw["agents"]["review"]
        self.assertEqual(build["tools"], [H.BOARD_TOOL + t for t in H.AGENT_BOARD["build"]] + ["Read", "Edit", "Write", "Bash"])
        self.assertEqual(review["tools"], [H.BOARD_TOOL + t for t in H.AGENT_BOARD["review"]] + ["Read", "Grep"])
        self.assertEqual((build["skills"], build["maxTurns"], review["maxTurns"]), (["skill-a"], 50, 20))
        self.assertNotIn("skills", review)
        # review는 relay.json(sonnet)과 명령줄(haiku)이 겹친다 → 명령줄이 먼저. build는 relay.json 값 그대로
        self.assertEqual((kw["model"], build["model"], review["model"]), ("opus", "sonnet", "haiku"))
        self.assertEqual((kw["effort"], build["effort"]), ("max", "medium"))        # effort도 relay.json에서
        self.assertNotIn("effort", review)
        kw2 = p.session_kwargs(effort={"main": "low", "review": "high"})             # 명령줄 effort가 먼저
        self.assertEqual((kw2["effort"], kw2["agents"]["build"]["effort"], kw2["agents"]["review"]["effort"]),
                         ("low", "medium", "high"))
        self.assertEqual(kw["roles"], {"build": {"tools": ["Read", "Edit", "Write", "Bash"], "skills": ["skill-a"]},
                                       "review": {"tools": ["Read", "Grep"], "skills": []}})
        self.assertEqual((kw["setting_sources"], kw["skills"]), (["project"], ["skill-a"]))
        self.assertTrue(kw["rules"].endswith(PROJECT_RULES))

    def test_default_allow_is_the_role_tools(self):
        p = R.plan(make_project(self.tmp, config={"setting_sources": ["project"]}))
        self.assertEqual(p.tools(), ["Agent", "Read", "Grep", "Glob", "Edit", "Write", "Bash"])
        # 칠판 툴 8개 뒤에 Agent와 역할 툴. 읽기 전용 툴은 작업 폴더 안에서 규칙 없이 돌므로 넣지 않는다
        self.assertEqual(p.allowed()[8:], ["Agent", "Edit", "Write", "Bash"])
        self.assertTrue(any("allow가 없어" in w for w in p.warnings))

    def test_bare_allow_rules_are_warned_and_background_can_be_on(self):
        p = R.plan(make_project(self.tmp, config={**CONFIG, "allow": ["Read", "Bash", "Edit(/src/**)"],
                                                  "background": True}))
        warnings = " / ".join(p.warnings)
        self.assertIn("allow의 Read(이름만)은 작업 폴더 밖까지", warnings)
        self.assertIn("allow의 Bash(이름만)은 경로·명령 제한 없이", warnings)
        self.assertNotIn("Edit(/src/**)", warnings)
        self.assertEqual(p.env(), {})                                         # background: true면 끄지 않는다

    def test_sdk_options_point_at_the_project_and_the_relay_board(self):
        p = R.plan(make_project(self.tmp))
        session = SdkMainSession(p.relay.board, **p.session_kwargs())
        opts = session.options()
        self.assertEqual(Path(opts.cwd), p.relay.project)
        self.assertEqual((opts.setting_sources, opts.skills, opts.permission_mode), (["project"], ["skill-a"], "dontAsk"))
        self.assertEqual(opts.env.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"), "1")
        self.assertEqual((opts.effort, opts.agents["build"].effort, opts.agents["review"].effort), ("max", "medium", None))
        self.assertEqual({e: [m.on_failure for m in ms] for e, ms in opts.hooks.items()},     # PreToolUse만 오류 때 막는다
                         {"PreToolUse": ["block"], "PostToolUse": [None], "SubagentStop": [None], "Stop": [None]})
        server = opts.mcp_servers["board"]
        self.assertEqual(Path(server["args"][server["args"].index("--board") + 1]), p.relay.board)
        self.assertNotIn(p.relay.project, Path(server["args"][-1]).parents)     # 칠판은 프로젝트 밖
        self.assertEqual(set(opts.agents), {"build", "review"})
        self.assertIn("# 프로젝트 build 규칙", opts.agents["build"].prompt)
        self.assertEqual(opts.agents["build"].skills, ["skill-a"])
        self.assertIsNone(SdkMainSession(p.relay.board).options().skills)      # 기본은 3단계 그대로
        # PreToolUse 콜백이 역할 나누기를 한다: 메인의 일 툴은 거절, 메인 칠판 툴은 그대로
        B.init_board(p.relay.board, TASKS)
        [pre] = opts.hooks["PreToolUse"]
        run = lambda inp: asyncio.run(pre.hooks[0](inp, "toolu_1", {"signal": None}))     # noqa: E731
        main = {"session_id": "s", "hook_event_name": "PreToolUse", "tool_input": {}}
        self.assertEqual(H.decision(run({**main, "tool_name": "Read"})), "deny")
        self.assertIsNone(H.decision(run({**main, "tool_name": H.BOARD_TOOL + "next_action"})))

    def test_dry_run_opens_nothing(self):
        rel = make_project(self.tmp)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = S.main(["--project", str(rel.project), "--dry-run"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("점검 통과", out.getvalue())
        self.assertFalse(rel.board.exists())                                    # 칠판도 만들지 않는다

    def test_auto_after_comes_from_the_command_line_then_relay_json(self):
        """사람 답을 기다리는 시간: 명령줄 → relay.json의 auto_after_s → 기본 180초. 0이면 모든 질문에서 기다린다."""
        def dry(config, *args):
            rel = make_project(self.tmp, config=config)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = S.main(["--project", str(rel.project), "--dry-run", *args])
            return code, out.getvalue()

        code, text = dry(CONFIG)
        self.assertEqual(code, 0, text)
        self.assertIn("'정할 것' 질문은 3분 동안 아무것도 치지 않으면 추천을 그대로 적는다", text)     # 기본은 켜져 있다
        self.assertIn("45초 동안", dry({**CONFIG, "auto_after_s": 45})[1])
        self.assertIn("10분 동안", dry({**CONFIG, "auto_after_s": 45}, "--auto-after", "600")[1])
        self.assertIn("모든 질문에서 사람 답을 기다린다", dry({**CONFIG, "auto_after_s": 0})[1])
        self.assertIn("모든 질문에서 사람 답을 기다린다", dry(CONFIG, "--auto-after", "0")[1])
        code, text = dry({**CONFIG, "auto_after_s": "soon"})
        self.assertEqual(code, 1)
        self.assertIn("문제: auto_after_s가 잘못됐다: 'soon'", text)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            S.main(["--project", str(self.tmp / "proj"), "--dry-run", "--auto-after", "-1"])

    def test_new_tasks_in_the_list_are_added_to_an_existing_board(self):
        """칠판이 이미 있으면 일 목록에 새로 넣은 일만 더한다. 점검(--dry-run)은 더할 일을 알리기만 한다."""
        rel = make_project(self.tmp)
        self.assertIn("만들었다", S.prepare_board(rel.board, TASKS, reset=False))
        more = {**TASKS, "tasks": [*TASKS["tasks"], {"id": "C", "goal": "c를 만든다", "depends_on": ["B"]}]}
        write(rel.tasks, json.dumps(more, ensure_ascii=False))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(S.main(["--project", str(rel.project), "--dry-run"]), 0)
        self.assertIn("일 목록의 새 일 1개(C)는 시작할 때 칠판에 더한다", out.getvalue())
        self.assertNotIn("C", B.load(rel.board)["tasks"])                      # 점검은 칠판을 바꾸지 않는다
        self.assertEqual(S.prepare_board(rel.board, more, reset=False), "[감독] 일 목록의 새 일 1개를 칠판에 더했다: C")
        self.assertEqual(S.prepare_board(rel.board, more, reset=False), "")
        with self.assertRaises(ValueError):
            S.prepare_board(rel.board, {"tasks": [{"id": "D", "goal": "d", "depends_on": ["없는일"]}]}, reset=False)

    def test_finish_report_shows_context_and_cost(self):
        B.init_board(self.tmp / "board", TASKS)
        result = {"end": "finish", "board": {"tasks": ["A done r1", "B done r1"]},
                  "sessions": [{"k": 1, "readings": [1.2, 1.5, 1.9], "end": "rotate", "cost": 3.5},
                               {"k": 2, "readings": [1.25, 1.4], "end": "finish", "cost": 1.25}]}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(S._finish(result, self.tmp / "board"), 0)
        text = out.getvalue()
        self.assertIn("1번째: 1.20% → 1.90% (읽기 3번) · 끝 rotate · $3.50", text)
        self.assertIn("비용 합계 $4.75", text)

    def test_problems_stop_before_any_session(self):
        rel = make_project(self.tmp, tasks=None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = S.main(["--project", str(rel.project)])
        self.assertEqual(code, 1)
        self.assertIn("문제: 일 목록이 없다", out.getvalue())
        self.assertFalse(rel.board.exists())


class ProjectCheckToy(unittest.TestCase):
    """연결 확인(project_check.py)의 진짜 Claude 밖 부분: 장난감 프로젝트 · 프로젝트 훅 스크립트 · 판정."""

    def setUp(self):
        import project_check
        self.PC = project_check
        self._tmp = tempfile.TemporaryDirectory()
        self.rel = project_check.make_toy(Path(self._tmp.name) / "check")

    def tearDown(self):
        self._tmp.cleanup()

    def test_toy_project_passes_the_plan(self):
        p = R.plan(self.rel)
        self.assertEqual((p.problems, p.warnings), ([], []))
        skill = self.rel.project / ".claude" / "skills" / "probe-skill" / "SKILL.md"
        self.assertIn(self.PC.WORD, skill.read_text(encoding="utf-8"))
        self.assertNotIn(self.PC.WORD, p.prompts["build"])                 # 확인 단어는 스킬에만 있다
        settings = json.loads((self.rel.project / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["permissions"]["deny"], ["Edit(/locked/**)"])

    def test_project_hook_script_records_a_call(self):
        import subprocess
        hook = self.rel.project / ".claude" / "probe_hook.py"
        inp = {"hook_event_name": "PostToolUse", "tool_name": "Write", "agent_id": "a1", "agent_type": "build",
               "tool_input": {"file_path": "notes/word.txt"}}
        subprocess.run([sys.executable, str(hook)], input=json.dumps(inp), text=True, check=True, encoding="utf-8")
        [row] = [json.loads(x) for x in (hook.parent / "hook_calls.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual((row["tool_name"], row["agent_id"], row["file"]), ("Write", "a1", "notes/word.txt"))

    def test_judge_fails_everything_before_any_run(self):
        B.init_board(self.rel.board, json.loads(self.rel.tasks.read_text(encoding="utf-8")))
        verdicts = self.PC.judge(self.rel, {"sessions": [], "end": "give_up", "why": "돌지 않음"}, [])
        self.assertEqual([name[:2] for name, _, _ in verdicts], ["1.", "2.", "3.", "4.", "5.", "6."])
        self.assertFalse(any(ok for _, ok, _ in verdicts))

    def test_context_scenario_toy_and_judge(self):
        rel = self.PC.make_toy(Path(self._tmp.name) / "ctx", "context")
        p = R.plan(rel)
        self.assertEqual((p.problems, p.warnings), ([], []))
        self.assertEqual([t["id"] for t in p.spec["tasks"]], [f"T{i}" for i in range(1, self.PC.CONTEXT_TASKS + 1)])
        self.assertEqual(self.PC.filler(0), "")
        self.assertEqual(self.PC.filler(3).count("채움 0"), 3)
        self.assertIn("지시가 아니다", self.PC.filler(1))
        B.init_board(rel.board, p.spec)
        verdicts = self.PC.judge_context(rel, {"sessions": [], "end": "give_up", "why": "돌지 않음"}, 60.0)
        self.assertEqual([name[:2] for name, _, _ in verdicts], ["A1", "A2", "A3", "A4", "A5"])
        self.assertFalse(any(ok for _, ok, _ in verdicts))

    def test_context_judge_passes_a_fake_rotation(self):
        """시나리오 A의 판정을 가짜 교대 칠판으로 본다: 감독 규칙대로 돈 기록이면 다섯 줄이 모두 통과다."""
        rel = self.PC.make_toy(Path(self._tmp.name) / "ctx", "context")
        fake = F.FakeRun.start(rel.board, "rotation", tasks=rel.tasks)
        result = asyncio.run(S.Supervisor(rel.board, fake.open, fake.answer, S.Settings(), say=lambda l: None).run())
        verdicts = self.PC.judge_context(rel, result, 60.0)
        self.assertTrue(all(ok for _, ok, _ in verdicts), verdicts)


class SdkInterrupt(unittest.TestCase):
    def test_interrupt_goes_to_the_client(self):
        class Client:
            hits = 0

            async def interrupt(self):
                Client.hits += 1

        with tempfile.TemporaryDirectory() as tmp:
            session = SdkMainSession(tmp)
            with self.assertRaises(SessionDied):
                asyncio.run(session.interrupt())                               # 열리지 않은 세션
            session.client = Client()
            asyncio.run(session.interrupt())
        self.assertEqual(Client.hits, 1)


def hook_input(tool: str, agent: str | None = None, kind: str | None = None, **args) -> dict:
    inp = {"session_id": "s1", "transcript_path": "/t/s1.jsonl", "cwd": str(HERE), "permission_mode": "dontAsk",
           "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args, "tool_use_id": "toolu_1"}
    if agent:
        inp.update(agent_id=agent, agent_type=kind)
    return inp


class RoleSplit(unittest.TestCase):
    """역할 나누기(PreToolUse, roles를 넘길 때만): 허용 목록이 세션 전체에 걸려도 누가 무엇을 쓰는지 가른다."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "board"
        B.init_board(self.root, TASKS)

    def tearDown(self):
        self._tmp.cleanup()

    def pre(self, tool, agent=None, kind=None, roles=ROLES, **args):
        return H.decision(H.pre_tool_use(self.root, hook_input(tool, agent, kind, **args), roles=roles))

    def claim(self, agent, task, role):
        res = B.get_task(self.root, task, role)
        self.assertTrue(res["ok"], res)
        B.bind_agent(self.root, agent, task, role)

    def test_main_uses_only_main_board_tools_and_agent(self):
        for name in H.MAIN_BOARD:
            self.assertIsNone(self.pre(H.BOARD_TOOL + name), name)
        for name in ("get_task", "submit_handoff", "submit_verdict", "raise_question"):
            self.assertEqual(self.pre(H.BOARD_TOOL + name), "deny", name)
        for tool in ("Read", "Edit", "Write", "Bash", "Grep", "Skill", "WebFetch"):
            self.assertEqual(self.pre(tool), "deny", tool)
        self.assertIsNone(self.pre("Agent", subagent_type="build"))
        self.assertIsNone(self.pre("Agent", subagent_type="review"))
        self.assertEqual(self.pre("Agent", subagent_type="general-purpose"), "deny")
        self.assertEqual(self.pre("Agent"), "deny")
        self.assertIsNone(self.pre("ToolSearch"))

    def test_build_keeps_to_its_role(self):
        self.assertIsNone(self.pre(H.BOARD_TOOL + "get_task", "b1", "build", task_id="A", role="build"))
        self.assertEqual(self.pre(H.BOARD_TOOL + "get_task", "b1", "build", task_id="A", role="review-1"), "deny")
        self.assertEqual(self.pre(H.BOARD_TOOL + "submit_verdict", "b1", "build"), "deny")
        self.assertEqual(self.pre(H.BOARD_TOOL + "next_action", "b1", "build"), "deny")
        self.assertEqual(self.pre("Edit", "b1", "build"), "deny")              # 단위를 잡기 전(3단계 규칙)
        self.claim("b1", "A", "build")
        self.assertIsNone(self.pre("Edit", "b1", "build"))
        self.assertIsNone(self.pre(H.BOARD_TOOL + "submit_handoff", "b1", "build"))
        self.assertEqual(self.pre("Grep", "b1", "build"), "deny")              # 단위를 잡았어도 역할 밖 툴
        self.assertIsNone(self.pre("Skill", "b1", "build", skill="skill-a"))
        self.assertEqual(self.pre("Skill", "b1", "build", skill="skill-b"), "deny")

    def test_review_reads_only(self):
        self.claim("b1", "A", "build")
        self.assertTrue(B.submit_handoff(self.root, "A", "done", "A build 끝")["ok"])
        self.assertEqual(self.pre(H.BOARD_TOOL + "get_task", "r1", "review", task_id="A", role="build"), "deny")
        self.assertIsNone(self.pre(H.BOARD_TOOL + "get_task", "r1", "review", task_id="A", role="review-1"))
        self.claim("r1", "A", "review-1")
        self.assertIsNone(self.pre("Read", "r1", "review"))
        self.assertIsNone(self.pre(H.BOARD_TOOL + "submit_verdict", "r1", "review"))
        for tool in ("Edit", "Write", "Bash"):
            self.assertEqual(self.pre(tool, "r1", "review"), "deny", tool)
        self.assertEqual(self.pre(H.BOARD_TOOL + "submit_handoff", "r1", "review"), "deny")

    def test_other_agent_types_use_nothing(self):
        self.assertEqual(self.pre(H.BOARD_TOOL + "get_task", "x1", "general-purpose", task_id="A", role="build"), "deny")
        self.assertEqual(self.pre("Read", "x1", "Explore"), "deny")
        self.assertIsNone(self.pre("ToolSearch", "x1", "Explore"))

    def test_denials_are_logged_with_the_rule(self):
        self.pre("Read")
        self.pre("Edit", "r1", "review")
        rows = [e for e in B.read_log(self.root) if e["ev"] == "hook"]
        self.assertEqual([(r["rule"], r.get("agent"), r.get("kind"), r["tool"]) for r in rows],
                         [("role", None, None, "Read"), ("role", "r1", "review", "Edit")])
        out = H.pre_tool_use(self.root, hook_input("Read"), roles=ROLES)
        self.assertIn("메인은 일 툴을 쓰지 않는다", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_without_roles_step_3_rule_is_unchanged(self):
        self.assertIsNone(self.pre("Read", roles=None))                       # 메인은 보지 않는다
        self.assertIsNone(self.pre(H.BOARD_TOOL + "get_task", "x1", "general-purpose", roles=None))
        self.assertEqual(self.pre("Read", "x1", "general-purpose", roles=None), "deny")   # 단위 없는 서브에이전트
        self.assertIsNone(self.pre("ToolSearch", "x1", "build", roles=None))             # get_task 전 스키마 읽기는 된다


# 흐름: 가짜 세션으로 감독을 끝까지 돌린다 ---------------------------------------------

class Run(unittest.TestCase):
    """대본 하나로 감독을 한 번 끝까지 돌리고, 메서드마다 한 가지씩 본다."""
    script: str | dict = ""
    settings = S.Settings()

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "board"
        cls.fake = F.FakeRun.start(cls.root, cls.script)
        cls.said: list[str] = []
        cls.slept: list[float] = []

        async def sleep(seconds: float) -> None:        # 사용 한도를 기다리지 않고 기다릴 시간만 남긴다
            cls.slept.append(seconds)

        sup = S.Supervisor(cls.root, cls.fake.open, cls.fake.answer, cls.settings, say=cls.said.append, sleep=sleep)
        cls.result = asyncio.run(sup.run())
        cls.recs = cls.result["sessions"]
        cls.b, cls.log = B.load(cls.root), B.read_log(cls.root)
        cls.trace = cls.fake.world.trace

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def sup(self, act):
        return [e for e in self.log if e["ev"] == "sup" and e["act"] == act]

    def releases(self):
        return [(e["task"], e["role"], e["s"]) for e in self.log if e["ev"] == "release"]

    def briefs(self, **match):
        return [x["brief"] for x in self.trace if x["ev"] == "brief" and all(x.get(k) == v for k, v in match.items())]

    def assert_finish(self):
        self.assertEqual(self.result["end"], "finish", self.result["why"])
        self.assertEqual([t["status"] for t in self.b["tasks"].values()], ["done"] * 3)
        self.assertEqual(self.b["claims"], {})
        self.assertEqual(B._problems(self.b), [])


class WaitLoop(Run):
    """wait만 되풀이하는 메인: 칠판을 바꾸지 않은 채 툴 결과 8번(기본값) 뒤 감독이 턴을 끊고, 남은 단위를 풀어 다시 보낸다."""
    script = "wait_loop"

    def test_cut_after_idle_calls_then_finished(self):
        self.assert_finish()
        [rec] = self.recs
        [cut] = rec["cuts"]
        self.assertIn(f"툴 결과를 {S.Settings.max_idle_calls}번", cut)
        self.assertIn("wait", cut)
        [session] = self.fake.sessions
        self.assertEqual((session.cuts, session.waits), (1, S.Settings.max_idle_calls + 1))
        self.assertEqual(self.releases(), [("T1", "review-2", 1)])
        [note] = self.sup("interrupt")
        self.assertEqual(note["why"], cut)
        [again] = self.sup("reprompt")
        self.assertTrue(any(x.startswith("턴을 끊었다") for x in again["fixed"]))
        self.assertIn("감독: 턴을 끊었다", rec["prompts"][1])


class Hang(Run):
    """끝나지 않는 서브에이전트: 턴이 quiet_s 동안 조용하면 감독이 끊고, 잡힌 단위를 풀어 다시 보낸다."""
    script = "hang"
    settings = S.Settings(quiet_s=1.0)          # 가짜 review 하나는 0.2초 조용하다. 그보다 넉넉히 길게

    def test_quiet_turn_cut_then_redone(self):
        self.assert_finish()
        [rec] = self.recs
        self.assertEqual(rec["cuts"], ["턴이 1초 동안 조용하다"])
        self.assertEqual(self.releases(), [("T1", "build", 1)])
        [hung] = [x for x in self.trace if x["ev"] == "hang"]
        self.assertEqual((hung["task"], hung["role"]), ("T1", "build"))
        first, second = self.briefs(task="T1", role="build")
        self.assertNotIn("released", first)
        self.assertIn("제출 없이 끝남", second["released"][0])


class BackgroundHang(Run):
    """끝 상태가 오지 않는 백그라운드 작업: 보고를 기다리는데 quiet_s 동안 아무것도 없으면 세션을 버리고 새 세션에서 잇는다."""
    script = "background_hang"
    settings = S.Settings(quiet_s=1.0)

    def test_session_dropped_then_continued(self):
        self.assert_finish()
        self.assertEqual([r["end"] for r in self.recs], ["crash", "finish"])
        self.assertIn("백그라운드 보고를 기다렸지만 1초", self.recs[0]["why"])
        self.assertIn("T1/build", self.recs[0]["why"])
        self.assertEqual(self.recs[0]["cuts"], [])                          # 끊지 않고 세션을 버렸다
        self.assertEqual(self.releases(), [("T1", "build", 1)])
        self.assertEqual(self.b["sessions"][0]["by"], "sup")


class DeafSession(Run):
    """끊어도 턴이 끝나지 않는 세션: grace_s 뒤 세션이 죽은 것으로 보고 정리한 뒤 새 세션에서 잇는다."""
    script = {"agents": {"units": ["구현"], "hang": ["T1/build"]},
              "main": {"context": {"start": 8, "per_call": 1}, "deaf": True}}
    settings = S.Settings(quiet_s=1.0, grace_s=0.5)

    def test_session_dropped_after_grace(self):
        self.assert_finish()
        self.assertEqual([r["end"] for r in self.recs], ["crash", "finish"])
        self.assertEqual(self.recs[0]["cuts"], ["턴이 1초 동안 조용하다"])
        self.assertIn("턴을 끊었는데 0.5초 안에 끝나지 않았다", self.recs[0]["why"])
        self.assertEqual(self.releases(), [("T1", "build", 1)])


class ThresholdAbove(Run):
    """문턱을 첫 읽기 + N%p로 정한다: 창 크기를 몰라도 메인 context가 N%p 늘면 교대한다."""
    script = "threshold"                        # 처음 10%, 툴 호출 · 보고마다 2%씩 오른다
    settings = S.Settings(threshold_above=18.0)

    def test_threshold_set_from_the_first_reading(self):
        self.assert_finish()
        [row] = self.sup("threshold")
        self.assertEqual((row["first"], row["above"], row["threshold"]), (12.0, 18.0, 30.0))   # 첫 읽기는 board 뒤
        first = self.recs[0]
        self.assertGreaterEqual(first["drain_at"], 30.0)
        self.assertTrue(all(p < 30.0 for p in first["readings"][:-1]), first["readings"])
        self.assertGreater(len(self.recs), 1)                               # 교대했다
        self.assertTrue(all(r["readings"][0] < 30.0 for r in self.recs))    # 새 세션은 문턱 아래에서 시작한다
        self.assertTrue(all(e["threshold"] == 30.0 for e in self.sup("drain_on")))


class ThresholdTooLow(Run):
    """문턱이 처음 사용률에 너무 가까우면 새 세션이 보내자마자 넘어 아무것도 못 하고 교대한다 → 되풀이하지 않고 멈춘다."""
    script = "threshold"
    settings = S.Settings(threshold_above=6.0)  # 문턱 18%: 단위 셋을 보내는 것만으로 12 → 14 → 20

    def test_stops_when_a_session_rotates_without_a_submission(self):
        self.assertEqual(self.result["end"], "give_up")
        self.assertIn("제출을 하나도 남기지 못하고 교대했다", self.result["why"])
        self.assertIn("문턱 18%가 너무 낮다", self.result["why"])
        self.assertEqual([r["end"] for r in self.recs], ["rotate", "rotate"])  # S1은 일하고 교대, S2는 일 없이 교대
        submitted = {e["s"] for e in self.log if e["ev"] in ("handoff", "verdict", "question")}
        self.assertEqual(submitted, {1})


class RolesFlow(Run):
    """역할 나누기를 켠 교대 대본: 메인의 일 툴, build의 메인 툴, review의 Edit가 모두 거절되고 교대 결과는 rotation과 같다."""
    script = "roles"

    def test_0_same_rotation(self):
        self.assert_finish()
        self.assertEqual([r["end"] for r in self.recs], ["rotate", "finish"])
        paused, done = self.b["tasks"]["T3"]["rounds"][0]["handoffs"]
        self.assertEqual((paused["status"], paused["s"], done["status"], done["s"]), ("paused", 1, "done", 2))

    def test_1_role_denials(self):
        # 메인의 Read는 세션마다 첫 칠판 툴보다 먼저라, 두 번 모두 칠판 세션 번호가 1일 때다(S2는 첫 칠판 툴에서 열린다)
        rows = [(e.get("kind"), e["tool"], e["s"]) for e in self.log
                if e["ev"] == "hook" and e["hook"] == "PreToolUse" and e.get("rule") == "role"]
        self.assertEqual(sorted(rows, key=str), sorted([(None, "Read", 1), ("build", H.BOARD_TOOL + "next_action", 1),
                                                        ("review", "Edit", 1), (None, "Read", 1)], key=str))
        self.assertEqual([[d["tool"] for d in s.denied] for s in self.fake.sessions], [["Read"], ["Read"]])
        build_no = [x for x in self.trace if x["ev"] == "denied" and x["role"] == "build"]
        self.assertEqual([(x["task"], x["tool"]) for x in build_no], [("T1", H.BOARD_TOOL + "next_action")])

    def test_2_claim_rule_still_applies(self):
        [stray] = [x for x in self.trace if x["ev"] == "denied" and x["role"] == "review-3"]
        self.assertEqual((stray["task"], stray["tool"]), ("T2", "Read"))
        claim_rows = [e for e in self.log if e["ev"] == "hook" and e["hook"] == "PreToolUse" and "rule" not in e]
        self.assertEqual([(e["agent"], e["tool"]) for e in claim_rows], [(stray["agent"], "Read")])


class UsageLimit(Run):
    """사용 한도: 턴 셋이 이어서 한도에 걸려도 칠판이 그대로인 턴으로 세지 않고, 턴마다 풀리는 시각까지 기다렸다가 이어 간다.
    (run-1은 한도에 걸린 턴 셋을 빈 턴으로 세어 멈췄다.) 턴 3은 메시지의 'resets 7:10pm'만으로 시각을 안다."""
    script = "usage_limit"
    settings = S.Settings(limit_wait_max_s=25 * 3600)    # 7:10pm이 거의 하루 뒤일 수도 있다

    def test_waits_until_reset_then_finishes(self):
        self.assert_finish()
        [rec] = self.recs
        margin = S.Settings.limit_margin_s
        self.assertEqual(len(self.slept), 3)
        for waited in self.slept[:2]:                       # 풀리는 시각(3초 뒤) + 여유
            self.assertTrue(margin < waited <= margin + 3.5, waited)
        expected = S.reset_from_text("resets 7:10pm") - time.time() + margin
        self.assertAlmostEqual(self.slept[2], expected, delta=10)
        self.assertEqual((len(self.sup("limit_wait")), len(self.sup("limit_resume"))), (3, 3))
        self.assertTrue(all(S.LIMIT_RESUMED in p for p in rec["prompts"][1:4]), rec["prompts"])
        self.assertTrue(any("사용 한도(five_hour)에 걸렸다" in s for s in self.said))


class UsageLimitTooLong(Run):
    """사용 한도가 limit_wait_max_s보다 늦게 풀리면 기다리지 않고, 풀리는 시각을 알리며 멈춘다(주간 한도 등)."""
    script = "usage_limit"
    settings = S.Settings(limit_wait_max_s=60)

    def test_gives_up_with_the_reset_time(self):
        self.assertEqual(self.result["end"], "give_up")
        self.assertIn("사용 한도(five_hour)", self.result["why"])
        self.assertIn("다시 실행", self.result["why"])
        self.assertEqual(self.slept, [])


class UsageLimitParts(unittest.TestCase):
    """한도 메시지에서 풀리는 시각 읽기, SDK 메시지 → 한도 이벤트."""

    def test_reset_time_from_the_limit_message(self):
        now = time.mktime((2026, 11, 9, 17, 27, 0, 0, 0, -1))
        at = S.reset_from_text("You've hit your 5-hour limit · resets 7:10pm (Asia/Seoul)", now)
        self.assertEqual(time.localtime(at)[:5], (2026, 11, 9, 19, 10))
        late = time.mktime((2026, 11, 9, 20, 0, 0, 0, 0, -1))           # 이미 지났으면 다음 날
        self.assertEqual(time.localtime(S.reset_from_text("resets 7:10pm", late))[:5], (2026, 11, 10, 19, 10))
        self.assertEqual(time.localtime(S.reset_from_text("resets 12am", now))[3], 0)
        self.assertIsNone(S.reset_from_text("You've hit your weekly limit · resets Nov 12, 3pm", now))

    def test_sdk_limit_messages_become_limit_events(self):
        from claude_agent_sdk import AssistantMessage, RateLimitEvent, RateLimitInfo, TextBlock
        session = SdkMainSession(Path(tempfile.gettempdir()))
        info = RateLimitInfo(status="rejected", resets_at=1794219000, rate_limit_type="five_hour",
                             overage_status="rejected", overage_disabled_reason="org_level_disabled")
        [ev] = list(session._events(RateLimitEvent(rate_limit_info=info, uuid="u", session_id="s")))
        self.assertEqual((ev.kind, ev.data["status"], ev.data["resets_at"], ev.data["type"]),
                         ("limit", "rejected", 1794219000, "five_hour"))
        text = "You've hit your 5-hour limit · resets 7:10pm (Asia/Seoul)"
        msg = AssistantMessage(content=[TextBlock(text=text)], model="<synthetic>", error="rate_limit")
        events = list(session._events(msg))
        self.assertEqual([e.kind for e in events], ["text", "limit"])
        self.assertEqual((events[1].data["status"], events[1].data["text"]), ("rejected", text))


if __name__ == "__main__":
    unittest.main()
