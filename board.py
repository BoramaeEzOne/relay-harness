#!/usr/bin/env python3
"""board.py — 칠판(board.json)의 규칙과 저장. MCP 없이 돈다.

board_server.py가 아래 툴 함수 8개를 같은 이름의 MCP 툴로 노출한다. 감독(supervisor.py)은
감독용 함수(peek · release_claims · close_session · note)를, 훅(hooks.py)은 훅용 함수(bind_agent · agent_units)를
바로 부른다. 감독용·훅용 함수는 MCP 툴이 아니다.

  - 칠판을 바꾸는 코드는 이 파일뿐이다. 에이전트는 제출(submit_*·raise_question)만 한다.
  - 일이 done이 되는 곳은 _merge() 한 군데다. 그 회차 review가 모두 pass일 때만.
  - 교대 표시는 파일 하나(drain.flag)다. 있으면 켜짐. 칠판은 읽기만 하고, 켜고 끄는 것은 감독이다.

명령줄(사람·감독용):
  python board.py init fake_tasks.json [--board 폴더] [--force]
  python board.py show [--board 폴더]
  python board.py drain on|off [--reason 글] [--board 폴더]
"""

from __future__ import annotations

import argparse
import copy
import functools
import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

BOARD_NAME = "board.json"   # 상태. 칠판이 통째로 다시 쓴다
LOG_NAME = "log.jsonl"      # 기록. 덧붙이기만 한다
DRAIN_NAME = "drain.flag"   # 교대 표시. 있으면 켜짐
LOCK_NAME = ".lock"

BUILD = "build"
DEFAULT_CONFIG = {
    "reviewers": ["review-1", "review-2", "review-3"],
    "max_rounds": 3,            # 이 회차까지는 rework를 자동으로 다시 돌린다. 넘으면 사람에게 묻는다
    "max_parallel_builds": 1,
    "line_max": 200,            # 한 줄의 길이 한도
}
ANSWER_MAX = 1000
DRAIN_MSG = "교대 중: 하던 단위만 끝내고 handoff 한 줄을 남긴 뒤 멈춘다. 새 단위는 시작하지 않는다."
# 질문 종류. decide: 값·규칙을 정해 달라(추천이 있으면 사람 답이 없을 때 감독이 추천을 그대로 적을 수 있다)
#           hands: 사람이 직접 해야 끝나는 일을 부탁한다(사람이 직접 답할 때까지 기다린다)
KINDS = ("decide", "hands")
AUTO_NOTE = "사람 답이 없어 감독이 추천을 그대로 적었다(사람이 본 답이 아니다)"
ASK = ("사람이 정할 것이 있으면 raise_question(kind='decide', recommend에 권하는 답 한 줄). "
       "사람이 직접 해야 끝나는 일(명령 돌리기 · 파일 넣기 · 권한 열기)이면 "
       "raise_question(kind='hands', recommend에 사람이 할 일 한 줄). ")
FINISH = {
    BUILD: ("끝나면 submit_handoff(status='done', line=한 줄). 교대 등으로 단위 사이에서 멈추면 "
            "status='paused', line에 '다음: …'. " + ASK + "메인에게는 돌아온 report 한 줄만 돌려준다."),
    "review": ("끝나면 submit_verdict(verdict='pass'|'rework', line=한 줄, reasons=[고칠 것 한 줄씩]). "
               + ASK + "메인에게는 돌아온 report 한 줄만 돌려준다."),
}
_ID = re.compile(r"[A-Za-z0-9_.-]+")
_NEXT = re.compile(r"(다음|next)\s*:", re.IGNORECASE)


class Refused(Exception):
    """규칙에 맞지 않는 호출. 칠판은 그대로 두고 이유를 돌려준다."""

    def __init__(self, error: str, **extra: Any) -> None:
        super().__init__(error)
        self.error = error
        self.extra = extra


# 저장 ---------------------------------------------------------------------------

def resolve_root(board: str | Path | None = None) -> Path:
    """칠판 폴더: 인자 → RELAY_BOARD_DIR → 이 파일 옆 board/."""
    if board:
        return Path(board).resolve()
    if os.environ.get("RELAY_BOARD_DIR"):
        return Path(os.environ["RELAY_BOARD_DIR"]).resolve()
    return Path(__file__).resolve().parent / "board"


_thread_lock = threading.Lock()


@contextmanager
def _locked(root: Path):
    """프로세스 사이 잠금. 세션이 바뀌어 서버 프로세스가 둘이 되어도 칠판은 한 번에 하나만 쓴다."""
    root.mkdir(parents=True, exist_ok=True)
    with _thread_lock, open(root / LOCK_NAME, "a+b") as fh:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:     # 다른 프로세스가 쥐고 있다. 조금 기다렸다 다시 해 본다
                    time.sleep(0.02)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read(root: Path) -> dict:
    path = root / BOARD_NAME
    if not path.exists():
        raise FileNotFoundError(f"칠판이 없다: {path} — 먼저 python board.py init <일 목록.json>")
    return json.loads(path.read_text(encoding="utf-8"))


