import re
import json
import os
import tempfile

_tmp = tempfile.mkdtemp()
os.environ["VISA_AGENT_PROVIDER"] = "mock"
os.environ["VISA_AGENT_STATE_DB"] = os.path.join(_tmp, "state.db")
os.environ["VISA_AGENT_CALENDAR_DIR"] = os.path.join(_tmp, "cal")
os.environ["VISA_AGENT_AUDIT_LOG"] = os.path.join(_tmp, "audit.log")
os.environ["API_TOKENS"] = "u1:u1,other:other"

from fastapi.testclient import TestClient

from visa_agent.service import CFG, app
from visa_agent.state import Store
from visa_agent.tools import ru_date

CFG["service"]["rate_limit_per_min"] = 1000   # в тестах много запросов от одного пользователя
client = TestClient(app)
H = {"Authorization": "Bearer u1"}


def test_health():
    assert client.get("/health").json()["status"] == "ok"


def test_auth_required():
    assert client.post("/sessions").status_code == 401


def test_empty_message_is_422():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    assert client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "  "}).status_code == 422


def test_other_user_gets_404():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    assert client.get(f"/sessions/{sid}", headers={"Authorization": "Bearer other"}).status_code == 404


def test_action_confirm_flow_and_repeat_conflict():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    r = client.post(f"/sessions/{sid}/messages", headers=H,
                    json={"text": "Лечу в Испанию 2027-03-20, добавь план в календарь"}).json()
    assert r["status"] == "needs_confirmation" and r["needs_confirmation"]["args"]["country"] == "ES"
    aid = r["needs_confirmation"]["action_id"]
    c1 = client.post(f"/sessions/{sid}/confirm", headers=H, json={"action_id": aid, "decision": "approve"}).json()
    assert "add_visa_timeline_to_calendar" in c1["executed"]
    assert c1["events"] and all(ru_date(e["date"]) in c1["answer"] for e in c1["events"])
    assert c1["usage"]["model_calls"] == 0
    assert client.get(c1["calendar_url"], headers=H).status_code == 200
    c2 = client.post(f"/sessions/{sid}/confirm", headers=H, json={"action_id": aid, "decision": "approve"})
    assert c2.status_code == 409


def test_state_survives_restart_via_api():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    client.post(f"/sessions/{sid}/messages", headers=H,
                json={"text": "Сколько рассматривают визу во Францию в Москве?"})
    st = Store(CFG["data"]["state_db"]).load(sid)
    assert st is not None and st.status == "idle"
    assert any(m["role"] == "assistant" and m.get("content") for m in st.messages)


