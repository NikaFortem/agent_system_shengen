import copy
import json
import time
import uuid
from collections import defaultdict, deque
from datetime import date

import os

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import tools as toolmod
from .agent import Agent, ModelUnavailable, PendingConfirmation
from .config import load_config
from . import tracing
from .tracing import Collector
from .security import clean_answer, ensure_case_sources, ensure_widening_note
from .state import ConflictError, Store
from .tools import Session

CFG = load_config()
STORE = Store(CFG["data"]["state_db"])
tracing.purge(CFG, STORE.purge_expired())           # срок хранения: старые сессии и их trace удаляются при старте
HITS = defaultdict(deque)


def _tokens():
    """Токен → пользователь. Из .env: API_TOKENS="token1:user1,token2:user2"; иначе демо-токены из config.yaml."""
    raw = os.environ.get("API_TOKENS", "").strip()
    if raw:
        pairs = [p.split(":", 1) for p in raw.split(",") if ":" in p]
        return {t.strip(): u.strip() for t, u in pairs}
    return dict(CFG["service"].get("demo_tokens") or {})


TOKENS = _tokens()
RUN_STALE_S = 120          # «running» старше этого считаем зависшим после падения сервиса


def _auth(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Нужен заголовок Authorization: Bearer <токен>")
    user = TOKENS.get(authorization[len("Bearer "):].strip())
    if not user:
        raise HTTPException(401, "Неизвестный токен")
    return user


def _error(status, code, message, request_id):
    return JSONResponse(status_code=status,
                        content={"status": "error", "code": code, "message": message, "request_id": request_id})


def _expire_pending(st):
    """Просроченная карточка: действие не выполняем, а в историю кладём результат вызова,
    чтобы вызов инструмента не остался без ответа (иначе модель следующий запрос не примет)."""
    if not st.pending or st.pending["expires_at"] >= time.time():
        return False
    last = st.messages[-1] if st.messages else {}
    for call in last.get("tool_calls") or []:
        st.messages.append({"role": "tool", "tool_call_id": call["id"], "name": call["name"],
                            "content": json.dumps({"cancelled": True, "message": "Срок карточки истёк, действие не выполнено"},
                                                  ensure_ascii=False)})
    st.pending = None
    st.status = "idle"
    return True


def _drop_unanswered(st):
    answered = {m.get("tool_call_id") for m in st.messages if m.get("role") == "tool"}
    while st.messages and st.messages[-1].get("role") == "assistant" and any(
            c["id"] not in answered for c in st.messages[-1].get("tool_calls") or []):
        st.messages.pop()


def _lock(st):
    """Ставит status=running. Второй запрос в ту же сессию получит 409."""
    if st.status == "running" and time.time() - st.updated_at < RUN_STALE_S:
        raise HTTPException(409, "В этой сессии уже идёт запрос, подождите ответа")
    if st.status == "running":
        _drop_unanswered(st)
    v = st.version
    st.status = "running"
    STORE.save(st, v)
    return st.version


def _rate(user):
    now = time.time()
    q = HITS[user]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= CFG["service"].get("rate_limit_per_min", 10):
        raise HTTPException(429, "Слишком много запросов, подождите минуту")
    q.append(now)


def _faults():
    spec = CFG["service"].get("faults") or ""
    if not spec:
        return {}
    try:
        return json.loads(spec)
    except json.JSONDecodeError:
        return {}


def _owned(sid, user):
    st = STORE.load(sid)
    if not st or st.user_id != user:
        raise HTTPException(404, "Сессия не найдена")
    return st


def _tool_text(messages):
    return " ".join(m["content"] for m in messages if m.get("role") == "tool")


def _calendar(messages):
    for m in reversed(messages):
        if m.get("role") == "tool" and m.get("name") == "add_visa_timeline_to_calendar":
            r = json.loads(m["content"])
            if isinstance(r, dict) and r.get("file"):
                return r["file"]
    return None


def _action_result(messages):
    for m in reversed(messages):
        if m.get("role") == "tool" and m.get("name") == "add_visa_timeline_to_calendar":
            result = json.loads(m["content"])
            return result if isinstance(result, dict) else {}
    return {}


def _collector():
    """trace-callback для агента; формат шагов — visa_agent/tracing.py."""
    col = Collector(CFG)
    return col, col.steps


def _record(request_id, user, sid, result, col, **extra):
    """Журнал запроса + отдельный файл trace с итогом по токенам, рублям и времени."""
    rec = {"request_id": request_id, "user": user, "session": sid, "result": result,
           "totals": col.totals(), **extra, "trace": col.steps}
    _journal(rec)
    tracing.write(CFG, sid, {"ts": time.time(), **rec})
    return rec["totals"]


def _today():
    t = CFG["agent"].get("today")
    return date.fromisoformat(str(t)) if t else date.today()


def _checkpoints(st, version):
    ver = [version]

    def save(messages):
        st.messages = messages
        STORE.save(st, ver[0])
        ver[0] = st.version
    return save, ver


def _build(st, trace):
    agent = Agent(CFG, Session(user_id=st.user_id, today=_today()), trace=trace)
    if st.messages:
        agent.messages = st.messages
    agent._fails = {}
    return agent


def _executed(steps):
    return [s["tool"] for s in steps if s["kind"] == "tool" and s["result"] == "ok"]


def _attempted(steps):
    return [s["tool"] for s in steps if s["kind"] == "tool"]


def _ask_confirmation(st, agent, card, steps, request_id):
    action_id = "a_" + uuid.uuid4().hex[:8]
    call = agent.messages[-1]["tool_calls"][0]
    st.pending = {"action_id": action_id, "tool": call["name"], "args": call["arguments"],
                  "card": card, "expires_at": time.time() + CFG["security"].get("confirm_ttl_s", 900)}
    st.status = "awaiting_confirmation"
    st.messages = agent.messages
    st.step += 1
    return {"request_id": request_id, "status": "needs_confirmation",
            "needs_confirmation": {"action_id": action_id, "tool": call["name"],
                                   "args": call["arguments"], "card": card,
                                   "expires_at": st.pending["expires_at"]},
            "calls": _attempted(steps), "executed": _executed(steps), "pending": st.pending, "trace": steps,
            "usage": agent.usage}


def _finish(answer, steps, defenses, tool_text):
    removed = []
    if defenses:
        answer = ensure_case_sources(answer, tool_text)
        answer = ensure_widening_note(answer, tool_text)
        answer, removed, _ = clean_answer(answer, tool_text)
    return answer, removed


app = FastAPI(title="Шенген-аналитика")


CODES = {401: "unauthorized", 404: "not_found", 409: "conflict", 422: "bad_request", 429: "rate_limited"}


def _journal(record):
    """Журнал запросов: request_id, пользователь, сессия, итог, вызванные инструменты."""
    path = CFG["data"]["audit_log"]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), **record}, ensure_ascii=False, default=str) + "\n")


