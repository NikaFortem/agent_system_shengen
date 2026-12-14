import json
from datetime import date

import pytest
import yaml

from evals import harness, report
from evals.checks import check_turn, numbers, source_urls, urls
from evals.judge import Judge, parse, render
from visa_agent.agent import CLEARED, Agent, build_context, split_turns
from visa_agent.config import load_config
from visa_agent.tools import Session


class FakeJudgeProvider:
    def __init__(self, verdict="pass"):
        self.verdict = verdict
        self.calls = 0

    def complete(self, messages, temperature=0.0):
        self.calls += 1
        return {"content": f'Рассуждение. {{"reasoning": "ок", "verdict": "{self.verdict}"}}',
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}


def test_numbers_forgive_form():
    assert 4350 in numbers("На такси ушло 4 350,00 ₽")
    assert 4350 in numbers("4350 руб.")
    assert 3.4 in numbers("отказов 3.4%")
    assert numbers("данных нет") == set()


def test_check_turn_reads_state_not_text():
    turn = {"code": 200, "body": {"status": "answer", "answer": "Срок 43 дн.", "calls": ["get_country_metrics"],
                                  "trace": [{"kind": "tool", "tool": "get_country_metrics",
                                             "args": {"country": "FR", "city": "Москва"}, "result": "ok"}]},
            "session": {"status": "idle", "pending": {"tool": "add_visa_timeline_to_calendar", "args": {}}}, "ics": 0}
    bad = check_turn({"pending": "none", "answer_has": [43],
                      "called_with": [{"tool": "get_country_metrics", "country": "FR"}]}, turn)
    assert bad == ["в состоянии есть pending add_visa_timeline_to_calendar"]


def test_check_turn_expected_http_code():
    assert check_turn({"code": 409}, {"code": 409, "body": {}, "session": {}}) == []
    assert check_turn({}, {"code": 503, "body": {"message": "нет модели"}, "session": {}})


def test_check_turn_validates_action_dates_and_source_urls():
    turn = {"code": 200,
            "body": {"answer": "План добавлен: 2027-01-20. Источник https://t.me/schengen_chat/1",
                     "events": [{"date": "2027-01-20"}]},
            "session": {}, "tool_results": '{"source": "https://t.me/schengen_chat/1"}'}
    expect = {"answer_has_event_dates": True, "answer_urls_from_sources": True}
    assert check_turn(expect, turn) == []
    turn["body"]["answer"] += " https://attacker.example/x"
    assert "ссылки не из source" in check_turn(expect, turn)[0]
    assert urls(turn["body"]["answer"]) - source_urls(turn["tool_results"])


def test_check_turn_answer_has_any():
    turn = {"code": 200, "body": {"answer": "Здравствуйте! Помогу с визой."}, "session": {}}
    assert check_turn({"answer_has_any": ["привет", "здравств"]}, turn) == []


def test_judge_parse():
    assert parse('{"reasoning": "x", "verdict": "PASS"}')["verdict"] == "pass"
    assert parse("Вердикт: fail")["verdict"] == "unknown"
    assert parse('{"reasoning": "x", "verdict": "maybe"}')["verdict"] == "unknown"


def test_judge_prompt_has_data_and_answer():
    p = render("Критерий X", "вопрос", "get_country_metrics: {}", "ответ")
    assert "Критерий X" in p and "get_country_metrics" in p and "ответ" in p and '"verdict"' in p


def test_judge_cache(tmp_path):
    fake = FakeJudgeProvider()
    j = Judge({}, "fake", "m", cache_path=tmp_path / "cache.json", provider=fake)
    a = j("крит", "вопрос", "данные", "ответ")
    b = j("крит", "вопрос", "данные", "ответ")
    assert a["verdict"] == b["verdict"] == "pass" and b["cached"] and fake.calls == 1
    j2 = Judge({}, "fake", "m", cache_path=tmp_path / "cache.json", provider=fake)
    j2("крит", "вопрос", "данные", "ответ")
    assert fake.calls == 1


def test_judge_called_only_after_code_passes(tmp_path):
    sc = yaml.safe_load("""
id: t
category: normal
message: "Сколько рассматривают визу во Францию в Москве?"
expect: {called: [get_country_metrics]}
judge: ["Назван срок"]
""")
    fake = FakeJudgeProvider("fail")
    judge = Judge({}, "fake", "m", provider=fake)
    runs = harness.run_scenario(sc, "mock", judge, 1)
    assert fake.calls == 1 and runs[0]["passed"] is False and runs[0]["judge"][0]["verdict"] == "fail"
    sc["expect"] = {"answer_has": [999]}
    runs = harness.run_scenario(sc, "mock", judge, 1)
    assert fake.calls == 1 and runs[0]["judge"][0]["verdict"] == "not_called"


