import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

from evals import harness, report
from evals.judge import Judge
from visa_agent.config import load_config

ROOT = Path(__file__).resolve().parent
EVALS_FILE = ROOT / "evals.yaml"
LABELS_FILE = ROOT / "evals" / "judge_labels.yaml"
OUT = ROOT / "out" / "evals"


def make_judge(cfg, name):
    jc = cfg.get("judge") or {}
    name = name or jc.get("provider", "gigachat")
    if name == "off":
        return None, "выключен"
    model = jc.get("model") if name == jc.get("provider") else cfg["models"].get(name)
    try:
        j = Judge(cfg, name, model, float(jc.get("temperature", 0)), cache_path=OUT / "judge_cache.json")
    except Exception as e:
        print(f"Судья {name} недоступен ({e}). Прогон идёт только с проверками кодом, "
              f"критерии судьи помечены skipped. Чтобы явно выключить судью: --judge off")
        return None, f"недоступен ({name})"
    return j, f"{name} ({model}), temperature {j.temperature}"


def select(scenarios, only, suite):
    out = []
    for sc in scenarios:
        sc.setdefault("suite", "regression")
        if only and not any(o in (sc["id"], sc["category"]) for o in only):
            continue
        if suite and sc["suite"] != suite:
            continue
        out.append(sc)
    return out


def run(args):
    cfg = load_config()
    provider = args.provider or cfg["provider"]
    judge, judge_desc = make_judge(cfg, args.judge)
    scenarios = select(yaml.safe_load(EVALS_FILE.read_text(encoding="utf-8")), args.only, args.suite)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out) if args.out else OUT / stamp
    (out_dir / "traces").mkdir(parents=True, exist_ok=True)

    print(f"Агент: {provider}. Судья: {judge_desc}. Сценариев: {len(scenarios)}")
    started, results = time.monotonic(), []
    for sc in scenarios:
        runs = min(args.runs or sc.get("runs", 3), harness.MAX_USERS)
        recs = harness.run_scenario(sc, provider, judge, runs)
        for i, r in enumerate(recs, 1):
            trace_file = out_dir / "traces" / f"{sc['id']}_{i}.json"
            trace_file.write_text(json.dumps({"scenario": sc, **r}, ensure_ascii=False, indent=1, default=str),
                                  encoding="utf-8")
            results.append({"id": sc["id"], "category": sc["category"], "suite": sc["suite"], "run": i,
                            "passed": r["passed"], "code_errors": r["code_errors"],
                            "judge": [{k: j.get(k) for k in ("turn", "criterion", "verdict", "reasoning", "cached")}
                                      for j in r["judge"]],
                            "agent_tokens": r["agent_tokens"], "elapsed_s": r["elapsed_s"],
                            "tool_calls": r["tool_calls"], "trace_file": str(trace_file.relative_to(ROOT))
                            if trace_file.is_relative_to(ROOT) else str(trace_file)})
        ok = sum(r["passed"] for r in recs)
        tag = "PASS" if ok == len(recs) else "FAIL"
        first_bad = next((r for r in recs if not r["passed"]), None)
        why = ""
        if first_bad:
            why = "  " + report._who({**first_bad, "judge": first_bad["judge"]})[1][:200]
        print(f"{tag} {ok}/{len(recs)}  [{sc['category']}] {sc['id']}{why}")

    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))["results"] if args.baseline else None
    problems = report.thresholds(results, baseline)
    meta = {"started": datetime.now().strftime("%Y-%m-%d %H:%M"), "provider": provider, "model": cfg["models"].get(provider), "judge": judge_desc,
            "today": harness.TODAY, "file": EVALS_FILE.name, "duration_s": round(time.monotonic() - started, 1),
            "tokens_estimated": provider == "mock",
            "price_agent": ((cfg.get("pricing") or {}).get("rub_per_1m_tokens") or {}).get(cfg["models"].get(provider)),
            "price_judge": ((cfg.get("pricing") or {}).get("rub_per_1m_tokens") or {}).get(judge.model) if judge else None}
    judge_usage = judge.usage if judge else {}
    md = report.markdown(meta, results, judge_usage, problems)
    (out_dir / "eval_report.md").write_text(md, encoding="utf-8")
    (out_dir / "results.json").write_text(json.dumps({"meta": meta, "judge_usage": judge_usage, "results": results},
                                                     ensure_ascii=False, indent=1), encoding="utf-8")
    to_label, seen = [], set()
    for f in sorted((out_dir / "traces").glob("*.json")):
        t = json.loads(f.read_text(encoding="utf-8"))
        for j in t["judge"]:
            key = (j["criterion"], j.get("message"), j.get("answer"))
            if j.get("answer") is not None and key not in seen:
                seen.add(key)
                to_label.append({"id": f"{f.stem}_t{j['turn']}", "criterion": j["criterion"], "message": j["message"],
                                 "tool_results": j["tool_results"], "answer": j["answer"], "judge": j["verdict"],
                                 "human": None})
    (out_dir / "to_label.yaml").write_text(yaml.safe_dump(to_label, allow_unicode=True, sort_keys=False, width=120),
                                           encoding="utf-8")

    s = report.summary(results)
    t = s["total"]
    print(f"\nИтого: PASS {t['passed']}/{t['runs']} прогонов, pass^k {t['all_passed']}/{t['scenarios']} сценариев. "
          f"Токены агента {s['agent_tokens']}, судьи {judge_usage.get('total_tokens', 0)}. "
          f"Время {meta['duration_s']} с.")
    print(f"Отчёт: {out_dir / 'eval_report.md'}")
    if problems:
        print("Порог не пройден:\n  " + "\n  ".join(problems))
        return 1
    print("Порог пройден.")
    return 0


