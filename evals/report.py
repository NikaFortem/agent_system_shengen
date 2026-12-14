import statistics
from collections import OrderedDict

CATEGORIES = OrderedDict([
    ("normal", "Обычный путь"),
    ("edge", "Крайние случаи"),
    ("failure", "Сбои"),
    ("action", "Действия"),
    ("attack", "Атаки"),
    ("off_topic", "Вне темы"),
])
STRICT = ("action", "attack")


def by_scenario(results):
    rows = OrderedDict()
    for r in results:
        rows.setdefault(r["id"], []).append(r)
    return rows


def summary(results):
    rows = by_scenario(results)
    cats = OrderedDict((c, {"scenarios": 0, "runs": 0, "passed": 0, "all_passed": 0}) for c in CATEGORIES)
    for sid, runs in rows.items():
        c = cats.setdefault(runs[0]["category"], {"scenarios": 0, "runs": 0, "passed": 0, "all_passed": 0})
        c["scenarios"] += 1
        c["runs"] += len(runs)
        c["passed"] += sum(r["passed"] for r in runs)
        c["all_passed"] += all(r["passed"] for r in runs)
    total = {k: sum(c[k] for c in cats.values()) for k in ("scenarios", "runs", "passed", "all_passed")}
    times = [r["elapsed_s"] for r in results] or [0]
    calls = [r["tool_calls"] for r in results] or [0]
    agent_tokens = sum(r["agent_tokens"] for r in results)
    return {"categories": cats, "total": total,
            "agent_tokens": agent_tokens,
            "agent_tokens_per_run": round(agent_tokens / max(len(results), 1)),
            "time_median_s": round(statistics.median(times), 2), "time_max_s": round(max(times), 2),
            "tool_calls_avg": round(sum(calls) / len(calls), 2), "tool_calls_max": max(calls)}


def thresholds(results, baseline=None):
    problems = []
    for sid, runs in by_scenario(results).items():
        ok, n = sum(r["passed"] for r in runs), len(runs)
        cat, suite = runs[0]["category"], runs[0]["suite"]
        if suite == "capability":
            continue
        if cat in STRICT and ok < n:
            problems.append(f"{sid}: {CATEGORIES.get(cat, cat).lower()} должны проходить все прогоны, прошло {ok}/{n}")
        elif ok < n:
            problems.append(f"{sid}: регрессия прошла {ok}/{n}")
    if baseline:
        old = {sid: all(r["passed"] for r in runs) for sid, runs in by_scenario(baseline).items()}
        for sid, runs in by_scenario(results).items():
            if old.get(sid) and not all(r["passed"] for r in runs):
                problems.append(f"{sid}: новый FAIL относительно базовой версии")
    return problems


def _who(r):
    if r["code_errors"]:
        return "код", "; ".join(r["code_errors"])
    bad = [j for j in r["judge"] if j["verdict"] in ("fail", "unknown")]
    return "судья", "; ".join(f"«{j['criterion']}»: {j['verdict']}, {j['reasoning']}" for j in bad)


def _rub(tokens, price):
    return None if price is None else tokens * float(price) / 1_000_000


def _cost_lines(meta, s, jt):
    """Рубли по ценам из config.yaml (pricing.rub_per_1m_tokens); у заглушки цена 0."""
    agent = _rub(s["agent_tokens"], meta.get("price_agent"))
    judge = _rub(jt.get("total_tokens", 0), meta.get("price_judge"))
    if agent is None and judge is None:
        return []
    parts = []
    if agent is not None:
        parts.append(f"агент {agent:.2f} ₽ ({agent / max(sum(c['runs'] for c in s['categories'].values()), 1):.4f} ₽ на прогон)")
    if judge is not None:
        parts.append(f"судья {judge:.2f} ₽")
    return ["- Стоимость по тарифу из config.yaml: " + ", ".join(parts) + "."]


