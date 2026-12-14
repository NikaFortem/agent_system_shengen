"""Индекс сложности подачи: формула в коде, а не в модели."""
from datetime import date
from pathlib import Path

from visa_agent.data import VisaStore
from visa_agent.difficulty import difficulty, level
from visa_agent.tools import GetCountryMetrics, Session, ToolError, get_country_metrics

ROOT = Path(__file__).resolve().parents[1]
STORE = VisaStore(str(ROOT / "evals/fixtures/cases_2026-11-15.json"), str(ROOT / "data/ec_consulates_russia_2025.csv"))
TODAY = date(2026, 11, 15)


def test_index_is_weighted_sum_of_parts():
    d = difficulty(STORE, "FR", TODAY)
    p = d["parts"]
    expected = 0.4 * p["refusals"]["score"] + 0.4 * p["processing"]["score"] + 0.2 * p["single_entry"]["score"]
    assert d["index"] == round(expected) == 40 and d["level"] == "средняя"
    assert p["refusals"]["score"] == round(100 * 3.4 / 20) and p["single_entry"]["score"] == 86


def test_without_chat_cases_index_uses_ec_only_and_says_so():
    d = difficulty(STORE, "PT", TODAY)
    assert "processing" not in d["parts"] and d["index"] == 63
    assert any("без сроков" in n for n in d["notes"])


def test_levels_and_unknown_country():
    assert [level(x) for x in (0, 33, 34, 66, 67, 100)] == ["низкая", "низкая", "средняя", "средняя", "высокая", "высокая"]
    assert difficulty(STORE, "LI", TODAY) is None          # нет статистики ЕК — индекса нет, а не ноль


def test_metrics_tool_returns_index_and_error_mentions_it():
    res = get_country_metrics(GetCountryMetrics(country="FR"), Session("u", TODAY), STORE)
    assert res["difficulty"]["index"] == 40
    try:
        get_country_metrics(GetCountryMetrics(country="PT", period_days=365), Session("u", TODAY), STORE)
    except ToolError as e:
        assert "Индекс сложности подачи 63 из 100" in e.payload["error"]["message"]
    else:
        raise AssertionError("ожидали insufficient_data")
