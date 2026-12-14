"""Пересобирает data/cases.json из экспортов Telegram Desktop (HTML) чата @schengen_chat.

    python scripts/build_cases.py ПАПКА_ЭКСПОРТА [ПАПКА_ЭКСПОРТА ...] [--out data/cases.json]

Шаги: разбор HTML без имён авторов → объединение выгрузок без дублей (по номеру сообщения) →
отчёты с #статистика / «для статистики» → извлечение полей правилами (без модели, поэтому
инструкция внутри сообщения не может повлиять на разметку; исход — classify_outcome из extract_cases.py)
→ data/cases.json. Сырые сообщения в репозиторий не сохраняются.
Evals на эти данные не опираются: у них своя замороженная копия evals/fixtures/cases_2026-11-15.json.
"""
import argparse
import glob
import html
import json
import re
import statistics
import sys
import unicodedata
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from extract_cases import classify_outcome  # noqa: E402  правила исхода: текущая заявка, а не визовая история

CHANNEL = "schengen_chat"
ROOT = Path(__file__).resolve().parent.parent

# --- 1. разбор экспорта --------------------------------------------------------------------
MSG_RE = re.compile(r'<div class="message default clearfix[^"]*" id="message(\d+)">(.*?)(?=<div class="message )', re.S)
INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


def parse_export(folder):
    out = {}
    for p in glob.glob(str(Path(folder) / "messages*.html")):
        s = open(p, encoding="utf-8").read() + '<div class="message '
        for mid, body in MSG_RE.findall(s):
            dt = re.search(r'title="(\d\d)\.(\d\d)\.(\d{4}) (\d\d:\d\d:\d\d)', body)
            tx = re.search(r'<div class="text">(.*?)</div>', body, re.S)
            if not dt or not tx:
                continue
            text = html.unescape(re.sub(r"<[^>]+>", "", tx.group(1).replace("<br>", "\n")))
            text = INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).strip()   # невидимые символы — прочь
            if text:
                out[int(mid)] = {"id": int(mid), "date": f"{dt[1]}.{dt[2]}.{dt[3]} {dt[4]}", "text": text}
    return out


# --- 2. извлечение кейса правилами ---------------------------------------------------------
C = {"IT": r"итал|italy|vms", "ES": r"испан|bls", "FR": r"франц|france", "GR": r"грец|грек", "HU": r"венгр",
     "DE": r"герман|немец", "BG": r"болгар", "NL": r"нидерл|голланд", "CH": r"швейц", "CY": r"кипр",
     "FI": r"финл", "AT": r"австри", "BE": r"бельги", "HR": r"хорват", "CZ": r"чехи|чешск", "EE": r"эстон",
     "LV": r"латви", "LT": r"литв", "LU": r"люксембург", "MT": r"мальт", "NO": r"норвег", "PL": r"польш",
     "PT": r"португал", "RO": r"румын", "SK": r"словаки", "SI": r"словени", "SE": r"швеци", "DK": r"дани[ия]",
     "IS": r"исланди"}
CITY = {"Москва": r"москв|мск", "Санкт-Петербург": r"спб|петербург|питер", "Екатеринбург": r"екатеринб",
        "Казань": r"казан", "Новосибирск": r"новосиб", "Краснодар": r"краснодар"}
MON = {"январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма[йя]": 5, "июн": 6, "июл": 7, "август": 8,
       "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12}


def _dates(t, year):
    out = []
    for m in re.finditer(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", t):
        d, mo, y = int(m[1]), int(m[2]), m[3]
        y = int(y) + (2000 if y and len(y) == 2 else 0) if y else year
        try:
            out.append((m.start(), date(y, mo, d)))
        except ValueError:
            pass
    for m in re.finditer(r"(\d{1,2})\s+(" + "|".join(MON) + r")\w*", t):
        mo = next(v for k, v in MON.items() if re.match(k, m[2]))
        try:
            out.append((m.start(), date(year, mo, int(m[1]))))
        except ValueError:
            pass
    return sorted(out)


def extract(m):
    t = m["text"].lower()
    post = date(int(m["date"][6:10]), int(m["date"][3:5]), int(m["date"][:2]))
    country = next((k for k, v in C.items() if re.search(v, t)), None)
    if not country:
        return None
    city = next((k for k, v in CITY.items() if re.search(v, t)), None)
    outcome = classify_outcome(t)
    sub = re.search(r"(подач|подал|подавал|сдал|сдавал|био)", t)
    ds = [d for _, d in _dates(t, post.year) if d <= post]
    submitted = None
    if sub:
        after = [d for p, d in _dates(t, post.year) if p > sub.start() and d <= post]
        submitted = after[0] if after else None
    decided = max(ds) if ds else None
    days = (decided - submitted).days if submitted and decided and decided > submitted else None
    mdays = re.search(r"(\d{2,3})\s*(?:календарн\w*\s*)?(?:дн|день)", t)
    if not days and mdays:
        days = int(mdays[1])
    if days is not None and not 3 <= days <= 150:
        days = None
    entries = "multiple" if re.search(r"мульт|многократ", t) else "single" if re.search(r"однократ|под даты|строго", t) else None
    return {"case_id": f"sc_{m['id']}", "posted": str(post), "country": country, "city": city, "outcome": outcome,
            "submitted": str(submitted) if submitted else None, "processing_days": days, "entries": entries,
            "source": f"https://t.me/{CHANNEL}/{m['id']}", "excerpt": " ".join(m["text"].split())[:300]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("exports", nargs="+", help="папки ChatExport_… из Telegram Desktop (формат HTML)")
    ap.add_argument("--out", default=str(ROOT / "data" / "cases.json"))
    a = ap.parse_args()

    messages = {}
    for folder in a.exports:
        part = parse_export(folder)
        print(f"{folder}: {len(part)} сообщений")
        messages.update(part)
    msgs = sorted(messages.values(), key=lambda m: m["id"])
    stat = [m for m in msgs if "#стат" in m["text"].lower() or "для статистики" in m["text"].lower()]
    cases = [c for c in (extract(m) for m in stat) if c]
    Path(a.out).write_text(json.dumps(cases, ensure_ascii=False, indent=1), encoding="utf-8")

    first, last = msgs[0]["date"][:10], msgs[-1]["date"][:10]
    print(f"\nВсего сообщений без дублей: {len(msgs)} ({first} — {last})")
    print(f"Отчётов #статистика: {len(stat)}, кейсов со страной: {len(cases)} → {a.out}")
    with_days = Counter(c["country"] for c in cases if c["processing_days"])
    print("Кейсов со сроком по странам:", ", ".join(f"{k} {v}" for k, v in with_days.most_common()))
    for k, _ in with_days.most_common(6):
        d = [c["processing_days"] for c in cases if c["country"] == k and c["processing_days"]]
        print(f"  {k}: медиана {statistics.median(d):.0f} дн. по {len(d)} кейсам")


if __name__ == "__main__":
    main()