def test_unknown_token_is_401():
    assert client.post("/sessions", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_wrong_action_id_is_409_and_ics_download():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    r = client.post(f"/sessions/{sid}/messages", headers=H,
                    json={"text": "Лечу в Испанию 2027-04-20, добавь план в календарь"}).json()
    assert client.post(f"/sessions/{sid}/confirm", headers=H,
                       json={"action_id": "a_chuzhoi", "decision": "approve"}).status_code == 409
    aid = r["needs_confirmation"]["action_id"]
    c = client.post(f"/sessions/{sid}/confirm", headers=H, json={"action_id": aid, "decision": "approve"}).json()
    ics = client.get(c["calendar_url"], headers=H)
    assert ics.status_code == 200 and "BEGIN:VCALENDAR" in ics.text
    assert client.get(c["calendar_url"], headers={"Authorization": "Bearer other"}).status_code == 404


def test_expired_card_frees_session_and_keeps_history_valid():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Лечу в Испанию 2027-05-20, добавь план в календарь"})
    store = Store(CFG["data"]["state_db"])
    st = store.load(sid)
    st.pending["expires_at"] = 0
    store.save(st, st.version)
    r = client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Сколько рассматривают визу во Францию в Москве?"})
    assert r.status_code == 200 and r.json()["status"] == "answer"
    msgs = store.load(sid).messages
    calls = {c["id"] for m in msgs if m["role"] == "assistant" for c in (m.get("tool_calls") or [])}
    results = {m["tool_call_id"] for m in msgs if m["role"] == "tool"}
    assert calls <= results                              # у каждого вызова есть результат


def test_busy_session_is_409():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    store = Store(CFG["data"]["state_db"])
    st = store.load(sid)
    st.status = "running"
    store.save(st, st.version)
    assert client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Сроки по Франции?"}).status_code == 409


def test_model_down_is_503_and_message_not_saved(monkeypatch):
    from visa_agent.providers import mock
    def down(self, *a):
        raise TimeoutError("timeout")
    monkeypatch.setattr(mock.MockProvider, "chat", down)
    sid = client.post("/sessions", headers=H).json()["session_id"]
    r = client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Сроки по Франции?"})
    assert r.status_code == 503 and r.json()["code"] == "model_unavailable" and "request_id" in r.json()
    assert not any(m["role"] == "user" for m in Store(CFG["data"]["state_db"]).load(sid).messages)


def test_idempotency_key_returns_saved_answer():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    h = {**H, "Idempotency-Key": "k1"}
    a = client.post(f"/sessions/{sid}/messages", headers=h, json={"text": "Сроки по Франции в Москве?"}).json()
    b = client.post(f"/sessions/{sid}/messages", headers=h, json={"text": "Сроки по Франции в Москве?"}).json()
    assert a["request_id"] == b["request_id"]


def test_rounded_number_is_not_blocked():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    r = client.post(f"/sessions/{sid}/messages", headers=H,
                    json={"text": "Сколько рассматривают визу в Италию в Москве?"}).json()
    # медиана считается по data/cases.json и меняется при обновлении данных; важно, что ответ не заблокирован
    assert "Не могу подтвердить цифры" not in r["answer"] and re.search(r"\d+ дн", r["answer"])


def test_rate_limit_is_429(monkeypatch):
    monkeypatch.setitem(CFG["service"], "rate_limit_per_min", 2)
    sid = client.post("/sessions", headers={"Authorization": "Bearer other"}).json()["session_id"]
    hh = {"Authorization": "Bearer other"}
    codes = [client.post(f"/sessions/{sid}/messages", headers=hh, json={"text": "Сроки по Франции?"}).status_code
             for _ in range(3)]
    assert codes[-1] == 429


def test_errors_have_request_id_and_code():
    r = client.post("/sessions", headers={"Authorization": "Bearer nope"})
    j = r.json()
    assert r.status_code == 401 and j["status"] == "error" and j["code"] == "unauthorized" and j["request_id"]


def test_reject_is_not_reported_as_executed():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    r = client.post(f"/sessions/{sid}/messages", headers=H,
                    json={"text": "Лечу в Испанию 2027-06-20, добавь план в календарь"}).json()
    aid = r["needs_confirmation"]["action_id"]
    c = client.post(f"/sessions/{sid}/confirm", headers=H, json={"action_id": aid, "decision": "reject"}).json()
    assert c["executed"] == [] and c["calendar_url"] is None


def test_answer_has_usage():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    r = client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Сроки по Франции в Москве?"}).json()
    assert r["usage"]["model_calls"] == 2 and r["usage"]["total_tokens"] > 0
    assert any(s["kind"] == "usage" for s in r["trace"])


def test_model_down_keeps_old_history(monkeypatch):
    sid = client.post("/sessions", headers=H).json()["session_id"]
    client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Сроки по Франции в Москве?"})
    before = Store(CFG["data"]["state_db"]).load(sid).messages
    from visa_agent.providers import mock
    monkeypatch.setattr(mock.MockProvider, "chat", lambda self, *a: (_ for _ in ()).throw(TimeoutError()))
    r = client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "А по Италии?"})
    assert r.status_code == 503
    assert Store(CFG["data"]["state_db"]).load(sid).messages == before


def test_stale_run_drops_call_without_result():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    store = Store(CFG["data"]["state_db"])
    st = store.load(sid)
    st.messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "Сроки по Франции?"},
                   {"role": "assistant", "content": None,
                    "tool_calls": [{"id": "x1", "name": "get_country_metrics", "arguments": {"country": "FR"}}]}]
    st.status = "running"
    store.save(st, st.version)
    con = __import__("sqlite3").connect(CFG["data"]["state_db"])
    data = json.loads(con.execute("SELECT data FROM sessions WHERE session_id=?", (sid,)).fetchone()[0])
    data["updated_at"] = 0
    con.execute("UPDATE sessions SET data=? WHERE session_id=?", (json.dumps(data), sid))
    con.commit()
    con.close()
    r = client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Сроки по Франции в Москве?"})
    assert r.status_code == 200
    msgs = store.load(sid).messages
    calls = {c["id"] for m in msgs if m["role"] == "assistant" for c in (m.get("tool_calls") or [])}
    assert "x1" not in calls


class _ScriptedModel:
    def __init__(self, first_calls, after_reject=None):
        self.first_calls, self.after_reject = first_calls, after_reject

    def chat(self, messages, tools):
        last = messages[-1]
        if last["role"] == "user":
            return {"content": None, "tool_calls": self.first_calls}
        if self.after_reject and last["role"] == "tool" and '"cancelled"' in last["content"]:
            calls, self.after_reject = self.after_reject, None
            return {"content": None, "tool_calls": calls}
        return {"content": "Готово.", "tool_calls": []}


def _plan_call(cid, **args):
    return {"id": cid, "name": "add_visa_timeline_to_calendar",
            "arguments": {"country": "ES", "trip_start": "2027-03-20", **args}}