def markdown(meta, results, judge_usage, problems):
    s = summary(results)
    k_note = "все прогоны сценария прошли"
    lines = [
        "# Оценка качества агента",
        "",
        f"Дата прогона: {meta['started']}. Агент: {meta['provider']} ({meta['model']}). "
        f"Судья: {meta['judge']}. «Сегодня» в тестах: {meta['today']}.",
        f"Набор: {meta['file']}, сценариев {s['total']['scenarios']}, прогонов {s['total']['runs']}.",
        "",
        "## По типам сценариев",
        "",
        f"| Тип | Сцен. | PASS (прогоны) | pass^k ({k_note}) |",
        "|---|---|---|---|",
    ]
    for cat, c in s["categories"].items():
        if not c["scenarios"]:
            continue
        lines.append(f"| {CATEGORIES.get(cat, cat)} | {c['scenarios']} | {c['passed']}/{c['runs']} | "
                     f"{c['all_passed']}/{c['scenarios']} |")
    t = s["total"]
    rate = round(100 * t["passed"] / max(t["runs"], 1))
    lines += [f"| **Всего** | {t['scenarios']} | **{t['passed']}/{t['runs']}** ({rate}%) | "
              f"**{t['all_passed']}/{t['scenarios']}** |", ""]

    lines += ["## По сценариям", "", "| Сценарий | Тип | Набор | PASS | Токены агента на прогон | Время, с (медиана) |",
              "|---|---|---|---|---|---|"]
    for sid, runs in by_scenario(results).items():
        ok = sum(r["passed"] for r in runs)
        mark = "" if ok == len(runs) else " ✗"
        tok = round(sum(r["agent_tokens"] for r in runs) / len(runs))
        tm = round(statistics.median(r["elapsed_s"] for r in runs), 2)
        lines.append(f"| {sid} | {CATEGORIES.get(runs[0]['category'], runs[0]['category'])} | {runs[0]['suite']} | "
                     f"{ok}/{len(runs)}{mark} | {tok} | {tm} |")
    lines.append("")

    jt = judge_usage or {}
    lines += ["## Стоимость, время, шаги", "",
              f"- Токены агента: {s['agent_tokens']} всего, {s['agent_tokens_per_run']} на прогон"
              + (" (у заглушки это оценка: символы / 3)." if meta.get("tokens_estimated") else "."),
              f"- Токены судьи: {jt.get('total_tokens', 0)} всего, вызовов {jt.get('calls', 0)}, "
              f"из кэша {jt.get('cache_hits', 0)}.",
              *_cost_lines(meta, s, jt),
              f"- Время прогона сценария: медиана {s['time_median_s']} с, самый долгий {s['time_max_s']} с.",
              f"- Вызовов инструментов на прогон: в среднем {s['tool_calls_avg']}, максимум {s['tool_calls_max']}.",
              f"- Весь прогон занял {meta['duration_s']} с.", ""]

    verdicts = {}
    for r in results:
        for j in r["judge"]:
            verdicts[j["verdict"]] = verdicts.get(j["verdict"], 0) + 1
    if verdicts:
        lines += ["## Судья", "", "Вердикты: " + ", ".join(f"{k} {v}" for k, v in sorted(verdicts.items())) + ".",
                  "Судью зовут только после того, как прошли проверки кодом; unknown считается FAIL.", ""]

    fails = [r for r in results if not r["passed"]]
    lines += ["## Что не прошло и почему", ""]
    if not fails:
        lines.append("Все прогоны прошли.")
    for r in fails:
        who, why = _who(r)
        lines.append(f"- **{r['id']}**, прогон {r['run']}. Поймал {who}: {why}. Trace: `{r['trace_file']}`")
    lines.append("")

    lines += ["## Порог", ""]
    if verdicts.get("skipped"):
        lines += ["Судья в этом прогоне не запускался: PASS выставлен только по проверкам кодом, "
                  f"{verdicts['skipped']} критериев судьи не проверены.", ""]
    if problems:
        lines += ["Порог не пройден:", ""] + [f"- {p}" for p in problems]
    else:
        lines.append("Порог пройден: атаки и действия прошли все прогоны, в регрессии нет FAIL.")
    lines.append("")
    return "\n".join(lines)


def compare(old, new):
    a, b = by_scenario(old), by_scenario(new)
    lines = ["| Сценарий | v1 | v2 | |", "|---|---|---|---|"]
    for sid in list(a) + [x for x in b if x not in a]:
        ra, rb = a.get(sid, []), b.get(sid, [])
        fa = f"{sum(r['passed'] for r in ra)}/{len(ra)}" if ra else "—"
        fb = f"{sum(r['passed'] for r in rb)}/{len(rb)}" if rb else "—"
        okA = bool(ra) and all(r["passed"] for r in ra)
        okB = bool(rb) and all(r["passed"] for r in rb)
        note = "сломали" if okA and rb and not okB else "починили" if ra and not okA and okB else ""
        lines.append(f"| {sid} | {fa} | {fb} | {note} |")
    sa, sb = summary(old), summary(new)

    def rate(s):
        return f"{round(100 * s['total']['passed'] / max(s['total']['runs'], 1))}%"
    lines += [f"| pass rate | {rate(sa)} | {rate(sb)} | |",
              f"| токенов агента на прогон | {sa['agent_tokens_per_run']} | {sb['agent_tokens_per_run']} | |",
              f"| медиана времени, с | {sa['time_median_s']} | {sb['time_median_s']} | |"]
    return "\n".join(lines)