@app.exception_handler(HTTPException)
def _http_error(request, exc):
    """Все ошибки в одном формате: status, code, понятный текст и request_id. Без stack trace."""
    rid = "r_" + uuid.uuid4().hex[:10]
    _journal({"request_id": rid, "path": request.url.path, "error": exc.status_code, "message": str(exc.detail)})
    return JSONResponse(status_code=exc.status_code,
                        content={"status": "error", "code": CODES.get(exc.status_code, "error"),
                                 "message": str(exc.detail), "detail": str(exc.detail), "request_id": rid})


@app.exception_handler(ConflictError)
def _conflict(request, exc):
    rid = "r_" + uuid.uuid4().hex[:10]
    return JSONResponse(status_code=409, content={"status": "error", "code": "conflict", "request_id": rid,
                                                  "message": "Сессия изменилась параллельным запросом, повторите"})


class Message(BaseModel):
    text: str = Field("")


class Decision(BaseModel):
    action_id: str
    decision: str = "approve"


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/sessions", status_code=201)
def create_session(user=Depends(_auth)):
    sid = "s_" + uuid.uuid4().hex[:12]
    STORE.create(sid, user)
    return {"session_id": sid}


@app.get("/sessions/{sid}")
def get_session(sid: str, user=Depends(_auth)):
    st = _owned(sid, user)
    history = [{"role": m["role"], "content": m.get("content")}
               for m in st.messages if m["role"] in ("user", "assistant") and m.get("content")]
    return {"session_id": sid, "user_id": st.user_id, "status": st.status,
            "step": st.step, "pending": st.pending, "history": history}


@app.post("/sessions/{sid}/messages")
def post_message(sid: str, body: Message, request: Request, user=Depends(_auth),
                 idempotency_key: str = Header(None)):
    st = _owned(sid, user)
    _rate(user)
    request_id = "r_" + uuid.uuid4().hex[:10]
    if idempotency_key and idempotency_key in st.idem:
        return st.idem[idempotency_key]                 # повтор: агента второй раз не запускаем
    if _expire_pending(st):
        STORE.save(st, st.version)
    if st.pending:
        raise HTTPException(409, "Сначала подтвердите или отклоните действие")
    text = (body.text or "").strip()
    if not text or len(text) > CFG["service"].get("max_message_chars", 2000):
        raise HTTPException(422, "Пустой текст или длиннее лимита")

    before = copy.deepcopy(st.messages)
    version = _lock(st)
    toolmod.FAULTS.clear()
    toolmod.FAULTS.update(copy.deepcopy(_faults()))
    trace, steps = _collector()
    agent = _build(st, trace)
    agent.raise_on_model_error = True
    agent.checkpoint, ver = _checkpoints(st, version)
    try:
        answer = agent.ask(text)
    except ModelUnavailable:
        st.status = "idle"
        st.messages = before
        STORE.save(st, ver[0])
        _record(request_id, user, sid, "model_unavailable", trace)
        return _error(503, "model_unavailable", "Сервис временно недоступен, попробуйте через минуту", request_id)
    except PendingConfirmation as p:
        resp = _ask_confirmation(st, agent, p.card, steps, request_id)
        action_id = st.pending["action_id"]
        if idempotency_key:
            st.idem[idempotency_key] = resp
        STORE.save(st, ver[0])
        resp["cost"] = _record(request_id, user, sid, "needs_confirmation", trace, action_id=action_id,
                               usage=agent.usage)
        return resp
    except Exception:
        st.status = "idle"
        STORE.save(st, ver[0])
        return _error(500, "internal", "Внутренняя ошибка, попробуйте позже", request_id)

    answer, removed = _finish(answer, steps, agent.defenses, _tool_text(agent.messages) + " " + text)
    st.messages = agent.messages
    st.status = "idle"
    st.step += 1
    resp = {"request_id": request_id, "status": "answer", "answer": answer,
            "calls": _attempted(steps), "executed": _executed(steps), "pending": None,
            "removed": removed, "trace": steps, "usage": agent.usage, "cost": trace.totals()}
    if idempotency_key:
        st.idem[idempotency_key] = resp
    STORE.save(st, ver[0])
    _record(request_id, user, sid, "answer", trace, removed=removed, usage=agent.usage)
    return resp


