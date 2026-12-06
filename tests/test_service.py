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
    assert "оператору" not in r["answer"] and "82" in r["answer"]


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