def _write(root: Path, b: dict) -> None:
    """임시 파일에 쓰고 바꿔 끼운다. 쓰다가 죽어도 board.json이 반쯤 쓰인 채로 남지 않는다."""
    path = root / BOARD_NAME
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(b, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for _ in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:     # Windows: 다른 프로그램이 잠깐 열고 있으면 실패한다
            time.sleep(0.02)
    os.replace(tmp, path)


def _append_log(root: Path, rows: list[dict]) -> None:
    with open(root / LOG_NAME, "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def load(root: str | Path) -> dict:
    """칠판을 읽기만 한다(감독·테스트·show용)."""
    root = Path(root)
    if not (root / BOARD_NAME).exists():        # 없는 칠판 때문에 빈 폴더를 만들지 않는다
        return _read(root)
    with _locked(root):
        return _read(root)


def read_log(root: str | Path) -> list[dict]:
    path = Path(root) / LOG_NAME
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def drain_on(root: str | Path) -> bool:
    """교대 표시가 켜져 있나. 파일이 있으면 켜짐."""
    return (Path(root) / DRAIN_NAME).exists()


def set_drain(root: str | Path, on: bool, reason: str = "") -> None:
    """교대 표시를 켜고 끈다. 감독이나 사람이 쓴다. 칠판 툴은 이 파일을 읽기만 한다."""
    path = Path(root) / DRAIN_NAME
    if on:
        path.write_text(json.dumps({"at": _now(), "reason": reason}, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    else:
        path.unlink(missing_ok=True)


# 칠판 만들기 ----------------------------------------------------------------------

def _new_round(cfg: dict, no: int) -> dict:
    units = {BUILD: "open", **{rv: "open" for rv in cfg["reviewers"]}}
    return {"no": no, "units": units, "handoffs": [], "verdicts": {}, "merge": None}


def _new_task(item: dict, cfg: dict) -> dict:
    return {
        "title": item.get("title", item["id"]),
        "goal": item["goal"],
        "accept": list(item.get("accept", [])),
        "refs": list(item.get("refs", [])),
        "depends_on": list(item.get("depends_on", [])),
        "status": "todo",
        "rounds": [_new_round(cfg, 1)],
    }


def init_board(root: str | Path, spec: dict, force: bool = False) -> dict:
    """일 목록으로 새 칠판을 만든다. spec = {"config": {...}, "tasks": [{id, title, goal, accept, refs, depends_on}]}"""
    root = Path(root)
    cfg = {**DEFAULT_CONFIG, **spec.get("config", {})}
    reviewers = cfg["reviewers"]
    if not reviewers or len(set(reviewers)) != len(reviewers) or BUILD in reviewers:
        raise ValueError("reviewers: 겹치지 않는 이름 1개 이상, build는 쓸 수 없다")
    tasks: dict[str, dict] = {}
    for item in spec["tasks"]:
        tid = item["id"]
        if not _ID.fullmatch(tid) or tid in tasks:
            raise ValueError(f"task id가 잘못됐거나 겹친다: {tid}")
        tasks[tid] = _new_task(item, cfg)
    for tid, t in tasks.items():
        for dep in t["depends_on"]:
            if dep not in tasks:
                raise ValueError(f"depends_on에 없는 일이 있다: {tid} → {dep}")
    _check_no_cycle(tasks)
    b = {"version": 1, "config": cfg, "session": {"no": 1, "closed": False}, "sessions": [],
         "tasks": tasks, "claims": {}, "questions": {}}
    with _locked(root):
        if (root / BOARD_NAME).exists() and not force:
            raise FileExistsError(f"칠판이 이미 있다: {root / BOARD_NAME} (새로 만들려면 --force)")
        for name in (LOG_NAME, DRAIN_NAME):
            (root / name).unlink(missing_ok=True)
        _write(root, b)
        _append_log(root, [{"at": _now(), "s": 1, "ev": "init", "tasks": list(tasks)}])
    return b


def _check_no_cycle(tasks: dict) -> None:
    state: dict[str, str] = {}

    def visit(tid: str, path: list[str]) -> None:
        if state.get(tid) == "doing":
            raise ValueError("depends_on이 돈다: " + " → ".join(path + [tid]))
        if state.get(tid) == "done":
            return
        state[tid] = "doing"
        for dep in tasks[tid]["depends_on"]:
            visit(dep, path + [tid])
        state[tid] = "done"

    for tid in tasks:
        visit(tid, [])


# 툴 공통 ------------------------------------------------------------------------

def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _event(log: list, b: dict, ev: str, **fields: Any) -> None:
    row = {"at": _now(), "s": b["session"]["no"], "ev": ev}
    row.update({k: v for k, v in fields.items() if v is not None})
    log.append(row)


def _op(fn=None, *, opens_session: bool = True):
    """툴 함수 하나 = 잠금 안에서 읽기 → 세션 열기(필요하면) → 규칙 → 점검 → 쓰기.
    감독용 함수는 opens_session=False다. 닫힌 세션을 열지 않는다."""
    if fn is None:
        return functools.partial(_op, opens_session=opens_session)

    @functools.wraps(fn)
    def run(root: str | Path, *args: Any, **kwargs: Any) -> dict:
        root = Path(root)
        with _locked(root):
            b = _read(root)
            before = json.dumps(b, sort_keys=True)
            drain = drain_on(root)
            log: list[dict] = []
            if opens_session:
                _open_session_if_needed(b, drain, log)
            snapshot, kept = copy.deepcopy(b), len(log)
            try:
                out = {"ok": True, **fn(b, drain, log, *args, **kwargs)}
            except Refused as r:
                b = snapshot            # 거절이면 이 호출이 바꾼 것은 버린다
                del log[kept:]
                out = {"ok": False, "error": r.error, **r.extra}
                what = " ".join(str(a)[:40] for a in [*args, *kwargs.values()])
                _event(log, b, "refused", tool=fn.__name__, args=what, error=r.error)
            problems = _problems(b)
            if problems:
                raise RuntimeError("칠판 점검 실패(board.py 버그): " + "; ".join(problems))
            if json.dumps(b, sort_keys=True) != before:
                _write(root, b)
            if log:
                _append_log(root, log)
        out["drain"] = drain
        if drain:
            out["drain_msg"] = DRAIN_MSG
        return out
    return run


def _open_session_if_needed(b: dict, drain: bool, log: list) -> None:
    """세션이 닫힌 뒤 교대 표시가 꺼져 있으면, 이 호출이 새 세션의 첫 호출이다."""
    s = b["session"]
    if s["closed"] and not drain:
        s["no"] += 1
        s["closed"] = False
        _event(log, b, "session_open")


def _status(t: dict) -> str:
    r = t["rounds"][-1]
    if r["merge"] == "pass":
        return "done"
    if "asked" in r["units"].values():
        return "asked"
    return {"open": "todo", "working": "building", "paused": "paused", "done": "reviewing"}[r["units"][BUILD]]


def _refresh(b: dict) -> None:
    for t in b["tasks"].values():
        t["status"] = _status(t)


def _problems(b: dict) -> list[str]:
    """칠판이 스스로 맞는지 본다. 하나라도 어긋나면 쓰지 않고 멈춘다."""
    out: list[str] = []
    cfg = b["config"]
    working, asked = set(), set()
    for tid, t in b["tasks"].items():
        r = t["rounds"][-1]
        if t["status"] != _status(t):
            out.append(f"{tid} status {t['status']} != {_status(t)}")
        for role, state in r["units"].items():
            key = f"{tid}/{role}"
            if state == "working":
                working.add(key)
            if state == "asked":
                asked.add(key)
            if role != BUILD and state == "paused":
                out.append(f"{key}: review에는 paused가 없다")
            if role != BUILD and state in ("working", "done") and r["units"][BUILD] != "done":
                out.append(f"{key}: build handoff 전에 review가 {state}")
        if r["merge"] == "pass":
            verdicts = r["verdicts"]
            if set(verdicts) != set(cfg["reviewers"]) or any(v["verdict"] != "pass" for v in verdicts.values()):
                out.append(f"{tid}: review가 모두 pass가 아닌데 done")
        for old in t["rounds"][:-1]:
            if old["merge"] != "rework":
                out.append(f"{tid} r{old['no']}: 지난 회차가 rework로 끝나지 않았다")
    if working != set(b["claims"]):
        out.append(f"claims {sorted(b['claims'])} != working {sorted(working)}")
    if _working_builds(b) > cfg["max_parallel_builds"]:
        out.append("동시에 도는 build가 한도를 넘었다")
    pending = {f"{q['task']}/{role}" for q in b["questions"].values() if q["answer"] is None for role in q["roles"]}
    if pending != asked:
        out.append(f"열린 질문 {sorted(pending)} != asked {sorted(asked)}")
    return out


def _task(b: dict, task_id: str) -> dict:
    t = b["tasks"].get(task_id)
    if t is None:
        raise Refused(f"칠판에 없는 task_id: {task_id}")
    return t


def _check_role(b: dict, role: str) -> None:
    roles = [BUILD, *b["config"]["reviewers"]]
    if role not in roles:
        raise Refused(f"모르는 role: {role} (가능: {', '.join(roles)})")


def _line(b: dict, text: Any, field: str) -> str:
    """한 줄 규칙: 비어 있지 않고, 줄바꿈이 없고, line_max자 이하."""
    if not isinstance(text, str) or not text.strip():
        raise Refused(f"{field}: 비어 있다")
    s = text.strip()
    if "\n" in s or "\r" in s:
        raise Refused(f"{field}: 한 줄이어야 한다(줄바꿈 없음)")
    limit = b["config"]["line_max"]
    if len(s) > limit:
        raise Refused(f"{field}: {limit}자를 넘는다({len(s)}자)")
    return s


def _working_builds(b: dict) -> int:
    return sum(1 for key in b["claims"] if key.split("/", 1)[1] == BUILD)


def _deps_done(b: dict, t: dict) -> bool:
    return all(b["tasks"][d]["status"] == "done" for d in t["depends_on"])


def _open_questions(b: dict) -> list[dict]:
    return [{"id": qid, "task": q["task"], "roles": q["roles"], "text": q["text"], "why": q["why"],
             "recommend": q.get("recommend", ""),       # recommend · kind 칸이 생기기 전의 칠판에는 없다
             "kind": q.get("kind", "")}
            for qid, q in b["questions"].items() if q["answer"] is None]


def _autos(b: dict, task_id: str, rnd: int) -> int:
    """그 일의 그 회차에서 감독이 추천을 자동으로 적은 질문 수."""
    return sum(1 for q in b["questions"].values() if q["task"] == task_id and q["round"] == rnd and q.get("auto"))


def _question_ids(b: dict, task_id: str, role: str) -> list[str]:
    return [qid for qid, q in b["questions"].items()
            if q["task"] == task_id and role in q["roles"] and q["answer"] is None]


def _add_question(b: dict, task_id: str, roles: list[str], rnd: int, text: str, why: str, by: str,
                  recommend: str = "", kind: str = "") -> str:
    """recommend는 묻는 에이전트가 권하는 답 한 줄이다. 칠판이 올리는 질문(회차 한도)에는 없다.
    kind는 질문 종류(KINDS)다. 종류 없이 부른 질문은 ""로 남고, 자동으로 답이 적히지 않는다."""
    qid = f"Q{len(b['questions']) + 1}"
    b["questions"][qid] = {"task": task_id, "roles": list(roles), "round": rnd, "text": text, "why": why,
                           "recommend": recommend, "kind": kind, "by": by, "s": b["session"]["no"], "at": _now(),
                           "answer": None, "answered_at": None}
    return qid


def _dispatchable(b: dict) -> list[dict]:
    """지금 보낼 수 있는 단위. 같은 칠판이면 언제나 같은 목록이다(일 순서대로)."""
    cfg = b["config"]
    units: list[dict] = []
    for tid, t in b["tasks"].items():
        r = t["rounds"][-1]
        if t["status"] != "done" and r["units"][BUILD] == "done":
            units += [{"task_id": tid, "role": rv, "round": r["no"]}
                      for rv in cfg["reviewers"] if r["units"][rv] == "open"]
    slots = cfg["max_parallel_builds"] - _working_builds(b)
    for want in ("paused", "open"):             # 멈춘 build를 먼저 잇는다
        for tid, t in b["tasks"].items():
            r = t["rounds"][-1]
            if slots > 0 and r["units"][BUILD] == want and _deps_done(b, t):
                unit = {"task_id": tid, "role": BUILD, "round": r["no"]}
                if want == "paused":
                    unit["resume"] = True
                units.append(unit)
                slots -= 1
    return units


def _brief(b: dict, task_id: str, role: str) -> dict:
    """지시서. 지난 회차 rework 이유, 사람 답, 멈춘 자리(build) 또는 build handoff(review)를 싣는다."""
    t = b["tasks"][task_id]
    r = t["rounds"][-1]
    brief: dict[str, Any] = {"title": t["title"], "goal": t["goal"], "accept": t["accept"]}
    if t["refs"]:
        brief["refs"] = t["refs"]
    rework = [{"round": old["no"], "by": rv, "reasons": v["reasons"]}
              for old in t["rounds"][:-1] for rv, v in old["verdicts"].items() if v["verdict"] == "rework"]
    if rework:
        brief["rework"] = rework
    answers = []
    for qid, q in b["questions"].items():
        if q["task"] == task_id and q["answer"] is not None:
            row = {"id": qid, "q": q["text"], "a": q["answer"]}
            if q.get("recommend") and q["recommend"] != q["answer"]:    # 답이 '추천대로'처럼 추천을 가리킬 때 본다
                row["recommend"] = q["recommend"]
            if q.get("auto"):               # 사람이 한 답과 감독이 적은 추천을 서브에이전트가 가려 본다
                row["auto"] = AUTO_NOTE
            answers.append(row)
    if answers:
        brief["answers"] = answers
    released = [f"S{x['s']}: {x['why']}" for x in r.get("releases", []) if x["role"] == role]
    if released:                                # 지난 시도가 제출 없이 끝났다. 반쯤 한 흔적이 남았을 수 있다
        brief["released"] = released
    if role == BUILD:
        if r["handoffs"] and r["handoffs"][-1]["status"] == "paused":
            last = r["handoffs"][-1]
            brief["resume"] = {"line": last["line"], "session": last["s"]}
    else:
        brief["build_handoff"] = r["handoffs"][-1]["line"]
        if len(r["handoffs"]) > 1:
            brief["build_trail"] = [f"S{h['s']} {h['status']}: {h['line']}" for h in r["handoffs"]]
    return brief


def _reopen(r: dict, role: str) -> str:
    """멈췄던 단위를 다시 열 때의 상태. 이 회차에 멈춘 build handoff가 있으면 paused(이어서), 아니면 open."""
    paused = role == BUILD and bool(r["handoffs"]) and r["handoffs"][-1]["status"] == "paused"
    return "paused" if paused else "open"


def _merge(b: dict, task_id: str, log: list) -> str | None:
    """review가 다 모이면 합친다. 일이 done이 되는 곳은 여기 한 군데다."""
    cfg = b["config"]
    t = b["tasks"][task_id]
    r = t["rounds"][-1]
    if any(r["units"][rv] != "done" for rv in cfg["reviewers"]):
        return None
    if all(r["verdicts"][rv]["verdict"] == "pass" for rv in cfg["reviewers"]):
        r["merge"] = "pass"                     # → _status()가 done을 낸다
        _event(log, b, "merge", task=task_id, round=r["no"], result="pass", task_status="done")
        return "pass → done"
    r["merge"] = "rework"
    nxt = _new_round(cfg, r["no"] + 1)
    t["rounds"].append(nxt)
    if r["no"] < cfg["max_rounds"]:
        _event(log, b, "merge", task=task_id, round=r["no"], result="rework", next_round=nxt["no"])
        return f"rework → r{nxt['no']}"
    head = f"{task_id} r{r['no']}까지 rework — "
    tail = " — 고칠 방향을 알려 주시겠어요?"
    room = cfg["line_max"] - len(head) - len(tail)
    reasons = "; ".join(x for rv in cfg["reviewers"] for x in r["verdicts"][rv]["reasons"])
    if len(reasons) > room:
        reasons = reasons[:max(room - 1, 0)] + "…"
    qid = _add_question(b, task_id, [BUILD], nxt["no"], head + reasons + tail,
                        why=f"회차 한도 {cfg['max_rounds']}", by="board", kind="decide")    # 추천이 없어 사람을 기다린다
    nxt["units"][BUILD] = "asked"
    _event(log, b, "merge", task=task_id, round=r["no"], result="rework", next_round=nxt["no"], question=qid)
    return f"rework → r{nxt['no']}, 회차 한도라 사람에게 {qid}"


def _task_line(b: dict, tid: str, t: dict) -> str:
    r = t["rounds"][-1]
    head = f"{tid} {t['status']} r{r['no']}"
    status = t["status"]
    if status == "paused":
        return f"{head} — {r['handoffs'][-1]['line']}"
    if status == "asked":
        qids = [qid for qid, q in b["questions"].items() if q["task"] == tid and q["answer"] is None]
        return f"{head} — 질문 {', '.join(qids)}"
    if status == "reviewing":
        return head + " — " + " ".join(f"{rv}:{r['units'][rv]}" for rv in b["config"]["reviewers"])
    if status == "todo":
        waiting = [d for d in t["depends_on"] if b["tasks"][d]["status"] != "done"]
        if waiting:
            return f"{head} — 기다림: {', '.join(waiting)}"
        if len(t["rounds"]) > 1:
            reasons = [x for v in t["rounds"][-2]["verdicts"].values() if v["verdict"] == "rework" for x in v["reasons"]]
            more = f" 외 {len(reasons) - 1}개" if len(reasons) > 1 else ""
            return f"{head} — rework: {reasons[0]}{more}"
    return head


def summary(b: dict, drain: bool) -> dict:
    """칠판 요약: 일마다 한 줄. board 툴과 show 명령이 쓴다."""
    last = b["sessions"][-1] if b["sessions"] else None
    done = sum(1 for t in b["tasks"].values() if t["status"] == "done")
    return {
        "session": b["session"]["no"],
        "drain": drain,
        "last_session_handoff": f"S{last['no']}: {last['line']}" if last else None,
        "tasks": [_task_line(b, tid, t) for tid, t in b["tasks"].items()],
        "working": sorted(b["claims"]),
        "questions": [f"{q['id']} {q['task']}/{','.join(q['roles'])}: {q['text']}" for q in _open_questions(b)],
        "done": f"{done}/{len(b['tasks'])}",
    }


def _next(b: dict, drain: bool) -> dict:
    """next_action의 답. 같은 칠판이면 같은 답이다. 감독의 peek도 이것을 쓴다."""
    sno = b["session"]["no"]
    claims = sorted(b["claims"])
    if drain:
        if b["session"]["closed"]:
            return {"action": "stop", "why": f"교대 마침 — S{sno} handoff를 남겼다. 이 세션을 끝낸다"}
        if claims:
            return {"action": "wait", "working": claims,
                    "why": "교대 중 — 실행 중인 단위가 handoff를 남길 때까지 기다린다"}
        return {"action": "session_handoff", "why": "교대 중이고 실행 중인 단위가 없다 — 이 세션 한 줄을 남긴다"}
    units = _dispatchable(b)
    if units:
        return {"action": "dispatch", "units": units,
                "why": f"보낼 단위 {len(units)}개 — 서브에이전트에게 task_id와 role만 넘긴다"}
    questions = _open_questions(b)
    if questions:
        return {"action": "ask_human", "questions": questions, "why": "사람 답이 있어야 이어진다 — 답은 answer로 적는다"}
    if claims:
        return {"action": "wait", "working": claims, "why": "실행 중인 단위가 끝나기를 기다린다"}
    if all(t["status"] == "done" for t in b["tasks"].values()):
        return {"action": "finish", "why": f"일 {len(b['tasks'])}개가 모두 done이다"}
    left = [_task_line(b, tid, t) for tid, t in b["tasks"].items() if t["status"] != "done"]
    return {"action": "stop", "why": "보낼 단위도 질문도 없다: " + " / ".join(left)}


# 툴 8개 -------------------------------------------------------------------------

@_op
def next_action(b: dict, drain: bool, log: list) -> dict:
    """[메인] 지금 할 일 하나. 같은 칠판이면 같은 답이다."""
    return _next(b, drain)


@_op
def board(b: dict, drain: bool, log: list) -> dict:
    """[메인] 칠판 요약. 새 세션은 이것부터 읽는다."""
    return summary(b, drain)


@_op
def session_handoff(b: dict, drain: bool, log: list, line: str) -> dict:
    """[메인] 이 세션을 닫으며 한 줄을 남긴다. 실행 중인 단위가 있으면 거절한다."""
    line = _line(b, line, "line")
    s = b["session"]
    if s["closed"]:
        raise Refused(f"이미 handoff를 남기고 닫힌 세션: S{s['no']}")
    if b["claims"]:
        raise Refused("아직 실행 중인 단위가 있다 — 끝나기를 기다린다: " + ", ".join(sorted(b["claims"])),
                      working=sorted(b["claims"]))
    b["sessions"].append({"no": s["no"], "line": line, "at": _now(), "drain": drain})
    s["closed"] = True
    _event(log, b, "session_handoff", line=line)
    return {"session": s["no"], "next": "stop", "report": f"S{s['no']} handoff — {line}"}


@_op
def get_task(b: dict, drain: bool, log: list, task_id: str, role: str) -> dict:
    """[서브에이전트] 내 단위를 잡고 지시서를 받는다. 거절이면 stop과 report 한 줄을 준다."""
    try:
        t = _task(b, task_id)
        _check_role(b, role)
        r = t["rounds"][-1]
        state = r["units"][role]
        if drain:
            raise Refused("교대 중이라 새 단위를 시작하지 않는다")
        if t["status"] == "done":
            raise Refused("이미 done인 일이다")
        if state == "working":
            raise Refused("다른 에이전트가 이미 하고 있다")
        if state == "asked":
            raise Refused("사람 답을 기다린다: " + ", ".join(_question_ids(b, task_id, role)))
        if state == "done":
            raise Refused(f"이번 회차(r{r['no']})에 이미 끝난 단위다")
        if role == BUILD:
            waiting = [d for d in t["depends_on"] if b["tasks"][d]["status"] != "done"]
            if waiting:
                raise Refused("먼저 done이어야 하는 일: " + ", ".join(waiting))
            if _working_builds(b) >= b["config"]["max_parallel_builds"]:
                raise Refused("동시에 돌릴 수 있는 build 수가 찼다")
        elif r["units"][BUILD] != "done":
            raise Refused(f"이번 회차(r{r['no']}) build handoff가 아직 없다")
    except Refused as refused:
        refused.extra.setdefault("stop", True)
        refused.extra.setdefault("report", f"{task_id}/{role} 시작 안 함 — {refused.error}")
        raise
    resumed = state == "paused"
    r["units"][role] = "working"
    b["claims"][f"{task_id}/{role}"] = {"s": b["session"]["no"], "at": _now()}
    _refresh(b)
    _event(log, b, "claim", task=task_id, role=role, round=r["no"], resume=True if resumed else None)
    return {"task_id": task_id, "role": role, "round": r["no"], "session": b["session"]["no"],
            "brief": _brief(b, task_id, role), "finish_with": FINISH[BUILD if role == BUILD else "review"]}


@_op
def submit_handoff(b: dict, drain: bool, log: list, task_id: str, status: str, line: str) -> dict:
    """[build] build를 끝내거나(done) 단위 사이에서 멈춘다(paused). 일의 done은 정하지 못한다."""
    t = _task(b, task_id)
    if status not in ("done", "paused"):
        raise Refused("status: done(이 build를 마침) 또는 paused(단위 사이에서 멈춤). 일의 done은 review 뒤 칠판이 정한다")
    line = _line(b, line, "line")
    if status == "paused" and not _NEXT.search(line):
        raise Refused("paused line에는 이어서 할 자리를 '다음: …'으로 적는다")
    r = t["rounds"][-1]
    if r["units"][BUILD] != "working":
        raise Refused(f"get_task로 잡은 build가 아니다({task_id}/build 지금 {r['units'][BUILD]})")
    r["handoffs"].append({"status": status, "line": line, "s": b["session"]["no"], "at": _now()})
    r["units"][BUILD] = "done" if status == "done" else "paused"
    del b["claims"][f"{task_id}/{BUILD}"]
    _refresh(b)
    _event(log, b, "handoff", task=task_id, role=BUILD, round=r["no"], status=status, line=line)
    return {"task_status": t["status"], "report": f"{task_id}/build r{r['no']} {status} — {line}"}


@_op
def submit_verdict(b: dict, drain: bool, log: list, task_id: str, role: str, verdict: str, line: str,
                   reasons: list[str] | None = None) -> dict:
    """[review] 판정을 낸다. review가 다 모이면 칠판이 합친다."""
    t = _task(b, task_id)
    if role not in b["config"]["reviewers"]:
        raise Refused(f"review role이 아니다: {role} (가능: {', '.join(b['config']['reviewers'])})")
    if verdict not in ("pass", "rework"):
        raise Refused("verdict: pass 또는 rework. 사람이 정해야 하면 raise_question을 쓴다")
    line = _line(b, line, "line")
    reasons = [_line(b, x, "reasons 항목") for x in (reasons or [])]
    if verdict == "rework" and not reasons:
        raise Refused("rework면 고칠 것을 reasons에 한 줄씩 적는다 — 다음 회차 지시서에 그대로 실린다")
    r = t["rounds"][-1]
    if r["units"][role] != "working":
        raise Refused(f"get_task로 잡은 review가 아니다({task_id}/{role} 지금 {r['units'][role]})")
    r["verdicts"][role] = {"verdict": verdict, "line": line, "reasons": reasons,
                           "s": b["session"]["no"], "at": _now()}
    r["units"][role] = "done"
    del b["claims"][f"{task_id}/{role}"]
    _event(log, b, "verdict", task=task_id, role=role, round=r["no"], verdict=verdict, line=line)
    merged = _merge(b, task_id, log)
    _refresh(b)
    report = f"{task_id}/{role} r{r['no']} {verdict} — {line}"
    if merged:
        report += f" | 합치기: {merged}"
    return {"merged": merged, "task_status": t["status"], "report": report}


@_op
def raise_question(b: dict, drain: bool, log: list, task_id: str, role: str, question: str, why: str = "",
                   recommend: str = "", kind: str = "") -> dict:
    """[서브에이전트] 사람에게 묻고 멈춘다. 같은 일에 같은 질문이 열려 있으면 그 번호를 쓴다.
    recommend는 묻는 에이전트가 권하는 답 한 줄이다(없어도 된다). 감독이 질문 아래에 보인다.
    kind는 질문 종류다(KINDS). decide(값·규칙을 정해 달라)는 사람이 엔터만 치면 추천이 답이 되고, 사람 답이 한동안
    없으면 감독이 추천을 그대로 적는다. hands(사람이 직접 해야 끝나는 일)는 사람이 직접 답할 때까지 기다리고,
    recommend에는 사람이 할 일을 적는다. 종류 없이("") 부르면 엔터로는 받지만 자동으로 적지는 않는다."""
    t = _task(b, task_id)
    _check_role(b, role)
    q = _line(b, question, "question")
    if not q.endswith(("?", "？")):
        raise Refused("question: 물음표로 끝나는 한 줄이다(답을 정하는 문장이 아니다)")
    why = _line(b, why, "why") if why and why.strip() else ""
    recommend = _line(b, recommend, "recommend") if recommend and recommend.strip() else ""
    if recommend.endswith(("?", "？")):
        raise Refused("recommend: 사람이 그대로 답으로 쓸 문장이다(되묻지 않고 권하는 답을 적는다)")
    if kind not in ("", *KINDS):
        raise Refused("kind: decide(값·규칙을 정해 달라) 또는 hands(사람이 직접 해야 끝나는 일을 부탁한다)")
    r = t["rounds"][-1]
    key = f"{task_id}/{role}"
    if r["units"][role] != "working":
        raise Refused(f"get_task로 잡은 단위에서만 묻는다({key} 지금 {r['units'][role]})")
    qid = next((i for i, x in b["questions"].items()
                if x["task"] == task_id and x["answer"] is None and x["text"] == q), None)
    if qid:
        old = b["questions"][qid]
        old["roles"].append(role)
        if recommend and not old.get("recommend"):      # 먼저 물은 쪽의 추천을 그대로 둔다
            old["recommend"] = recommend
        if kind == "hands" or (kind and not old.get("kind")):   # 한쪽이라도 사람 손이 필요하다고 하면 그쪽을 따른다
            old["kind"] = kind
    else:
        qid = _add_question(b, task_id, [role], r["no"], q, why, by=role, recommend=recommend, kind=kind)
    r["units"][role] = "asked"
    del b["claims"][key]
    _refresh(b)
    _event(log, b, "question", task=task_id, role=role, round=r["no"], qid=qid, line=q)
    return {"question_id": qid, "task_status": t["status"], "report": f"{key} r{r['no']} 질문 {qid} — {q}"}


@_op
def answer(b: dict, drain: bool, log: list, question_id: str, text: str, auto: bool = False) -> dict:
    """[메인] 사람이 한 답을 적는다. 그 질문으로 멈춘 단위가 다시 열린다.
    auto는 감독만 쓴다(MCP 툴에는 없다): 사람 답이 없어 추천을 그대로 적는다. 추천이 있는 '정할 것'(kind=decide)
    질문에만 되고, 질문에 auto 표시가 남아 다음 지시서 · 대시보드 · 끝 보고에서 사람 답과 가려 보인다."""
    q = b["questions"].get(question_id)
    if q is None:
        raise Refused(f"칠판에 없는 질문: {question_id}")
    if q["answer"] is not None:
        raise Refused(f"이미 답이 있는 질문: {question_id}")
    if not isinstance(text, str) or not text.strip():
        raise Refused("text: 비어 있다")
    if len(text.strip()) > ANSWER_MAX:
        raise Refused(f"text: {ANSWER_MAX}자를 넘는다")
    if auto:
        if q.get("kind") != "decide" or not q.get("recommend"):
            raise Refused("auto: 추천이 있는 '정할 것'(kind=decide) 질문만 추천을 자동으로 적는다")
        if text.strip() != q["recommend"]:
            raise Refused("auto: 추천 답을 그대로 적는다")
        q["auto"] = True
    q["answer"] = text.strip()
    q["answered_at"] = _now()
    r = b["tasks"][q["task"]]["rounds"][-1]
    for role in q["roles"]:
        r["units"][role] = _reopen(r, role)
    _refresh(b)
    _event(log, b, "answer", task=q["task"], qid=question_id, line=q["answer"][:80], auto=True if auto else None)
    roles = ",".join(q["roles"])
    how = "추천을 자동으로 적음" if auto else "답 기록"
    return {"task_status": b["tasks"][q["task"]]["status"],
            "report": f"{question_id} {how} — {q['task']}/{roles} 다시 보낼 수 있다"}


# 감독용 (MCP 툴 아님) --------------------------------------------------------------
# supervisor.py만 부른다. 닫힌 세션을 열지 않는다(opens_session=False).

def peek(root: str | Path) -> dict:
    """[감독] next_action이 지금 낼 답과 감독이 볼 칸을 본다. 아무것도 쓰지 않고, 세션도 열지 않는다.
    열린 질문에는 autos(그 일의 그 회차에서 추천을 자동으로 적은 횟수)를 붙인다. 감독이 자동 한도를 볼 때 쓴다."""
    root = Path(root)
    b = load(root)
    drain = drain_on(root)
    questions = _open_questions(b)
    for q in questions:
        q["autos"] = _autos(b, q["task"], b["questions"][q["id"]]["round"])
    return {"next": _next(b, drain), "session": b["session"]["no"], "closed": b["session"]["closed"],
            "drain": drain, "working": sorted(b["claims"]), "questions": questions}


@_op(opens_session=False)
def release_claims(b: dict, drain: bool, log: list, why: str) -> dict:
    """[감독] 잡힌 단위를 모두 푼다. 세션이 handoff 없이 끝났거나 서브에이전트가 제출 없이 끝났을 때 쓴다.
    build는 이 회차에 멈춘 handoff가 있으면 paused(이어서), 없으면 open으로, review는 open으로 돌아간다.
    그 이유는 다음 지시서의 released에 실린다."""
    why = _line(b, why, "why")
    released = []
    for key, claim in sorted(b["claims"].items()):
        tid, role = key.split("/", 1)
        r = b["tasks"][tid]["rounds"][-1]
        r["units"][role] = _reopen(r, role)
        r.setdefault("releases", []).append({"role": role, "s": claim["s"], "why": why, "at": _now()})
        _event(log, b, "release", task=tid, role=role, round=r["no"], claimed_in=claim["s"], why=why,
               agent=claim.get("agent"))
        released.append(key)
    b["claims"] = {}
    _refresh(b)
    return {"released": released, "report": f"풀린 단위 {len(released)}개: {', '.join(released) or '없음'}"}


@_op(opens_session=False)
def close_session(b: dict, drain: bool, log: list, line: str) -> dict:
    """[감독] 메인 세션이 handoff 없이 끝났을 때 칠판 세션을 대신 닫는다. 잡힌 단위는 먼저 release_claims로 푼다."""
    line = _line(b, line, "line")
    s = b["session"]
    if s["closed"]:
        raise Refused(f"이미 닫힌 세션: S{s['no']}")
    if b["claims"]:
        raise Refused("잡힌 단위가 남아 있다 — 먼저 release_claims: " + ", ".join(sorted(b["claims"])))
    b["sessions"].append({"no": s["no"], "line": line, "at": _now(), "drain": drain, "by": "sup"})
    s["closed"] = True
    _event(log, b, "session_close", line=line, by="sup")
    return {"session": s["no"], "report": f"S{s['no']} 감독이 닫음 — {line}"}


@_op(opens_session=False)
def add_tasks(b: dict, drain: bool, log: list, spec: dict) -> dict:
    """[감독] 일 목록에 있는데 칠판에 없는 일을 더한다. 칠판에 있던 일은 일 목록에서 바뀌었어도 그대로 둔다.
    새 일의 depends_on은 칠판에 있던 일이나 함께 더하는 일이어야 한다. 설정(config)은 칠판 것을 쓴다."""
    new: dict[str, dict] = {}
    for item in spec.get("tasks", []):
        tid = item["id"]
        if tid in b["tasks"]:
            continue
        if not _ID.fullmatch(tid) or tid in new:
            raise Refused(f"task id가 잘못됐거나 겹친다: {tid}")
        new[tid] = _new_task(item, b["config"])
    merged = {**b["tasks"], **new}
    for tid, t in new.items():
        missing = [d for d in t["depends_on"] if d not in merged]
        if missing:
            raise Refused(f"depends_on에 없는 일이 있다: {tid} → {', '.join(missing)}")
    try:
        _check_no_cycle(merged)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    b["tasks"].update(new)
    _refresh(b)
    if new:
        _event(log, b, "add", tasks=list(new))
    return {"added": list(new), "report": f"새 일 {len(new)}개: {', '.join(new) or '없음'}"}


def note(root: str | Path, act: str, ev: str = "sup", **fields: Any) -> None:
    """[감독·훅] 한 일을 기록(log.jsonl)에 한 줄 덧붙인다(감독은 "ev": "sup", 훅은 "ev": "hook").
    board.json은 바꾸지 않는다."""
    root = Path(root)
    with _locked(root):
        row = {"at": _now(), "s": _read(root)["session"]["no"], "ev": ev, "act": act}
        row.update({k: v for k, v in fields.items() if v is not None})
        _append_log(root, [row])


# 훅용 (MCP 툴 아님) ----------------------------------------------------------------
# hooks.py만 부른다. 서브에이전트 안에서 불린 툴 훅에는 agent_id가 실린다. 그것으로 잡힌 단위의 주인을 정한다.

@_op(opens_session=False)
def bind_agent(b: dict, drain: bool, log: list, agent_id: str, task_id: str, role: str) -> dict:
    """[훅] get_task로 잡힌 단위에 그 서브에이전트의 agent_id를 묶는다. get_task 뒤 PostToolUse 훅이 부른다.
    주인은 잡힌 단위(claims)에 붙는다. 그래서 단위가 제출되거나 풀리면 묶음도 같이 사라진다."""
    key = f"{task_id}/{role}"
    claim = b["claims"].get(key)
    if claim is None:
        raise Refused(f"잡힌 단위가 아니다: {key}")
    if claim.get("agent") not in (None, agent_id):
        raise Refused(f"다른 서브에이전트에 묶인 단위다: {key}")
    claim["agent"] = agent_id
    _event(log, b, "bind", unit=key, agent=agent_id)
    return {"unit": key}


def agent_units(root: str | Path, agent_id: str) -> list[str]:
    """[훅] 이 서브에이전트(agent_id)에 묶여 지금 잡혀 있는 단위. 읽기만 한다."""
    return sorted(key for key, claim in load(root)["claims"].items() if claim.get("agent") == agent_id)


# 명령줄 -------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--board", help="칠판 폴더 (기본: RELAY_BOARD_DIR 또는 이 파일 옆 board/)")
    ap = argparse.ArgumentParser(description="칠판 명령줄 — 사람·감독용. 에이전트는 MCP 툴을 쓴다.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", parents=[common], help="일 목록 JSON으로 칠판을 새로 만든다")
    p.add_argument("spec")
    p.add_argument("--force", action="store_true", help="있는 칠판·기록·교대 표시를 지우고 새로 만든다")
    sub.add_parser("show", parents=[common], help="칠판 요약을 본다")
    p = sub.add_parser("drain", parents=[common], help="교대 표시를 켜고 끈다")
    p.add_argument("state", choices=["on", "off"])
    p.add_argument("--reason", default="")
    args = ap.parse_args(argv)
    root = resolve_root(args.board)
    try:
        if args.cmd == "init":
            spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
            b = init_board(root, spec, force=args.force)
            print(f"칠판을 만들었다: {root / BOARD_NAME} (일 {len(b['tasks'])}개)")
        elif args.cmd == "show":
            print(json.dumps(summary(load(root), drain_on(root)), ensure_ascii=False, indent=2))
        else:
            set_drain(root, args.state == "on", args.reason)
            print(f"교대 표시 {'켬' if args.state == 'on' else '끔'}: {root / DRAIN_NAME}")
    except (OSError, ValueError, KeyError) as exc:
        print(f"board.py {args.cmd}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
