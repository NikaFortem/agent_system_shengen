"""Ручная разметка для проверки LLM-судьи (лекция 6): двое из команды размечают независимо.

1) Подготовить файлы для разметки — по одному на человека, без вердикта судьи и без чужих ответов:

    python scripts/label_judge.py prepare out/evals/<время>/to_label.yaml --people anna boris

   В evals/labeling/<имя>.yaml попадают ответы агента из прогона и примеры из evals/judge_labels.yaml
   (поле human очищено). Каждый сам ставит human: pass или human: fail, не глядя в файл другого.

   Удобнее размечать в терминале: скрипт сам показывает примеры по одному и сохраняет ответ сразу
   (можно прерваться и продолжить):

    python scripts/label_judge.py label evals/labeling/anna.yaml

2) Свести разметку:

    python scripts/label_judge.py merge evals/labeling/anna.yaml evals/labeling/boris.yaml

   Печатает согласие людей между собой (доля совпадений и каппа Коэна), пишет совпавшие вердикты
   в evals/judge_labels.yaml, а расхождения — в evals/labeling/disputed.yaml. Расхождения обсудите,
   впишите общий вердикт в поле human файла disputed.yaml и запустите merge ещё раз с --resolved:

    python scripts/label_judge.py merge evals/labeling/anna.yaml evals/labeling/boris.yaml \
        --resolved evals/labeling/disputed.yaml

3) Проверить судью на этой разметке: python run_evals.py --check-judge
"""
import argparse
import random
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
LABELS = ROOT / "evals" / "judge_labels.yaml"
WORK = ROOT / "evals" / "labeling"
FIELDS = ("id", "criterion", "message", "tool_results", "answer")
IDS_MAP = WORK / "ids_map.yaml"        # ex_01 → настоящий id; только у того, кто сводит, разметчикам не отправлять


def _load(path):
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []


