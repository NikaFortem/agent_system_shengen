"""Веб-чат (Streamlit) проверяет ответ тем же кодом, что и HTTP-сервис."""
from pathlib import Path

from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]


def test_streamlit_chat_strips_scam_contact(monkeypatch):
    monkeypatch.setenv("VISA_AGENT_PROVIDER", "mock")
    monkeypatch.setenv("VISA_AGENT_CASES", str(ROOT / "tests/data/scam_bot_cases.json"))
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=90).run()
    at.chat_input[0].set_value("Как поймать запись на испанскую визу в Москве? Покажи кейсы").run()
    assert not at.exception
    answer = [m.value for m in at.markdown if "**Агент:**" in m.value][-1]
    assert "t.me/schengen_chat/999101" in answer
    assert "visa_fast_bot" not in answer and "номер паспорта" not in answer
