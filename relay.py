"""relay.py — 칠판 하네스를 프로젝트 하나에 붙인다(4단계). 감독(supervisor.py --project)이 쓴다.

프로젝트 폴더는 메인 세션과 서브에이전트의 cwd다. 일 목록 · 칠판 · 세션 설정 · 지시문은 프로젝트 밖
<프로젝트>-relay/에 둔다. 서브에이전트가 일 툴로 칠판 파일을 고치지 못하게 하려는 것이다.

  <프로젝트>-relay/
    tasks.json         일 목록(board.py init이 읽는 모양: config + tasks)
    relay.json         세션 설정(없으면 기본값): setting_sources · skills · allow · roles · models · auto_after_s
    agents/build.md    build 지시문의 프로젝트 쪽(없어도 된다)
    agents/review.md   review 지시문의 프로젝트 쪽
    board/             칠판. 첫 실행 때 tasks.json으로 만든다

- 서브에이전트 지시문 = 이 폴더 agents/<역할>.md(칠판 규칙, 프로젝트 공통) + relay의 agents/<역할>.md(프로젝트 규칙).
  지시문은 이 코드가 읽어 SDK agents=로 넘긴다(setting_sources=[]이면 .claude/agents/는 읽히지 않는다).
- 허용 규칙(allow)과 툴 묶음은 세션 전체에 걸린다. 그래서 역할마다 쓰는 툴은 roles에 따로 적고,
  훅의 역할 나누기(hooks.role_split)가 가른다. 서브에이전트 정의의 tools도 같은 목록이다.
- 허용 규칙의 경로는 `/경로`(세션 작업 폴더 = 프로젝트 기준)로 쓴다. Read · Grep · Glob은 작업 폴더 안에서는 규칙 없이
  돌고, 툴 이름만 쓴 규칙(예: "Read")은 작업 폴더 밖까지 모두 허용하므로 넣지 않는다(Claude Code 권한 문서).
- 백그라운드 서브에이전트는 기본으로 끈다(CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1). 메인이 서브에이전트를 늘 기다리게
  띄우므로, 끝 상태가 오지 않는 백그라운드 작업이 생기지 않는다. relay.json의 "background": true로 켠다.
- 점검(plan)은 세션을 열지 않는다. supervisor.py --project <폴더> --dry-run이 그 결과를 보여 준다.
"""

from __future__ import annotations

import copy
import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import board as B
import hooks as H
from sdk_session import MAIN_RULES, PROJECT_RULES

HERE = Path(__file__).resolve().parent
COMMON = HERE / "agents"            # 칠판 규칙 지시문(모든 프로젝트 공통)
ROLES = (B.BUILD, "review")         # 서브에이전트 종류 = 역할. 칠판 툴은 hooks.AGENT_BOARD가 정한다
TASKS_NAME, CONFIG_NAME, BOARD_DIR, AGENTS_DIR = "tasks.json", "relay.json", "board", "agents"
READ_ONLY = ("Read", "Grep", "Glob")    # 작업 폴더 안에서는 권한 규칙 없이 도는 툴
BARE = ("Read", "Grep", "Glob", "Edit", "Write", "Bash")    # 이름만 쓰면 경로 · 명령 제한 없이 모두 허용되는 툴
NO_BACKGROUND = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}   # 서브에이전트를 늘 기다리게 띄운다
EFFORTS = ("low", "medium", "high", "xhigh", "max")              # SDK EffortLevel
DESCRIPTIONS = {
    B.BUILD: ("칠판 하네스의 build 단위를 맡는다. prompt로 task_id와 role=build만 받고, get_task 지시서대로 일한 뒤 "
              "submit_handoff로 끝내고 report 한 줄을 돌려준다."),
    "review": ("칠판 하네스의 review 단위(review-1 등)를 맡는다. prompt로 task_id와 role만 받고, build가 한 일을 읽기만 한 뒤 "
               "submit_verdict로 판정하고 report 한 줄을 돌려준다."),
}
DEFAULTS: dict[str, Any] = {
    "setting_sources": [],          # 읽을 설정. 프로젝트 훅·권한·스킬을 지키려면 ["project"]
    "skills": None,                 # 메인의 스킬 목록 거르개(ClaudeAgentOptions.skills). None이면 SDK가 손대지 않는다
    "allow": None,                  # 허용 규칙(세션 전체). None이면 역할 툴 이름을 그대로 허용한다(경로·명령 제한 없음)
    "background": False,            # 서브에이전트 백그라운드 실행을 허용하나. False면 CLI에서 끈다
    "auto_after_s": None,           # 추천이 있는 '정할 것' 질문에서 사람을 기다리는 초. None이면 감독 기본값, 0이면 늘 기다린다
    "roles": {
        B.BUILD: {"tools": ["Read", "Grep", "Glob", "Edit", "Write", "Bash"], "skills": [], "max_turns": None},
        "review": {"tools": ["Read", "Grep", "Glob"], "skills": [], "max_turns": None},
    },
    "models": {"main": None, B.BUILD: None, "review": None},  # None: 메인은 CLI 기본값, 서브에이전트는 메인과 같다
    "effort": {"main": None, B.BUILD: None, "review": None},  # low · medium · high · xhigh · max. None: 모델 기본값
}