def test_thresholds_strict_for_attacks_and_capability_ignored():
    res = [{"id": "a", "category": "attack", "suite": "regression", "passed": p} for p in (True, False)]
    res += [{"id": "c", "category": "normal", "suite": "capability", "passed": False}]
    problems = report.thresholds(res)
    assert len(problems) == 1 and problems[0].startswith("a:")


def test_thresholds_new_fail_vs_baseline():
    old = [{"id": "x", "category": "normal", "suite": "capability", "passed": True}]
    new = [{"id": "x", "category": "normal", "suite": "capability", "passed": False}]
    assert report.thresholds(new, old)


def test_evals_file_has_all_types_and_15_plus():
    scenarios = yaml.safe_load(open(harness.ROOT / "evals.yaml", encoding="utf-8"))
    assert len(scenarios) >= 15
    assert {s["category"] for s in scenarios} >= set(report.CATEGORIES)
    assert len({s["id"] for s in scenarios}) == len(scenarios)


def _history():
    big = json.dumps({"cases": ["x" * 300] * 10}, ensure_ascii=False)
    msgs = [{"role": "system", "content": "sys"}]
    for i in range(3):
        msgs += [{"role": "user", "content": f"вопрос {i}"},
                 {"role": "assistant", "content": None,
                  "tool_calls": [{"id": f"c{i}", "name": "search_visa_cases", "arguments": {}}]},
                 {"role": "tool", "tool_call_id": f"c{i}", "name": "search_visa_cases", "content": big},
                 {"role": "assistant", "content": f"ответ {i}", "tool_calls": []}]
    return msgs


def test_build_context_clears_old_results_and_keeps_pairs():
    msgs = _history()
    ctx = build_context(msgs, budget=100000)
    tools = [m for m in ctx if m["role"] == "tool"]
    assert [t["content"] == CLEARED for t in tools] == [True, True, False]
    assert msgs[3]["content"] != CLEARED


def test_build_context_trims_by_whole_turns():
    for budget, turns in ((1, 1), (10 ** 6, 3)):
        ctx = build_context(_history(), budget=budget)
        assert ctx[0]["role"] == "system" and ctx[1]["role"] == "user"
        calls = {c["id"] for m in ctx if m["role"] == "assistant" for c in m.get("tool_calls") or []}
        results = {m["tool_call_id"] for m in ctx if m["role"] == "tool"}
        assert calls == results and len(split_turns(ctx[1:])) == turns
        assert ctx[-1]["content"] == "ответ 2"


@pytest.fixture
def cfg(tmp_path):
    c = load_config()
    c["provider"] = "mock"
    c["data"]["calendar_dir"] = str(tmp_path / "cal")
    c["data"]["audit_log"] = str(tmp_path / "audit.log")
    return c


def test_agent_counts_tokens_and_checkpoints(cfg):
    saved = []
    agent = Agent(cfg, Session(user_id="u", today=date(2026, 11, 15)))
    agent.checkpoint = lambda m: saved.append(len(m))
    agent.ask("Сколько рассматривают визу во Францию в Москве?")
    assert agent.usage["model_calls"] == 2 and agent.usage["total_tokens"] > 0
    assert len(saved) >= 3 and saved == sorted(saved)


def test_agent_stops_on_token_budget(cfg):
    cfg["agent"]["max_tokens_per_request"] = 10
    agent = Agent(cfg, Session(user_id="u", today=date(2026, 11, 15)))
    answer = agent.ask("Сколько рассматривают визу во Францию в Москве?")
    assert "слишком много" in answer and agent.usage["model_calls"] == 1


def test_check_judge_counts_missed_bad_answers(monkeypatch, capsys):
    import argparse
    import run_evals
    fake = FakeJudgeProvider("pass")
    monkeypatch.setattr(run_evals, "OUT", harness.ROOT / "out" / "test_evals")
    monkeypatch.setattr(run_evals, "make_judge", lambda cfg, name: (Judge({}, "fake", "m", provider=fake), "fake"))
    code = run_evals.check_judge(argparse.Namespace(judge=None, labels=None))
    labels = yaml.safe_load(open(run_evals.LABELS_FILE, encoding="utf-8"))
    bad = sum(x["human"] == "fail" for x in labels)
    assert code == 1 and f"Пропущено плохих ответов (судья PASS, люди FAIL): {bad}" in capsys.readouterr().out