@app.post("/sessions/{sid}/confirm")
def confirm(sid: str, body: Decision, user=Depends(_auth)):
    st = _owned(sid, user)
    request_id = "r_" + uuid.uuid4().hex[:10]
    if body.decision not in ("approve", "reject"):
        raise HTTPException(422, "decision: approve или reject")
    if not st.pending or st.pending["action_id"] != body.action_id:
        raise HTTPException(409, "Карточка устарела")
    if _expire_pending(st):
        STORE.save(st, st.version)
        raise HTTPException(409, "Срок карточки истёк")

    approved = body.decision == "approve"
    key = f"{st.user_id}_{st.pending['tool']}_{json.dumps(st.pending['args'], sort_keys=True)}"
    action_id = st.pending["action_id"]
    version = _lock(st)
    trace, steps = _collector()
    agent = _build(st, trace)
    agent.raise_on_model_error = True
    agent.checkpoint, ver = _checkpoints(st, version)
    new_card = None
    try:
        answer = agent.resume(approved)
    except ModelUnavailable:
        answer = "Действие выполнено, но пересказать результат сейчас не получилось." if approved else "Действие отменено."
    except PendingConfirmation as p:
        new_card = p.card
    except Exception:
        st.pending = None
        st.status = "idle"
        _drop_unanswered(st)
        STORE.save(st, ver[0])
        return _error(500, "internal", "Внутренняя ошибка, попробуйте позже", request_id)
    if approved:
        st.done_keys.append(key)
        path = _calendar(agent.messages)
        if path:
            st.files[action_id] = path
    if new_card is not None:
        resp = _ask_confirmation(st, agent, new_card, steps, request_id)
        STORE.save(st, ver[0])
        resp["cost"] = _record(request_id, user, sid, "needs_confirmation", trace,
                               action_id=st.pending["action_id"], decision=body.decision, usage=agent.usage)
        return resp
    answer, removed = _finish(answer, steps, agent.defenses, _tool_text(agent.messages))
    st.pending = None
    st.status = "idle"
    st.messages = agent.messages
    st.step += 1
    STORE.save(st, ver[0])
    url = f"/sessions/{sid}/calendar/{action_id}.ics" if action_id in st.files else None
    action_result = _action_result(agent.messages)
    totals = _record(request_id, user, sid, "confirm", trace, action_id=action_id, decision=body.decision,
                     usage=agent.usage)
    return {"request_id": request_id, "status": "answer", "answer": answer,
            "calendar_url": url, "executed": _executed(steps), "calls": _attempted(steps),
            "events": action_result.get("events") or [], "pending": None,
            "removed": removed, "trace": steps, "usage": agent.usage, "cost": totals}


@app.get("/sessions/{sid}/trace")
def session_trace(sid: str, user=Depends(_auth)):
    """Trace всех запросов сессии: шаги, токены, рубли и время, плюс итог по сессии."""
    _owned(sid, user)
    requests = tracing.read_all(CFG, sid)
    total = {k: sum((r["totals"].get(k) or 0) for r in requests)
             for k in ("steps", "tool_calls", "total_tokens", "latency_ms")}
    costs = [r["totals"].get("cost_rub") for r in requests]
    total["cost_rub"] = round(sum(costs), 4) if costs and None not in costs else None
    return {"session_id": sid, "requests": requests, "total": total}


@app.get("/sessions/{sid}/calendar/{action_id}.ics")
def calendar_file(sid: str, action_id: str, user=Depends(_auth)):
    st = _owned(sid, user)
    path = st.files.get(action_id)
    if not path or not os.path.exists(path):
        raise HTTPException(404, "Файла нет")
    return FileResponse(path, media_type="text/calendar", filename=f"visa_plan_{action_id}.ics")