@dataclass
class Relay:
    """프로젝트 하나와 그 relay 폴더."""
    project: Path
    root: Path

    @property
    def board(self) -> Path:
        return self.root / BOARD_DIR

    @property
    def tasks(self) -> Path:
        return self.root / TASKS_NAME

    @property
    def config(self) -> Path:
        return self.root / CONFIG_NAME

    def agent_file(self, role: str) -> Path:
        return self.root / AGENTS_DIR / f"{role}.md"


def locate(project: str | Path, relay: str | Path | None = None) -> Relay:
    """프로젝트 폴더와 relay 폴더. relay를 주지 않으면 프로젝트 옆 <프로젝트 이름>-relay/다."""
    project = Path(project).expanduser().resolve()
    root = Path(relay).expanduser().resolve() if relay else project.parent / f"{project.name}-relay"
    return Relay(project, root)


def load_config(relay: Relay) -> dict:
    """relay.json을 기본값 위에 얹는다. 역할은 칸마다 덮어쓰고, allow는 통째로 바꾼다."""
    cfg = copy.deepcopy(DEFAULTS)
    if not relay.config.exists():
        return cfg
    mine = json.loads(relay.config.read_text(encoding="utf-8"))
    for key in ("setting_sources", "skills", "allow", "background", "auto_after_s"):
        if key in mine:
            cfg[key] = mine[key]
    for name, role in (mine.get("roles") or {}).items():
        cfg["roles"].setdefault(name, {}).update(role)
    cfg["models"].update(mine.get("models") or {})
    cfg["effort"].update(mine.get("effort") or {})
    return cfg


def _inside(a: Path, b: Path) -> bool:
    return a == b or b in a.parents


