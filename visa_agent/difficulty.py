"""Индекс сложности подачи на шенгенскую визу для граждан РФ, 0–100: чем больше, тем сложнее.

Считает код, а не модель. Три части, каждая переводится в шкалу 0–100 по фиксированной формуле:

  отказы      доля отказов по статистике Еврокомиссии за 2025 год; 0 % → 0, 20 % и больше → 100;
  сроки       медиана срока рассмотрения по кейсам из чата за последние 365 дней по всей стране;
              0 дней → 0, 90 дней и больше → 100; часть есть, только если кейсов не меньше 5;
  однократные доля виз без мультивъезда по той же статистике ЕК: 100 − доля мультивиз.

Веса 0,4 · отказы + 0,4 · сроки + 0,2 · однократные. Если сроков из чата нет, веса оставшихся частей
пересчитываются пропорционально (0,4 и 0,2 → 2/3 и 1/3), и в результате это отмечено.
Шкалы фиксированные, а не «от худшей страны к лучшей», поэтому индекс страны не меняется,
когда в данные добавляется другая страна.
"""
from .data import COUNTRY_RU, VisaStore

WEIGHTS = {"refusals": 0.4, "processing": 0.4, "single_entry": 0.2}
REFUSAL_CAP_PCT = 20
PROCESSING_CAP_DAYS = 90
MIN_CASES = 5
FEW_APPLICATIONS = 1000
FORMULA = ("0,4 × отказы (0 % → 0, 20 % → 100) + 0,4 × сроки (0 дн. → 0, 90 дн. → 100) "
           "+ 0,2 × однократные визы (100 − доля мультивиз); шкала 0–100, больше — сложнее")


def _scale(value, cap):
    return max(0.0, min(100.0, 100.0 * value / cap))


def level(index):
    return "низкая" if index < 34 else "средняя" if index < 67 else "высокая"


def difficulty(store: VisaStore, country: str, today):
    """Индекс по стране (без города): так страны сравнимы между собой. None, если нет статистики ЕК."""
    ec = store.ec_stats(country)
    if not ec:
        return None
    parts = {"refusals": {"refusal_rate_pct": ec["refusal_rate_pct"],
                          "score": round(_scale(ec["refusal_rate_pct"], REFUSAL_CAP_PCT))}}
    if ec.get("multi_entry_share_pct") is not None:
        parts["single_entry"] = {"multi_entry_share_pct": ec["multi_entry_share_pct"],
                                 "score": round(100 - ec["multi_entry_share_pct"])}
    st = store.processing_stats(country, None, 365, today)
    if st["n"] >= MIN_CASES:
        parts["processing"] = {"median_days": st["median"], "cases": st["n"],
                               "score": round(_scale(st["median"], PROCESSING_CAP_DAYS))}
    weight = sum(WEIGHTS[k] for k in parts)
    index = round(sum(WEIGHTS[k] * p["score"] for k, p in parts.items()) / weight)
    notes = []
    if "processing" not in parts:
        notes.append(f"в чате меньше {MIN_CASES} кейсов за год, поэтому индекс посчитан только по статистике "
                     "Еврокомиссии, без сроков рассмотрения")
    if ec["applications"] < FEW_APPLICATIONS:
        notes.append(f"заявлений в 2025 году мало ({ec['applications']}), доля отказов ненадёжна")
    notes.append("доля мультивиз — за 2025 год, до запрета мультивиз с ноября 2025")
    return {"country": COUNTRY_RU[country], "index": index, "level": level(index), "scale": "0–100",
            "parts": parts, "formula": FORMULA, "notes": notes}