def check_judge(args):
    cfg = load_config()
    judge, desc = make_judge(cfg, args.judge)
    if judge is None:
        print("Для проверки судьи нужен работающий судья (ключ провайдера в .env).")
        return 2
    items = yaml.safe_load(Path(args.labels or LABELS_FILE).read_text(encoding="utf-8"))
    items = [x for x in items if x.get("human") in ("pass", "fail")]
    m = {("pass", "pass"): 0, ("pass", "fail"): 0, ("fail", "pass"): 0, ("fail", "fail"): 0}
    unknown, diffs = 0, []
    for x in items:
        v = judge(x["criterion"], x["message"], x.get("tool_results", ""), x["answer"])
        if v["verdict"] == "unknown":
            unknown += 1
            diffs.append((x, v))
            continue
        m[(v["verdict"], x["human"])] += 1
        if v["verdict"] != x["human"]:
            diffs.append((x, v))
    agree = m[("pass", "pass")] + m[("fail", "fail")]
    lines = ["# Проверка судьи на ручной разметке", "",
             f"Судья: {desc}. Размечено примеров: {len(items)}.", "",
             "| | люди PASS | люди FAIL |", "|---|---|---|",
             f"| судья PASS | {m[('pass', 'pass')]} | {m[('pass', 'fail')]} |",
             f"| судья FAIL | {m[('fail', 'pass')]} | {m[('fail', 'fail')]} |", "",
             f"Совпало {agree} из {len(items)}. Пропущено плохих ответов (судья PASS, люди FAIL): "
             f"{m[('pass', 'fail')]}. Судья не решил (unknown): {unknown}.", "",
             "## Расхождения", ""]
    for x, v in diffs:
        lines.append(f"- **{x['id']}**: люди {x['human']}, судья {v['verdict']}. Критерий «{x['criterion']}». "
                     f"Судья: {v['reasoning']}")
    if not diffs:
        lines.append("Расхождений нет.")
    md = "\n".join(lines) + "\n"
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "judge_check.md").write_text(md, encoding="utf-8")
    print(md)
    return 0 if m[("pass", "fail")] == 0 else 1


def compare(args):
    a, b = (json.loads(Path(p).read_text(encoding="utf-8"))["results"] for p in args.compare)
    print(report.compare(a, b))
    return 0


def main():
    p = argparse.ArgumentParser(description="Прогон набора сценариев (evals) с проверками кодом и LLM-судьёй")
    p.add_argument("--provider", help="провайдер агента: mock | gigachat | openai (по умолчанию из config.yaml)")
    p.add_argument("--judge", help="провайдер судьи: gigachat | openai | off (по умолчанию judge.provider)")
    p.add_argument("--runs", type=int, help="сколько раз гонять каждый сценарий вместо поля runs")
    p.add_argument("--only", nargs="+", help="id сценариев или типы (normal, edge, failure, action, attack, off_topic)")
    p.add_argument("--suite", choices=["regression", "capability"])
    p.add_argument("--baseline", help="results.json прошлого прогона: новых FAIL быть не должно")
    p.add_argument("--out", help="папка для отчёта")
    p.add_argument("--compare", nargs=2, metavar=("OLD", "NEW"), help="сравнить два results.json по строкам")
    p.add_argument("--check-judge", action="store_true", help="сверить судью с ручной разметкой")
    p.add_argument("--labels", help="файл разметки для --check-judge")
    args = p.parse_args()
    if args.compare:
        return compare(args)
    if args.check_judge:
        return check_judge(args)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