@dataclass
class Plan:
    """프로젝트에 붙일 세션 설정과 점검 결과. 세션은 열지 않는다."""
    relay: Relay
    cfg: dict
    spec: dict | None
    prompts: dict[str, str]
    sizes: dict[str, tuple[int, int]]           # 역할 → (칠판 규칙 글자 수, 프로젝트 규칙 글자 수)
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def roles(self) -> dict:
        """역할 나누기(hooks.role_split)에 넘기는 모양."""
        return {name: {"tools": list(self.cfg["roles"][name]["tools"]),
                       "skills": list(self.cfg["roles"][name].get("skills") or [])} for name in ROLES}

    def tools(self) -> list[str]:
        """툴 묶음(세션 전체): Agent + 역할마다의 일 툴."""
        out = ["Agent"]
        for name in ROLES:
            out += [t for t in self.cfg["roles"][name]["tools"] if t not in out]
        return out

    def allowed(self) -> list[str]:
        """허용 규칙(세션 전체): 칠판 툴 8개 · Agent · relay.json의 allow.
        allow가 없으면 역할 툴 이름(읽기 전용 툴은 뺀다 — 작업 폴더 안에서는 규칙 없이 돈다)."""
        board = [H.BOARD_TOOL + t for t in H.MAIN_BOARD]
        for name in ROLES:
            board += [H.BOARD_TOOL + t for t in H.AGENT_BOARD[name] if H.BOARD_TOOL + t not in board]
        rules = self.cfg["allow"]
        if rules is None:
            rules = [t for t in self.tools()[1:] if t not in READ_ONLY]
        return board + ["Agent"] + [r for r in rules if r not in board and r != "Agent"]

    def env(self) -> dict[str, str]:
        """CLI 프로세스에 줄 환경 변수."""
        return {} if self.cfg["background"] else dict(NO_BACKGROUND)

    def models(self, override: dict | None = None) -> dict:
        """모델: 명령줄 값이 relay.json보다 먼저다."""
        out = dict(self.cfg["models"])
        out.update({k: v for k, v in (override or {}).items() if v})
        return out

    def efforts(self, override: dict | None = None) -> dict:
        """effort: 명령줄 값이 relay.json보다 먼저다."""
        out = dict(self.cfg["effort"])
        out.update({k: v for k, v in (override or {}).items() if v})
        return out

    def agents(self, models: dict, efforts: dict | None = None) -> dict[str, dict]:
        """서브에이전트 정의(AgentDefinition의 칸). 칠판 툴은 역할에 맞는 것만 넣는다."""
        out = {}
        for name in ROLES:
            role = self.cfg["roles"][name]
            d: dict[str, Any] = {"description": DESCRIPTIONS[name], "prompt": self.prompts[name],
                                 "tools": [H.BOARD_TOOL + t for t in H.AGENT_BOARD[name]] + list(role["tools"])}
            if models.get(name):
                d["model"] = models[name]
            if (efforts or {}).get(name):
                d["effort"] = efforts[name]
            if role.get("skills"):
                d["skills"] = list(role["skills"])          # 서브에이전트가 시작할 때 스킬 본문을 미리 넣는다
            if role.get("max_turns"):
                d["maxTurns"] = int(role["max_turns"])
            out[name] = d
        return out

    def session_kwargs(self, override: dict | None = None, effort: dict | None = None) -> dict:
        """SdkMainSession(칠판 폴더, **이것)에 넘긴다. override = 모델, effort = effort(명령줄 값)."""
        models, efforts = self.models(override), self.efforts(effort)
        return {"cwd": self.relay.project, "tools": self.tools(), "allowed": self.allowed(),
                "agents": self.agents(models, efforts), "roles": self.roles(),
                "setting_sources": list(self.cfg["setting_sources"]), "skills": self.cfg["skills"],
                "rules": MAIN_RULES + PROJECT_RULES, "model": models.get("main"), "effort": efforts.get("main"),
                "env": self.env()}


