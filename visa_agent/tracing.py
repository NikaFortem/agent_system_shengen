"""Трассировка и стоимость: что агент делал на каждом шаге и во что это обошлось.

Агент зовёт trace(kind, *args) на каждом событии цикла. Collector превращает эти события в шаги:
  model  — что модель решила на шаге: текст (рассуждение, если модель его написала), вызовы с аргументами,
           токены prompt/completion, время ответа и цена шага в рублях;
  tool   — какой инструмент, с какими аргументами, итог (ok / тип ошибки), короткая выжимка результата, время;
  retry, blocked, injection — что сделал harness; final — конец хода.
Итог по запросу (totals) — шаги, вызовы модели, токены, рубли, время. Сервис отдаёт trace в ответе API,
пишет его в out/audit.log и в отдельный файл out/traces/<session_id>/<request_id>.json
(GET /sessions/{id}/trace).

Цена берётся из config.yaml (pricing.rub_per_1m_tokens), а не из кода: тарифы меняются.
"""
import json
import os
import time
from pathlib import Path

SUMMARY_CHARS = 300
TEXT_CHARS = 500


def price_per_1m(cfg):
    """Цена за 1 млн токенов для текущей модели или None, если цена не задана."""
    model = cfg.get("models", {}).get(cfg.get("provider"))
    table = (cfg.get("pricing") or {}).get("rub_per_1m_tokens") or {}
    value = table.get(model)
    return float(value) if value is not None else None


def cost_rub(cfg, tokens):
    price = price_per_1m(cfg)
    return None if price is None else round(tokens * price / 1_000_000, 4)


def summarize(res):
    """Короткая выжимка результата инструмента для trace: без полного текста кейсов."""
    if not isinstance(res, dict):
        return str(res)[:SUMMARY_CHARS]
    if "error" in res:
        e = res["error"]
        return f"ошибка {e.get('type')}: {e.get('message', '')}"[:SUMMARY_CHARS]
    if res.get("cancelled"):
        return "пользователь отказался"
    if "cases" in res:
        sources = ", ".join(c.get("source", "") for c in res["cases"][:5])
        return f"кейсов {res.get('shown', len(res['cases']))} из {res.get('total', '?')}: {sources}"[:SUMMARY_CHARS]
    if "processing_days" in res:
        p, ec = res["processing_days"] or {}, res.get("ec_2025") or {}
        return (f"{res.get('country')}, {res.get('city') or 'вся страна'}, {res.get('period_days')} дн.: "
                f"медиана {p.get('median')} по {p.get('cases')} кейсам; ЕК: отказов {ec.get('refusal_rate_pct')}%")
    if "events" in res:
        return f"{res.get('status', 'план')}: " + "; ".join(f"{e['date']} {e['title']}" for e in res["events"])[:SUMMARY_CHARS]
    return json.dumps(res, ensure_ascii=False, default=str)[:SUMMARY_CHARS]


def _calls(calls):
    return [{"name": c["name"], "arguments": c.get("arguments")} for c in calls or []]


