#!/usr/bin/env python3
"""dashboard.py — 칠판 현황을 브라우저로 본다. 칠판은 읽기만 한다(board.load · peek · read_log).

  python dashboard.py --board ../<프로젝트>-relay/board          # → http://127.0.0.1:8765
  python dashboard.py --board <칠판 폴더> --port 8800

- 페이지가 5초마다 /state(JSON)를 다시 읽는다. 감독 · 칠판 서버와 따로 도는 프로세스라, 감독이 도는 중에 켜고 꺼도 된다.
- 127.0.0.1에만 붙는다(칠판에는 프로젝트 내용이 들어 있다). 칠판 글은 textContent로만 그린다.
- 주소 끝에 #order-4,order-7을 붙이면 그 일의 회차별 기록을 연 채로 보인다.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import board as B

EVENTS = 80                 # 최근 기록을 몇 줄 보낼지
QUIET = ("bind",)           # 화면에 보이지 않는 기록(잡힌 단위에 agent_id를 묶는 줄)


def _qno(qid: str) -> int:
    m = re.search(r"\d+", qid)
    return int(m.group()) if m else 0


def _limit(log: list[dict]) -> dict | None:
    """감독이 사용 한도를 기다리는 중이면 그 한도. 마지막 limit_wait 뒤에 limit_resume이 없을 때다."""
    for e in reversed(log):
        if e["ev"] == "sup" and e.get("act") == "limit_resume":
            return None
        if e["ev"] == "sup" and e.get("act") == "limit_wait":
            return {"kind": e.get("kind"), "until": e.get("until"), "at": e["at"]}
    return None


def state(root: str | Path) -> dict:
    """화면에 그릴 칠판 현황 한 벌. 칠판을 바꾸지 않는다."""
    root = Path(root)
    if not (root / B.BOARD_NAME).exists():
        return {"ok": False, "error": f"칠판이 없다: {root}"}
    b = B.load(root)
    look = B.peek(root)
    tasks = []
    for tid, t in b["tasks"].items():
        last = t["rounds"][-1]
        tasks.append({"id": tid, "title": t["title"], "status": t["status"], "round": last["no"],
                      "units": last["units"], "depends_on": t["depends_on"],
                      "waiting": [d for d in t["depends_on"] if b["tasks"][d]["status"] != "done"],
                      "rounds": t["rounds"]})
    log = [e for e in B.read_log(root) if e["ev"] not in QUIET]
    mtime = (root / B.BOARD_NAME).stat().st_mtime
    return {"ok": True, "board": str(root),
            "now": datetime.now().isoformat(timespec="seconds"),
            "updated": datetime.fromtimestamp(mtime).isoformat(timespec="seconds"),
            "session": b["session"], "drain": look["drain"], "next": look["next"],
            "claims": [{"unit": k, **v} for k, v in sorted(b["claims"].items())],
            "tasks": tasks,
            "questions": sorted(({"id": qid, **q} for qid, q in b["questions"].items()), key=lambda q: _qno(q["id"])),
            "sessions": b["sessions"], "limit": _limit(log), "events": log[-EVENTS:]}


def make_server(root: str | Path, port: int) -> ThreadingHTTPServer:
    """127.0.0.1:port에 붙는 서버. port 0이면 빈 포트를 고른다(시험용)."""
    root = Path(root)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server 이름)
            if self.path == "/":
                self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
            elif self.path == "/state":
                try:
                    body = state(root)
                except Exception as exc:        # 칠판을 다시 쓰는 순간이면 다음 읽기에서 다시 한다
                    body = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                self._send(200, "application/json; charset=utf-8", json.dumps(body, ensure_ascii=False).encode("utf-8"))
            else:
                self._send(404, "text/plain; charset=utf-8", "없는 주소".encode("utf-8"))

        def _send(self, code: int, kind: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):     # 5초마다 찍히는 접속 줄은 버린다
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="칠판 현황을 브라우저로 본다(칠판은 읽기만 한다)")
    ap.add_argument("--board", required=True, help="칠판 폴더(board.json이 있는 곳)")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    root = Path(args.board).expanduser().resolve()
    if not (root / B.BOARD_NAME).exists():
        print(f"칠판이 없다: {root}", file=sys.stderr)
        return 1
    server = make_server(root, args.port)
    print(f"칠판 현황: http://127.0.0.1:{server.server_address[1]}  (칠판 {root}, 끄기 Ctrl+C)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


PAGE = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>칠판 현황</title>
<style>
:root {
  --bg: #f6f7f9; --panel: #ffffff; --line: #e3e6ea; --text: #1d2228; --muted: #67707b;
  --done: #1f8a4c; --build: #2563c9; --review: #7c4dcc; --asked: #b8730a; --paused: #4b6a88; --todo: #8a929c;
  --bad: #c43d3d; --chip: #eef1f4; --warnbg: #fff4e0; --infobg: #e8f0fd; --drainbg: #f1eafc;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14171b; --panel: #1c2026; --line: #2c323a; --text: #e6e9ed; --muted: #9aa3ad;
    --done: #4cc583; --build: #6ea2ff; --review: #b18cff; --asked: #f0a83a; --paused: #8fb0cf; --todo: #8a929c;
    --bad: #ff7a7a; --chip: #262b33; --warnbg: #3a2c12; --infobg: #172640; --drainbg: #2a2140;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
       font: 14px/1.5 -apple-system, "Apple SD Gothic Neo", "Noto Sans KR", "Malgun Gothic", sans-serif; }
code, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; }
header { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: baseline; justify-content: space-between;
         padding: 14px 20px; border-bottom: 1px solid var(--line); background: var(--panel); }
header h1 { font-size: 18px; margin: 0; }
header .sub { color: var(--muted); font-size: 12.5px; word-break: break-all; }
.live { color: var(--muted); font-size: 12.5px; white-space: nowrap; }
.dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: var(--done); margin-right: 6px; }
.dot.bad { background: var(--bad); }
main { padding: 16px 20px 40px; max-width: 1400px; margin: 0 auto; }
.banners { display: grid; gap: 8px; margin-bottom: 14px; }
.banner { padding: 10px 14px; border-radius: 8px; border: 1px solid var(--line); }
.banner.warn { background: var(--warnbg); border-color: var(--asked); }
.banner.info { background: var(--infobg); border-color: var(--build); }
.banner.drain { background: var(--drainbg); border-color: var(--review); }
.banner.bad { border-color: var(--bad); color: var(--bad); }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin-bottom: 16px; }
.card { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px; min-width: 0; }
.card .k { color: var(--muted); font-size: 12.5px; }
.card .v { font-size: 22px; font-weight: 650; margin-top: 2px; }
.card .d { color: var(--muted); font-size: 12.5px; margin-top: 4px; overflow-wrap: anywhere; }
.bar { height: 6px; background: var(--chip); border-radius: 3px; margin-top: 8px; overflow: hidden; }
.bar > i { display: block; height: 100%; background: var(--done); }
.grid { display: grid; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); gap: 16px; align-items: start; }
@media (max-width: 1000px) { .grid { grid-template-columns: minmax(0, 1fr); } }
section { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px; min-width: 0; }
section h2 { font-size: 15px; margin: 0 0 8px; }
section h2 small { color: var(--muted); font-weight: 400; margin-left: 6px; }
.task { border-top: 1px solid var(--line); }
.task:first-of-type { border-top: 0; }
.task summary { list-style: none; cursor: pointer; display: grid; gap: 4px 10px; padding: 8px 2px;
                grid-template-columns: 82px 96px minmax(0, 1fr); align-items: start; }
.task summary::-webkit-details-marker { display: none; }
.task summary:hover { background: var(--chip); }
.tid { font-weight: 650; }
.title { overflow-wrap: anywhere; }
.meta { grid-column: 3; color: var(--muted); font-size: 12.5px; overflow-wrap: anywhere; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px; font-weight: 600;
         color: #fff; white-space: nowrap; }
.s-done { background: var(--done); } .s-building { background: var(--build); } .s-reviewing { background: var(--review); }
.s-asked { background: var(--asked); } .s-paused { background: var(--paused); } .s-todo { background: var(--todo); }
.chip { display: inline-block; background: var(--chip); border-radius: 6px; padding: 0 6px; margin: 0 4px 2px 0;
        font-size: 12px; white-space: nowrap; }
.chip.working { outline: 1px solid var(--build); }
.chip.asked { outline: 1px solid var(--asked); }
.rounds { padding: 4px 0 12px 92px; }
@media (max-width: 700px) { .rounds { padding-left: 0; } .task summary { grid-template-columns: 70px 1fr; } .meta { grid-column: 1 / -1; } }
.round { border-left: 3px solid var(--line); padding: 4px 0 4px 10px; margin: 6px 0; }
.round h3 { font-size: 13px; margin: 0 0 4px; }
.row { margin: 3px 0; overflow-wrap: anywhere; }
.row .who { color: var(--muted); margin-right: 6px; }
.pass { color: var(--done); font-weight: 650; } .rework { color: var(--bad); font-weight: 650; }
ul.reasons { margin: 2px 0 4px; padding-left: 18px; }
.q { border-top: 1px solid var(--line); padding: 8px 2px; }
.q:first-of-type { border-top: 0; }
.q.open { background: var(--warnbg); border-radius: 8px; padding: 8px 10px; margin-bottom: 6px; border-top: 0; }
.q .head { display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; }
.q .text { margin-top: 3px; overflow-wrap: anywhere; }
.q .why { color: var(--muted); font-size: 12.5px; margin-top: 2px; overflow-wrap: anywhere; }
.q .rec { margin-top: 4px; overflow-wrap: anywhere; }
.q .rec b { color: var(--build); }
.q .ans { margin-top: 4px; overflow-wrap: anywhere; }
.q .ans b { color: var(--done); }
.muted { color: var(--muted); }
table.ev { width: 100%; border-collapse: collapse; }
table.ev td { border-top: 1px solid var(--line); padding: 5px 6px; vertical-align: top; overflow-wrap: anywhere; }
table.ev td.t { white-space: nowrap; color: var(--muted); width: 1%; }
table.ev td.w { white-space: nowrap; width: 1%; }
.stack { display: grid; gap: 16px; }
.scroll { max-height: 560px; overflow: auto; }
</style>
</head>
<body>
<header>
  <div><h1>칠판 현황</h1><div class="sub" id="board"></div></div>
  <div class="live"><span class="dot" id="dot"></span><span id="live">읽는 중…</span></div>
</header>
<main>
  <div class="banners" id="banners"></div>
  <div class="cards" id="cards"></div>
  <div class="grid">
    <section><h2>일 목록 <small>줄을 누르면 회차별 기록이 열린다</small></h2><div id="tasks"></div></section>
    <div class="stack">
      <section><h2>질문 <small id="qcount"></small></h2><div class="scroll" id="questions"></div></section>
      <section><h2>세션 한 줄</h2><div id="sessions"></div></section>
    </div>
  </div>
  <section style="margin-top:16px"><h2>최근 기록 <small>새것이 위</small></h2><div class="scroll"><table class="ev"><tbody id="events"></tbody></table></div></section>
</main>
<script>
const EVERY = 5000;
const STATUS = {done: "done", building: "build 중", reviewing: "review 차례", asked: "질문 중", paused: "멈춤(교대)", todo: "대기"};
const UNIT = {open: "열림", working: "도는 중", done: "끝", asked: "질문", paused: "멈춤"};
const NEXT = {dispatch: "보낼 단위가 있다", ask_human: "사람 답이 필요하다", wait: "도는 단위를 기다린다",
              session_handoff: "교대: 세션 한 줄을 남길 차례", stop: "멈춤", finish: "모두 done"};
const opened = new Set(decodeURIComponent(location.hash.slice(1)).split(",").filter(Boolean));  // #order-4,order-7 이면 열어 둔다
let lastBody = "";

function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") n.className = v; else if (k === "style") n.style.cssText = v; else n.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid === undefined || kid === null || kid === false) continue;
    n.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return n;
}
function hm(iso) { return iso ? iso.slice(11, 16) : ""; }
function mdhm(iso) { return iso ? iso.slice(5, 10).replace("-", "/") + " " + iso.slice(11, 16) : ""; }
function ago(iso, now) {
  if (!iso) return "";
  const s = Math.max(0, (new Date(now) - new Date(iso)) / 1000);
  if (s < 60) return Math.round(s) + "초";
  if (s < 3600) return Math.round(s / 60) + "분";
  return Math.floor(s / 3600) + "시간 " + Math.round((s % 3600) / 60) + "분";
}
function badge(status) { return el("span", {class: "badge s-" + status}, STATUS[status] || status); }

const SUP = {
  open: e => `${e.k}번째 메인 세션을 열었다`,
  reprompt: e => `메인에게 다시 보냈다 (next_action: ${e.action})` + (e.fixed ? " — " + e.fixed.join(", ") : ""),
  answer: e => `${e.qid} 사람 답을 칠판에 적었다`,
  auto_answer: e => `${e.qid} 사람 답이 ${e.after_s}초 동안 없어 추천을 그대로 적었다`,
  auto_hold: e => `${e.qid} — ${e.task}이 이 회차에 추천을 자동으로 ${e.autos}번 받고 또 물어 사람 답을 기다린다`,
  drain_on: e => `교대 표시를 켰다 (context ${e.percent}% ≥ ${e.threshold}%)`,
  drain_off: e => "교대 표시를 껐다",
  rotate: e => "세션 handoff를 받고 교대했다",
  threshold: e => `교대 문턱을 ${e.threshold}%로 정했다`,
  interrupt: e => `턴을 끊었다 — ${e.why}`,
  recover: e => `세션이 handoff 없이 끝나 정리했다 — ${e.why}`,
  wait_background: e => "백그라운드 보고를 기다린다",
  limit_wait: e => `사용 한도(${e.kind}) — ${e.until}까지 기다린다`,
  limit_resume: e => `사용 한도(${e.kind})가 풀려 이어 간다`,
  give_up: e => `멈춤 — ${e.why}`,
  finish: e => "finish — 모든 일이 done이라 끝냈다",
};
const EV = {
  claim: e => [`${e.task}/${e.role}`, `r${e.round} 단위를 잡았다 (get_task)`],
  handoff: e => [`${e.task}/build`, `r${e.round} ${e.status} — ${e.line}`],
  verdict: e => [`${e.task}/${e.role}`, `r${e.round} ${e.verdict} — ${e.line}`],
  merge: e => [e.task, `r${e.round} 합치기: ${e.result}` + (e.result === "pass" ? " → done"
                 : ` → r${e.next_round}` + (e.question ? ` (회차 한도, 사람에게 ${e.question})` : ""))],
  question: e => [`${e.task}/${e.role}`, `${e.qid} 질문 — ${e.line}`],
  answer: e => [e.task, `${e.qid} ${e.auto ? "답(추천을 자동으로 적음)" : "답"} — ${e.line}`],
  release: e => [`${e.task}/${e.role}`, `r${e.round} 단위를 풀었다 — ${e.why}`],
  refused: e => [e.tool, `거절 — ${e.error}`],
  session_open: e => [`S${e.s}`, "칠판 세션이 열렸다"],
  session_handoff: e => [`S${e.s}`, `세션 한 줄 — ${e.line}`],
  init: e => ["칠판", `만들었다 (일 ${(e.tasks || []).length}개)`],
  add: e => ["칠판", `일 ${(e.tasks || []).length}개를 더했다`],
  sup: e => ["감독", SUP[e.act] ? SUP[e.act](e) : e.act],
  hook: e => ["훅", `${e.hook || ""} ${e.act || ""}` + (e.tool ? ` (${e.tool})` : "")],
};
function describe(e) {
  const f = EV[e.ev];
  if (f) return f(e);
  const rest = Object.assign({}, e); delete rest.at; delete rest.s; delete rest.ev;
  return [e.ev, JSON.stringify(rest)];
}

function renderBanners(s) {
  const out = [];
  const open = s.questions.filter(q => q.answer === null);
  if (open.length) out.push(el("div", {class: "banner warn"},
    el("b", {}, `사람 답을 기다리는 질문 ${open.length}개 (${open.map(q => q.id).join(", ")})`),
    s.claims.length ? " — 도는 단위가 끝나면 감독 터미널(답>)에 뜬다" : " — 감독 터미널의 답>에서 답한다"));
  const autos = s.questions.filter(q => q.auto);
  if (autos.length) out.push(el("div", {class: "banner info"},
    el("b", {}, `사람이 보지 않은 답 ${autos.length}개 (${autos.map(q => q.id).join(", ")})`),
    " — 사람 답이 없어 추천을 그대로 적었다. 질문 칸에서 본다"));
  if (s.limit) out.push(el("div", {class: "banner info"},
    el("b", {}, `사용 한도(${s.limit.kind}) 기다리는 중`), ` — ${s.limit.until}까지 기다렸다가 감독이 이어 간다`));
  if (s.drain) out.push(el("div", {class: "banner drain"},
    el("b", {}, "교대 중"), " — 하던 단위만 끝내고 세션 한 줄을 남긴 뒤 새 세션으로 바꾼다"));
  if (s.next.action === "stop") out.push(el("div", {class: "banner bad"}, el("b", {}, "칠판: stop"), " — " + s.next.why));
  document.getElementById("banners").replaceChildren(...out);
}

function renderCards(s) {
  const done = s.tasks.filter(t => t.status === "done").length, total = s.tasks.length;
  const open = s.questions.filter(q => q.answer === null).length;
  const last = s.events.length ? s.events[s.events.length - 1] : null;
  let nextD = s.next.why || "";
  if (s.next.action === "dispatch") nextD = (s.next.units || []).map(u => `${u.task_id}/${u.role} r${u.round}`).join(", ");
  if (s.next.action === "ask_human") nextD = (s.next.questions || []).map(q => q.id).join(", ")
                                             + (s.claims.length ? " (도는 단위가 끝나면 묻는다)" : "");
  if (s.next.action === "wait") nextD = (s.next.working || []).join(", ");
  const card = (k, v, d, extra) => el("div", {class: "card"}, el("div", {class: "k"}, k), el("div", {class: "v"}, v),
                                       extra || null, d ? el("div", {class: "d"}, d) : null);
  document.getElementById("cards").replaceChildren(
    card("완료", `${done} / ${total}`, `남은 일 ${total - done}개`,
         el("div", {class: "bar"}, el("i", {style: `width:${total ? (100 * done / total).toFixed(1) : 0}%`}))),
    card("지금 도는 단위", String(s.claims.length),
         s.claims.length ? s.claims.map(c => `${c.unit} (${ago(c.at, s.now)}째)`).join(", ") : "없음"),
    card("칠판의 다음 답", s.next.action, (NEXT[s.next.action] || "") + (nextD ? " — " + nextD : "")),
    card("질문", `${open} 열림`, `모두 ${s.questions.length}개`),
    card("세션", `S${s.session.no}`, `${s.session.closed ? "닫힘" : "열림"} · 교대 표시 ${s.drain ? "켜짐" : "꺼짐"} · 세션 한 줄 ${s.sessions.length}개`),
    card("마지막 기록", last ? ago(last.at, s.now) + " 전" : "-", last ? describe(last).join(" ") : ""));
}

function unitChips(units) {
  return Object.entries(units).map(([role, st]) => el("span", {class: "chip " + st}, `${role}: ${UNIT[st] || st}`));
}

function renderRound(r, qs) {
  const rows = [];
  for (const h of r.handoffs) rows.push(el("div", {class: "row"},
    el("span", {class: "who"}, `build ${h.status} · ${mdhm(h.at)}`), h.line));
  for (const [role, v] of Object.entries(r.verdicts || {})) {
    rows.push(el("div", {class: "row"}, el("span", {class: "who"}, `${role} · ${mdhm(v.at)}`),
      el("span", {class: v.verdict}, v.verdict), " — ", v.line));
    if (v.reasons && v.reasons.length) rows.push(el("ul", {class: "reasons"}, v.reasons.map(x => el("li", {}, x))));
  }
  for (const q of qs) rows.push(el("div", {class: "row"}, el("span", {class: "who"}, `${q.id} · ${q.roles.join(",")}`),
    q.text, q.answer !== null ? el("div", {class: "muted"}, (q.auto ? "답(추천을 자동으로 적음): " : "답: ") + q.answer)
                              : el("div", {class: "muted"}, "답 기다림")));
  if (!rows.length) rows.push(el("div", {class: "row muted"}, "아직 기록이 없다"));
  const merge = r.merge ? ` · 합치기 ${r.merge}` : "";
  return el("div", {class: "round"}, el("h3", {}, `r${r.no}`, el("span", {class: "muted"}, merge), " ", unitChips(r.units)), rows);
}

function renderTasks(s) {
  const byTask = {};
  for (const q of s.questions) (byTask[q.task] = byTask[q.task] || []).push(q);
  const items = s.tasks.map(t => {
    const meta = [];
    if (t.status !== "done") meta.push(...unitChips(t.units));
    if (t.waiting.length) meta.push(el("span", {}, "앞 일 기다림: " + t.waiting.join(", ")));
    const last = t.rounds[t.rounds.length - 1];
    const lines = [...last.handoffs.map(h => [h.at, h.line]),
                   ...Object.values(last.verdicts || {}).map(v => [v.at, v.line])].sort();
    if (lines.length) meta.push(el("div", {}, lines[lines.length - 1][1]));
    const d = el("details", {class: "task", "data-id": t.id},
      el("summary", {},
        el("span", {class: "tid mono"}, t.id),
        el("span", {}, badge(t.status), " ", el("span", {class: "muted"}, `r${t.round}`)),
        el("span", {class: "title"}, t.title),
        el("div", {class: "meta"}, meta)),
      el("div", {class: "rounds"}, t.rounds.map(r => renderRound(r, (byTask[t.id] || []).filter(q => q.round === r.no)))));
    if (opened.has(t.id)) d.open = true;
    d.addEventListener("toggle", () => { d.open ? opened.add(t.id) : opened.delete(t.id); });
    return d;
  });
  document.getElementById("tasks").replaceChildren(...items);
}

function waitHint(q) {
  if (q.kind === "hands") return " (직접 한 뒤 답한다. 엔터로 넘어가지 않는다)";
  if (!q.recommend) return "";
  return q.kind === "decide" ? " (엔터 = 추천대로. 사람 답이 한동안 없으면 감독이 추천을 그대로 적는다)" : " (엔터 = 추천대로)";
}

function renderQuestions(s) {
  const open = s.questions.filter(q => q.answer === null);
  const done = s.questions.filter(q => q.answer !== null).reverse();
  const one = q => el("div", {class: "q" + (q.answer === null ? " open" : "")},
    el("div", {class: "head"}, el("b", {class: "mono"}, q.id), el("span", {class: "mono"}, `${q.task}/${q.roles.join(",")} r${q.round}`),
       el("span", {class: "muted"}, mdhm(q.at)), q.by === "board" ? el("span", {class: "chip asked"}, "회차 한도") : null,
       q.kind === "hands" ? el("span", {class: "chip asked"}, "사람이 직접 할 일") : null,
       q.auto ? el("span", {class: "chip working"}, "추천을 자동으로 적음") : null),
    el("div", {class: "text"}, q.text),
    q.why ? el("div", {class: "why"}, "왜 묻나: " + q.why) : null,
    q.recommend ? el("div", {class: "rec"}, el("b", {}, q.kind === "hands" ? "사람이 할 일: " : "AI 추천: "), q.recommend) : null,
    q.answer !== null ? el("div", {class: "ans"}, el("b", {}, q.auto ? "답(사람이 보지 않음): " : "답: "), q.answer,
                           el("span", {class: "muted"}, "  " + mdhm(q.answered_at)))
                      : el("div", {class: "ans muted"}, "답 기다림 — 감독 터미널의 답>" + waitHint(q)));
  document.getElementById("qcount").textContent = `열림 ${open.length} · 모두 ${s.questions.length}`;
  document.getElementById("questions").replaceChildren(...open.map(one), ...done.map(one));
}

function renderSessions(s) {
  const rows = s.sessions.slice().reverse().map(x => el("div", {class: "row"},
    el("span", {class: "who"}, `S${x.no} · ${mdhm(x.at)}${x.drain ? " · 교대" : ""}`), x.line));
  document.getElementById("sessions").replaceChildren(...(rows.length ? rows : [el("div", {class: "muted"}, "아직 없다")]));
}

function renderEvents(s) {
  const rows = s.events.slice().reverse().map(e => {
    const [who, what] = describe(e);
    return el("tr", {}, el("td", {class: "t"}, mdhm(e.at)), el("td", {class: "t"}, `S${e.s}`),
              el("td", {class: "w mono"}, who), el("td", {}, what));
  });
  document.getElementById("events").replaceChildren(...rows);
}

async function tick() {
  const dot = document.getElementById("dot"), live = document.getElementById("live");
  try {
    const res = await fetch("/state", {cache: "no-store"});
    const s = await res.json();
    if (!s.ok) throw new Error(s.error);
    document.getElementById("board").textContent = s.board;
    const body = JSON.stringify(Object.assign({}, s, {now: null}));
    if (body !== lastBody) {
      lastBody = body;
      renderBanners(s); renderTasks(s); renderQuestions(s); renderSessions(s); renderEvents(s);
    }
    renderCards(s);
    dot.className = "dot";
    live.textContent = `칠판 ${hm(s.updated)}에 바뀜 · ${hm(s.now)} 읽음 · 5초마다`;
  } catch (err) {
    dot.className = "dot bad";
    live.textContent = "읽지 못했다: " + err.message;
  }
}
tick();
setInterval(tick, EVERY);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