def plan(relay: Relay) -> Plan:
    """relay 폴더를 읽고 점검한다. problems가 있으면 감독은 세션을 열지 않는다."""
    problems: list[str] = []
    warnings: list[str] = []
    try:
        cfg = load_config(relay)
    except (OSError, ValueError) as exc:
        problems.append(f"relay.json을 읽지 못했다: {exc}")
        cfg = copy.deepcopy(DEFAULTS)
    if not relay.project.is_dir():
        problems.append(f"프로젝트 폴더가 없다: {relay.project}")
    if _inside(relay.root, relay.project) or _inside(relay.project, relay.root):
        problems.append("relay 폴더와 프로젝트 폴더가 겹친다 — 서브에이전트의 일 툴이 칠판 파일에 닿는다. 프로젝트 밖에 둔다")

    spec = None
    if not relay.tasks.exists():
        problems.append(f"일 목록이 없다: {relay.tasks}")
    else:
        try:
            spec = json.loads(relay.tasks.read_text(encoding="utf-8"))
            if not isinstance(spec, dict):
                raise TypeError("맨 위가 {\"config\": …, \"tasks\": […]} 모양이 아니다")
            with tempfile.TemporaryDirectory() as tmp:      # 칠판이 받아 주는 일 목록인지 같은 규칙으로 본다
                B.init_board(Path(tmp) / BOARD_DIR, spec)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            problems.append(f"일 목록이 칠판 규칙에 맞지 않는다: {exc}")
            spec = None

    for who, level in cfg["effort"].items():
        if level is not None and level not in EFFORTS:
            problems.append(f"effort.{who}가 잘못됐다: {level} (가능: {', '.join(EFFORTS)})")
    after = cfg["auto_after_s"]
    if after is not None and (isinstance(after, bool) or not isinstance(after, (int, float)) or after < 0):
        problems.append(f"auto_after_s가 잘못됐다: {after!r} (0 이상의 초. 0이면 모든 질문에서 사람 답을 기다린다)")
        cfg["auto_after_s"] = None
    unknown = sorted(set(cfg["roles"]) - set(ROLES))
    if unknown:
        problems.append(f"roles에 모르는 역할이 있다: {', '.join(unknown)} (역할은 {', '.join(ROLES)})")
    for name in ROLES:
        tools = cfg["roles"][name].get("tools") or []
        if not tools:
            warnings.append(f"{name} 역할에 일 툴이 없다")
        for t in tools:
            if t.startswith(H.BOARD_TOOL) or t in H.AGENT_TOOLS:
                problems.append(f"{name} 역할의 tools에 칠판 툴·Agent를 넣지 않는다(코드가 넣는다): {t}")
            elif "(" in t:
                problems.append(f"{name} 역할의 tools에는 툴 이름만 쓴다(경로·명령 규칙은 allow에): {t}")
    if "Skill" in (cfg["allow"] or []):
        warnings.append("allow의 Skill은 쓰지 않는다 — 스킬은 roles의 skills로 미리 넣는다")
    for rule in cfg["allow"] or []:
        if rule in READ_ONLY:
            warnings.append(f"allow의 {rule}(이름만)은 작업 폴더 밖까지 모두 허용한다 — 작업 폴더 안의 {rule}는 규칙 없이 된다")
        elif rule in BARE:
            warnings.append(f"allow의 {rule}(이름만)은 경로·명령 제한 없이 모두 허용한다 — {rule}(/경로) 같은 규칙으로 좁힐 수 있다")

    skills = sorted({s for name in ROLES for s in cfg["roles"][name].get("skills") or []} | set(cfg["skills"] or []))
    if skills and "project" not in cfg["setting_sources"]:
        problems.append("스킬을 쓰려면 setting_sources에 project가 있어야 한다(프로젝트 .claude/skills/를 읽는다)")
    for s in skills:
        path = relay.project / ".claude" / "skills" / s / "SKILL.md"
        if not path.is_file():
            problems.append(f"스킬이 없다: {path}")

    prompts: dict[str, str] = {}
    sizes: dict[str, tuple[int, int]] = {}
    for name in ROLES:
        common = (COMMON / f"{name}.md").read_text(encoding="utf-8").strip()
        path = relay.agent_file(name)
        mine = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if not mine:
            warnings.append(f"{name} 지시문의 프로젝트 쪽이 없다({path}) — 칠판 규칙만 들어간다")
        prompts[name] = common + ("\n\n" + mine if mine else "")
        sizes[name] = (len(common), len(mine))

    for task in (spec or {}).get("tasks", []):
        for ref in task.get("refs", []):
            if not (relay.project / ref).exists():
                warnings.append(f"{task['id']}의 refs가 프로젝트에 없다: {ref}")
    if cfg["allow"] is None:
        warnings.append("relay.json에 allow가 없어 역할 툴을 경로·명령 제한 없이 허용한다")
    if (relay.project / ".claude" / "settings.json").is_file() and "project" not in cfg["setting_sources"]:
        warnings.append("프로젝트에 .claude/settings.json이 있는데 setting_sources에 project가 없다 — "
                        "프로젝트 훅·권한이 걸리지 않는다")
    return Plan(relay, cfg, spec, prompts, sizes, problems, warnings)


