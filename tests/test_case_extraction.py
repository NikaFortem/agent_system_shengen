import json
from pathlib import Path

from scripts.extract_cases import classify_outcome


def test_outcome_uses_current_decision_not_visa_history():
    text = "В итоге дали визу. По визовой истории имеем два отказа от Испании."
    assert classify_outcome(text) == "approved"


def test_outcome_marks_multiple_people_as_mixed():
    text = "Подавались с мужем: мне выдали визу, мужу отказ по второму пункту."
    assert classify_outcome(text) == "mixed"


def test_outcome_keeps_clear_refusal():
    assert classify_outcome("Пришёл отказ по причине недостоверности документов") == "refused"


def test_curated_cases_do_not_report_approved_text_as_refused():
    cases = json.loads((Path(__file__).parents[1] / "data" / "cases.json").read_text(encoding="utf-8"))
    by_id = {case["case_id"]: case for case in cases}
    assert by_id["sc_178962"]["outcome"] == "approved"
    assert by_id["sc_180462"]["outcome"] == "approved"
    assert by_id["sc_186545"]["outcome"] == "mixed"
