"""Сведение ручной разметки двух людей для проверки судьи."""
import yaml

from scripts import label_judge as lj


def test_kappa_perfect_and_chance():
    assert lj.kappa([("pass", "pass"), ("fail", "fail")]) == 1.0
    assert round(lj.kappa([("pass", "pass"), ("pass", "fail"), ("fail", "pass"), ("fail", "fail")]), 2) == 0.0


def test_merge_writes_only_agreed_and_reports_disputes(tmp_path, monkeypatch):
    monkeypatch.setattr(lj, "LABELS", tmp_path / "labels.yaml")
    monkeypatch.setattr(lj, "WORK", tmp_path)
    monkeypatch.setattr(lj, "IDS_MAP", tmp_path / "ids_map.yaml")
    base = {"criterion": "к", "message": "м", "tool_results": "", "answer": "о"}
    a = [{**base, "id": "x1", "human": "pass"}, {**base, "id": "x2", "human": "fail"}]
    b = [{**base, "id": "x1", "human": "pass"}, {**base, "id": "x2", "human": "pass"}]
    (tmp_path / "a.yaml").write_text(yaml.safe_dump(a, allow_unicode=True), encoding="utf-8")
    (tmp_path / "b.yaml").write_text(yaml.safe_dump(b, allow_unicode=True), encoding="utf-8")
    args = type("A", (), {"first": str(tmp_path / "a.yaml"), "second": str(tmp_path / "b.yaml"), "resolved": None})
    assert lj.merge(args) == 1 and not (tmp_path / "labels.yaml").exists()
    disputed = yaml.safe_load((tmp_path / "disputed.yaml").read_text(encoding="utf-8"))
    disputed[0]["human"] = "fail"
    (tmp_path / "disputed.yaml").write_text(yaml.safe_dump(disputed, allow_unicode=True), encoding="utf-8")
    args.resolved = str(tmp_path / "disputed.yaml")
    assert lj.merge(args) == 0
    labels = yaml.safe_load((tmp_path / "labels.yaml").read_text(encoding="utf-8"))
    assert [x["human"] for x in labels] == ["pass", "fail"] and labels[0]["labeled_by"] == ["a", "b"]