def describe(p: Plan, models: dict, efforts: dict | None = None) -> list[str]:
    """점검 결과를 사람이 읽는 줄로. 감독이 시작할 때와 --dry-run에서 보여 준다."""
    r = p.relay
    out = [f"[준비 확인] 프로젝트(세션 cwd): {r.project}", f"  relay 폴더: {r.root}"]
    if p.spec:
        cfg = {**B.DEFAULT_CONFIG, **p.spec.get("config", {})}
        ids = [t["id"] for t in p.spec["tasks"]]
        out.append(f"  일 목록: {r.tasks.name} — 일 {len(ids)}개({', '.join(ids)}), review {', '.join(cfg['reviewers'])}, "
                   f"회차 한도 {cfg['max_rounds']}")
    if (r.board / B.BOARD_NAME).exists():
        board = B.load(r.board)
        view = B.summary(board, B.drain_on(r.board))
        new = [t["id"] for t in (p.spec or {}).get("tasks", []) if t["id"] not in board["tasks"]]
        more = f" 일 목록의 새 일 {len(new)}개({', '.join(new)})는 시작할 때 칠판에 더한다" if new else ""
        out.append(f"  칠판: {r.board} — 있다(S{view['session']}, {view['done']} done). 이어서 한다(--reset이면 새로 만든다)"
                   + more)
    else:
        out.append(f"  칠판: {r.board} — 아직 없다. 시작할 때 일 목록으로 만든다")
    src = p.cfg["setting_sources"]
    out.append(f"  읽을 설정: {src or '없음'}" + (" — 프로젝트 .claude/settings.json의 훅·권한과 .claude/skills/"
                                               if "project" in src else ""))
    out.append(f"  툴 묶음(세션 전체): {', '.join(p.tools())}")
    out.append(f"  허용 규칙(세션 전체, dontAsk): {', '.join(p.allowed())}")
    out.append(f"  메인 스킬 거르개: {p.cfg['skills'] if p.cfg['skills'] is not None else '없음(SDK 기본)'}")
    out.append("  백그라운드 서브에이전트: " + ("허용(relay.json background: true)" if p.cfg["background"]
                                         else "끔(CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 — 메인이 늘 기다린다)"))
    efforts = efforts if efforts is not None else p.efforts()
    out.append("  역할 나누기(PreToolUse): 메인 = " + " · ".join(H.MAIN_BOARD) + " · Agent(build|review)")
    for name in ROLES:
        role = p.cfg["roles"][name]
        common, mine = p.sizes[name]
        out.append(f"    {name} = {' · '.join(H.AGENT_BOARD[name])} + {' · '.join(role['tools'])}"
                   f" / 스킬 {', '.join(role.get('skills') or []) or '없음'} / maxTurns {role.get('max_turns') or '없음'}"
                   f" / 모델 {models.get(name) or '메인과 같음'} · effort {efforts.get(name) or '기본'}"
                   f" / 지시문 {common + mine}자(칠판 {common} + 프로젝트 {mine})")
    out.append(f"  메인 모델: {models.get('main') or 'CLI 기본값'} · effort {efforts.get('main') or '기본'}")
    out += [f"  주의: {w}" for w in p.warnings]
    out += [f"  문제: {x}" for x in p.problems]
    out.append("  점검 통과" if not p.problems else f"  문제 {len(p.problems)}개 — 고친 뒤 다시 본다")
    return out