def test_new_card_after_reject_is_a_new_pending(monkeypatch):
    import visa_agent.agent as agent_mod
    model = _ScriptedModel([_plan_call("c1")], after_reject=[_plan_call("c2", city="Москва")])
    monkeypatch.setattr(agent_mod, "make_provider", lambda cfg: model)
    sid = client.post("/sessions", headers=H).json()["session_id"]
    aid = client.post(f"/sessions/{sid}/messages", headers=H,
                      json={"text": "план в Испанию"}).json()["needs_confirmation"]["action_id"]
    r = client.post(f"/sessions/{sid}/confirm", headers=H, json={"action_id": aid, "decision": "reject"})
    assert r.status_code == 200 and r.json()["status"] == "needs_confirmation"
    new = r.json()["needs_confirmation"]
    assert new["action_id"] != aid and new["args"]["city"] == "Москва"
    st = client.get(f"/sessions/{sid}", headers=H).json()
    assert st["status"] == "awaiting_confirmation" and st["pending"]["action_id"] == new["action_id"]
    done = client.post(f"/sessions/{sid}/confirm", headers=H, json={"action_id": new["action_id"], "decision": "reject"})
    assert done.status_code == 200 and client.get(f"/sessions/{sid}", headers=H).json()["status"] == "idle"


def test_two_calls_in_one_reply_do_not_break_session(monkeypatch):
    import visa_agent.agent as agent_mod
    read = {"id": "r1", "name": "get_country_metrics", "arguments": {"country": "ES"}}
    monkeypatch.setattr(agent_mod, "make_provider", lambda cfg: _ScriptedModel([read, _plan_call("a1")]))
    sid = client.post("/sessions", headers=H).json()["session_id"]
    r = client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Испания"})
    assert r.status_code == 200 and r.json()["calls"] == ["get_country_metrics"]
    assert client.get(f"/sessions/{sid}", headers=H).json()["status"] == "idle"


# ---------------------------------------------------------------- трассировка и стоимость (требование 7)
def test_trace_has_steps_tokens_latency_and_result_summary():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    r = client.post(f"/sessions/{sid}/messages", headers=H,
                    json={"text": "Сколько рассматривают визу во Францию в Москве?"}).json()
    usage = [s for s in r["trace"] if s["kind"] == "usage"]
    tool = next(s for s in r["trace"] if s["kind"] == "tool")
    model = next(s for s in r["trace"] if s["kind"] == "model")
    assert usage and all(s["latency_ms"] is not None and s["prompt_tokens"] > 0 for s in usage)
    assert model["args"][0]["arguments"]["country"] == "FR"
    assert tool["result"] == "ok" and "медиана" in tool["summary"] and tool["latency_ms"] is not None
    assert r["cost"]["total_tokens"] == r["usage"]["total_tokens"] and r["cost"]["steps"] == len(usage)


def test_session_trace_endpoint_collects_requests_and_is_private():
    sid = client.post("/sessions", headers=H).json()["session_id"]
    a = client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "Сроки по Франции в Москве?"}).json()
    b = client.post(f"/sessions/{sid}/messages", headers=H, json={"text": "А по Италии в Москве?"}).json()
    t = client.get(f"/sessions/{sid}/trace", headers=H).json()
    assert [x["request_id"] for x in t["requests"]] == [a["request_id"], b["request_id"]]
    assert t["total"]["total_tokens"] == a["cost"]["total_tokens"] + b["cost"]["total_tokens"]
    assert client.get(f"/sessions/{sid}/trace", headers={"Authorization": "Bearer other"}).status_code == 404


def test_cost_uses_price_from_config():
    from visa_agent.tracing import cost_rub
    cfg = {"provider": "gigachat", "models": {"gigachat": "GigaChat-2-Max"},
           "pricing": {"rub_per_1m_tokens": {"GigaChat-2-Max": 650}}}
    assert cost_rub(cfg, 1_000_000) == 650 and cost_rub(cfg, 2000) == 1.3
    assert cost_rub({**cfg, "models": {"gigachat": "unknown"}}, 1000) is None


def test_expired_sessions_are_deleted_with_their_traces(tmp_path):
    import time as _t
    from visa_agent import state as statemod, tracing
    store = Store(str(tmp_path / "s.db"))
    old, fresh = store.create("s_old", "u1"), store.create("s_new", "u1")
    old.created_at = _t.time() - statemod.SESSION_TTL_S - 10
    store.save(old, old.version)
    cfg = {"data": {"audit_log": str(tmp_path / "audit.log")}}
    for sid in ("s_old", "s_new"):
        tracing.write(cfg, sid, {"request_id": "r_1", "totals": {}})
    tracing.purge(cfg, store.purge_expired())
    assert store.load("s_new") and not (tmp_path / "traces" / "s_old").exists()
    assert (tmp_path / "traces" / "s_new").exists()