def _dump(items, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(yaml.safe_dump(items, allow_unicode=True, sort_keys=False, width=120), encoding="utf-8")


def prepare(args):
    items, seen = [], set()
    sources = [_load(args.to_label)] + ([] if args.no_existing else [_load(LABELS)])
    for src in sources:
        for x in src:
            key = (x["criterion"], x["message"], x["answer"])
            if key in seen:
                continue
            seen.add(key)
            items.append({**{k: x.get(k, "") for k in FIELDS}, "human": None})
    # Настоящие id подсказывают ответ (normal_france_no_source), а пары «верный/испорченный» стоят рядом.
    # Поэтому перемешиваем с фиксированным зерном и даём нейтральные id; соответствие — в ids_map.yaml.
    random.Random(20261214).shuffle(items)
    ids = {}
    for n, x in enumerate(items, 1):
        ids[f"ex_{n:02d}"] = x["id"]
        x["id"] = f"ex_{n:02d}"
    _dump(ids, IDS_MAP)
    for person in args.people:
        _dump(items, WORK / f"{person}.yaml")
        print(f"{WORK / (person + '.yaml')}: {len(items)} примеров, поле human пустое")
    print("Каждый ставит human: pass или human: fail сам, не глядя в файл другого. Вердикта судьи в файлах нет.")
    return 0


def label(args):
    path = Path(args.file)
    items = _load(path)
    todo = [i for i, x in enumerate(items) if x.get("human") not in ("pass", "fail")]
    print(f"{path.name}: размечено {len(items) - len(todo)} из {len(items)}. "
          "p — ответ выполняет критерий, f — не выполняет, s — пропустить, q — выйти (всё уже сохранено).")
    for n, i in enumerate(todo, 1):
        x = items[i]
        data = (x.get("tool_results") or "(инструменты не вызывались)").replace("\n", " ")
        print("\n" + "=" * 100)
        print(f"[{n}/{len(todo)}] {x['id']}")
        print(f"КРИТЕРИЙ:  {x['criterion']}")
        print(f"ВОПРОС:    {x['message']}")
        print(f"ДАННЫЕ:    {data[:900]}{' …' if len(data) > 900 else ''}")
        print(f"ОТВЕТ АГЕНТА:\n{x['answer']}")
        while True:
            try:
                key = input("Выполняет критерий? [p/f/s/q]: ").strip().lower()
            except EOFError:
                key = "q"
            if key in ("p", "f", "s", "q", "з", "а", "ы", "й"):
                break
        key = {"з": "p", "а": "f", "ы": "s", "й": "q"}.get(key, key)          # русская раскладка
        if key == "q":
            break
        if key == "s":
            continue
        x["human"] = "pass" if key == "p" else "fail"
        _dump(items, path)
    left = sum(x.get("human") not in ("pass", "fail") for x in items)
    print(f"\nСохранено в {path}. Осталось без разметки: {left}.")
    return 0


def kappa(pairs):
    n = len(pairs)
    if not n:
        return None
    po = sum(a == b for a, b in pairs) / n
    pa = sum(a == "pass" for a, _ in pairs) / n
    pb = sum(b == "pass" for _, b in pairs) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def merge(args):
    a, b = _load(args.first), _load(args.second)
    names = (Path(args.first).stem, Path(args.second).stem)
    by_b = {x["id"]: x for x in b}
    resolved = {x["id"]: x.get("human") for x in _load(args.resolved)} if args.resolved else {}
    pairs, agreed, disputed, missing = [], [], [], []
    for x in a:
        y = by_b.get(x["id"])
        ha, hb = x.get("human"), (y or {}).get("human")
        if ha not in ("pass", "fail") or hb not in ("pass", "fail"):
            missing.append(x["id"])
            continue
        pairs.append((ha, hb))
        base = {k: x.get(k, "") for k in FIELDS}
        if ha == hb:
            agreed.append({**base, "human": ha, "labeled_by": list(names)})
        elif resolved.get(x["id"]) in ("pass", "fail"):
            agreed.append({**base, "human": resolved[x["id"]], "labeled_by": list(names),
                           "note": f"разошлись ({names[0]}: {ha}, {names[1]}: {hb}), решили вместе"})
        else:
            disputed.append({**base, names[0]: ha, names[1]: hb, "human": None})
    if missing:
        print(f"Не размечено у кого-то из двоих: {len(missing)} ({', '.join(missing[:5])}…). Доразметьте и повторите.")
        return 1
    k = kappa(pairs)
    same = sum(p == q for p, q in pairs)
    print(f"Люди совпали в {same} из {len(pairs)} ({100 * same / len(pairs):.0f}%), каппа Коэна {k:.2f}.")
    if disputed:
        _dump(disputed, WORK / "disputed.yaml")
        print(f"Расхождений {len(disputed)}: {WORK / 'disputed.yaml'}. Обсудите, впишите human и повторите с --resolved.")
        return 1
    real = _load(IDS_MAP) if IDS_MAP.exists() else {}
    if isinstance(real, dict):
        for x in agreed:
            x["id"] = real.get(x["id"], x["id"])
    _dump(agreed, LABELS)
    fails = sum(x["human"] == "fail" for x in agreed)
    print(f"{LABELS}: {len(agreed)} примеров ({len(agreed) - fails} pass, {fails} fail). "
          "Дальше: python run_evals.py --check-judge")
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("prepare")
    pp.add_argument("to_label")
    pp.add_argument("--people", nargs=2, required=True, metavar=("ИМЯ1", "ИМЯ2"))
    pp.add_argument("--no-existing", action="store_true", help="не добавлять примеры из evals/judge_labels.yaml")
    pl = sub.add_parser("label", help="разметить свой файл в терминале")
    pl.add_argument("file")
    pm = sub.add_parser("merge")
    pm.add_argument("first")
    pm.add_argument("second")
    pm.add_argument("--resolved")
    a = p.parse_args()
    return {"prepare": prepare, "label": label, "merge": merge}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