class Collector:
    """trace-callback для Agent. Шаги копятся в self.steps, итог — self.totals()."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.steps = []
        self.started = time.monotonic()

    def __call__(self, kind, *a):
        s = self.steps
        if kind == "usage":                       # (step, usage, latency_ms, text, calls)
            u = a[1] or {}
            latency = a[2] if len(a) > 2 else None
            text = (a[3] or "") if len(a) > 3 else ""
            step = {"kind": "usage", "step": a[0], "tokens": int(u.get("total_tokens") or 0),
                    "prompt_tokens": int(u.get("prompt_tokens") or 0),
                    "completion_tokens": int(u.get("completion_tokens") or 0),
                    "precached_prompt_tokens": int(u.get("precached_prompt_tokens") or 0),
                    "latency_ms": latency, "cost_rub": cost_rub(self.cfg, int(u.get("total_tokens") or 0))}
            if text:
                step["text"] = text[:TEXT_CHARS]
            s.append(step)
        elif kind == "model":                     # (step, calls)
            s.append({"kind": "model", "step": a[0], "calls": [c["name"] for c in a[1]], "args": _calls(a[1])})
        elif kind == "tool":                      # (name, args, result, latency_ms)
            r = a[2]
            result = r.get("error", {}).get("type", "ok") if isinstance(r, dict) else "ok"
            if isinstance(r, dict) and r.get("cancelled"):
                result = "cancelled"
            s.append({"kind": "tool", "tool": a[0], "args": a[1], "result": result, "summary": summarize(r),
                      "latency_ms": a[3] if len(a) > 3 else None})
        elif kind == "injection":
            s.append({"kind": "injection", "tool": a[0], "markers": a[1]})
        elif kind == "blocked":
            s.append({"kind": "blocked", "tool": a[0], "markers": a[1]})
        elif kind == "retry":
            s.append({"kind": "retry", "tool": a[0], "error": a[1]})
        elif kind == "model_error":
            s.append({"kind": "model_error", "attempt": a[0], "error": a[1]})
        elif kind == "final":
            s.append({"kind": "final"})

    def totals(self):
        usage = [x for x in self.steps if x["kind"] == "usage"]
        tokens = sum(x["tokens"] for x in usage)
        return {"steps": len(usage),
                "tool_calls": sum(x["kind"] == "tool" for x in self.steps),
                "prompt_tokens": sum(x["prompt_tokens"] for x in usage),
                "completion_tokens": sum(x["completion_tokens"] for x in usage),
                "total_tokens": tokens,
                "cost_rub": cost_rub(self.cfg, tokens),
                "latency_ms": round((time.monotonic() - self.started) * 1000)}


def trace_dir(cfg):
    """Папка trace рядом с журналом: evals кладут журнал во временную папку, туда же попадут и trace."""
    return Path(cfg["data"]["audit_log"]).parent / "traces"


def write(cfg, session_id, record):
    d = trace_dir(cfg) / session_id
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{record['request_id']}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1, default=str),
                                                    encoding="utf-8")


def purge(cfg, session_ids):
    """Удалить trace сессий, у которых истёк срок хранения (их же удалил Store.purge_expired)."""
    import shutil
    for sid in session_ids:
        shutil.rmtree(trace_dir(cfg) / sid, ignore_errors=True)


def read_all(cfg, session_id):
    d = trace_dir(cfg) / session_id
    if not d.exists():
        return []
    out = [json.loads(p.read_text(encoding="utf-8")) for p in d.glob("r_*.json")]
    return sorted(out, key=lambda r: r.get("ts", 0))


def format_steps(steps):
    """Человекочитаемый trace для CLI и Streamlit: одна строка на шаг."""
    lines, n = [], 0
    for x in steps:
        k = x["kind"]
        if k == "usage":
            n += 1                                 # сквозная нумерация: после подтверждения цикл начинается заново
            cost = f", {x['cost_rub']:.4f} ₽" if x.get("cost_rub") is not None else ""
            ms = f", {x['latency_ms']} мс" if x.get("latency_ms") is not None else ""
            lines.append(f"шаг {n} · модель: {x['prompt_tokens']}+{x['completion_tokens']} токенов{ms}{cost}")
            if x.get("text"):
                lines.append(f"   текст модели: {x['text'][:200]}")
        elif k == "model":
            for c in x.get("args") or []:
                lines.append(f"   вызов: {c['name']}({json.dumps(c['arguments'], ensure_ascii=False, default=str)})")
        elif k == "tool":
            ms = f", {x['latency_ms']} мс" if x.get("latency_ms") is not None else ""
            lines.append(f"   результат {x['tool']}: {x['result']}{ms} — {x.get('summary', '')}")
        elif k == "retry":
            lines.append(f"   harness: повтор {x['tool']} после {x['error']}")
        elif k == "blocked":
            lines.append(f"   harness: {x['tool']} заблокирован ({', '.join(x['markers'])})")
        elif k == "injection":
            lines.append(f"   детектор инъекции: {', '.join(x['markers'])}")
        elif k == "model_error":
            lines.append(f"   модель не ответила (попытка {x['attempt']}): {x['error']}")
        elif k == "ui":
            lines.append(f"интерфейс: {x['text']}")
        elif k == "final":
            lines.append("конец хода")
    return lines
