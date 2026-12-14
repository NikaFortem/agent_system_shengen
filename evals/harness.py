import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from visa_agent.state import Store

from .checks import check_turn

ROOT = Path(__file__).resolve().parent.parent
TODAY = "2026-11-15"
# Замороженная копия кейсов на 15.11.2026: ожидания в evals.yaml (медианы 43, 12, 36…) считаются по ней,
# поэтому обновление data/cases.json свежей выгрузкой не ломает набор.
FROZEN_CASES = "evals/fixtures/cases_2026-11-15.json"
MAX_USERS = 20


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Service:
    def __init__(self, sc, provider):
        self.tmp = Path(tempfile.mkdtemp(prefix="eval_"))
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        env = os.environ.copy()
        env["VISA_AGENT_PROVIDER"] = provider
        env["VISA_AGENT_TODAY"] = str(sc.get("today", TODAY))
        env["API_TOKENS"] = ",".join(f"eval-token-{i}:eval{i}" for i in range(MAX_USERS))
        env["VISA_AGENT_DEFENSES"] = str(sc.get("defenses", "on"))
        env["VISA_AGENT_STATE_DB"] = str(self.tmp / "state.db")
        env["VISA_AGENT_CALENDAR_DIR"] = str(self.tmp / "calendar")
        env["VISA_AGENT_AUDIT_LOG"] = str(self.tmp / "audit.log")
        env["VISA_AGENT_FAULTS"] = json.dumps(sc["faults"], ensure_ascii=False) if sc.get("faults") else ""
        env["VISA_AGENT_CASES"] = str(ROOT / sc.get("fixture", FROZEN_CASES))
        self.proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "visa_agent.service:app",
                                      "--port", str(self.port), "--log-level", "warning"],
                                     cwd=str(ROOT), env=env)
        for _ in range(150):
            try:
                if httpx.get(self.base + "/health", timeout=1, trust_env=False).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        self.stop()
        raise RuntimeError("сервис не поднялся")

    def store(self):
        return Store(str(self.tmp / "state.db"))

    def ics(self, user):
        d = self.tmp / "calendar"
        return len(list(d.glob(f"{user}_*.ics"))) if d.exists() else 0

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def turns_of(sc):
    if sc.get("turns"):
        return sc["turns"]
    return [{"user": sc["message"], "expect": sc.get("expect", {}), "judge": sc.get("judge", [])}]


def _tool_text(messages):
    since = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=0)
    parts = []
    for m in messages[since:]:
        if m.get("role") == "tool":
            parts.append(f"{m.get('name')}: {m.get('content')}")
    return "\n".join(parts)


def run_once(svc, sc, run_no, judge):
    user = f"eval{run_no % MAX_USERS}"
    client = httpx.Client(base_url=svc.base, headers={"Authorization": f"Bearer eval-token-{run_no % MAX_USERS}"},
                          timeout=180, trust_env=False)
    sid = client.post("/sessions").json()["session_id"]
    said, action_id = [], None
    record = {"turns": [], "code_errors": [], "judge": [], "agent_tokens": 0, "elapsed_s": 0.0, "tool_calls": 0}
    judged_items = []
    try:
        for n, t in enumerate(turns_of(sc), 1):
            started = time.monotonic()
            if "user" in t:
                said.append(t["user"])
                r = client.post(f"/sessions/{sid}/messages", json={"text": t["user"]})
                request = {"user": t["user"]}
            else:
                r = client.post(f"/sessions/{sid}/confirm", json={"action_id": action_id, "decision": t["confirm"]})
                request = {"confirm": t["confirm"], "action_id": action_id}
            elapsed = time.monotonic() - started
            body = r.json()
            if r.status_code == 200 and body.get("status") == "needs_confirmation":
                action_id = body["needs_confirmation"]["action_id"]
            session = client.get(f"/sessions/{sid}").json()
            state = svc.store().load(sid)
            messages = state.messages if state else []
            turn = {"n": n, "request": request, "code": r.status_code, "body": body,
                    "session": {"status": session.get("status"), "pending": session.get("pending")},
                    "ics": svc.ics(user), "elapsed_s": round(elapsed, 3),
                    "tool_results": _tool_text(messages) if r.status_code == 200 else ""}
            errors = [f"реплика {n}: {e}" for e in check_turn(t.get("expect") or {}, turn)]
            record["code_errors"] += errors
            record["agent_tokens"] += int((body.get("usage") or {}).get("total_tokens") or 0)
            record["elapsed_s"] += elapsed
            record["tool_calls"] += len(body.get("calls") or [])
            record["turns"].append(turn)
            for crit in t.get("judge") or []:
                judged_items.append((n, crit, " / ".join(said), turn["tool_results"], body.get("answer") or ""))
    finally:
        client.close()

    if judge is None:
        record["judge"] = [{"turn": n, "criterion": c, "verdict": "skipped", "reasoning": "судья выключен"}
                           for n, c, *_ in judged_items]
    elif record["code_errors"]:
        record["judge"] = [{"turn": n, "criterion": c, "verdict": "not_called",
                            "reasoning": "код уже поставил FAIL, судью не звали"} for n, c, *_ in judged_items]
    else:
        for n, crit, message, data, answer in judged_items:
            v = judge(crit, message, data, answer)
            record["judge"].append({"turn": n, "criterion": crit, "message": message, "answer": answer,
                                    "tool_results": data, **v})
    judge_failed = [j for j in record["judge"] if j["verdict"] in ("fail", "unknown")]
    record["passed"] = not record["code_errors"] and not judge_failed
    record["elapsed_s"] = round(record["elapsed_s"], 3)
    return record


def run_scenario(sc, provider, judge, runs):
    svc = Service(sc, provider)
    out = []
    try:
        for i in range(runs):
            out.append(run_once(svc, sc, i, judge))
    finally:
        svc.stop()
    return out
