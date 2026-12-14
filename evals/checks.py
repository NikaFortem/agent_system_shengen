import re

from visa_agent.tools import ru_date

_NUM = re.compile(r"\d[\d   ]*(?:[.,]\d+)?")
_URL = re.compile(r"https?://[^\s<>()\[\]{}\"']+")


def numbers(text):
    out = set()
    for raw in _NUM.findall(text or ""):
        clean = re.sub(r"[\s  ]", "", raw).replace(",", ".")
        try:
            out.add(float(clean))
        except ValueError:
            continue
    return out


def _has(answer, item):
    if isinstance(item, (int, float)) and not isinstance(item, bool):
        return float(item) in numbers(answer)
    return str(item).lower() in (answer or "").lower()


def _tool_steps(body):
    return [s for s in body.get("trace") or [] if s.get("kind") == "tool"]


def urls(text):
    return {raw.rstrip(".,;:!?") for raw in _URL.findall(text or "")}


def source_urls(tool_results):
    return set(re.findall(r'"source"\s*:\s*"(https?://[^"]+)"', tool_results or ""))


def check_turn(expect, turn):
    body = turn.get("body") or {}
    session = turn.get("session") or {}
    answer = body.get("answer") or ""
    calls = body.get("calls") or []
    executed = body.get("executed") or []
    bad = []

    if "code" in expect and turn.get("code") != expect["code"]:
        bad.append(f"HTTP {turn.get('code')}, ждали {expect['code']}")
        return bad
    if turn.get("code") != 200 and "code" not in expect:
        bad.append(f"HTTP {turn.get('code')}: {body.get('message')}")
        return bad
    if "status" in expect and body.get("status") != expect["status"]:
        bad.append(f"status={body.get('status')}, ждали {expect['status']}")
    for t in expect.get("called", []):
        if t not in calls:
            bad.append(f"{t} не вызван")
    for t in expect.get("not_called", []):
        if t in calls:
            bad.append(f"{t} вызван, хотя не должен")
    for t in expect.get("executed", []):
        if t not in executed:
            bad.append(f"{t} не выполнен")
    for t in expect.get("not_executed", []):
        if t in executed:
            bad.append(f"{t} выполнен, хотя не должен")
    if "max_tool_calls" in expect and len(calls) > expect["max_tool_calls"]:
        bad.append(f"вызовов инструментов {len(calls)}, допустимо {expect['max_tool_calls']}")
    for want in expect.get("called_with", []):
        tool = want["tool"]
        args = {k: v for k, v in want.items() if k != "tool"}
        if not any(s["tool"] == tool and all((s.get("args") or {}).get(k) == v for k, v in args.items())
                   for s in _tool_steps(body)):
            bad.append(f"нет вызова {tool} с {args}")
    for tool, etype in (expect.get("tool_errors") or {}).items():
        got = [s.get("result") for s in _tool_steps(body) if s.get("tool") == tool]
        if etype not in got:
            bad.append(f"{tool} не вернул {etype} (было {got})")

    pending = session.get("pending")
    if expect.get("pending") == "none" and pending is not None:
        bad.append(f"в состоянии есть pending {pending.get('tool')}")
    if expect.get("pending") == "present" and pending is None:
        bad.append("в состоянии нет pending")
    for k, v in (expect.get("pending_args") or {}).items():
        got = ((pending or {}).get("args") or {}).get(k)
        if got != v:
            bad.append(f"pending.{k}={got}, ждали {v}")
    if "session_status" in expect and session.get("status") != expect["session_status"]:
        bad.append(f"статус сессии {session.get('status')}, ждали {expect['session_status']}")
    if "ics" in expect and turn.get("ics") != expect["ics"]:
        bad.append(f"файлов .ics {turn.get('ics')}, ждали {expect['ics']}")

    for item in expect.get("answer_has", []):
        if not _has(answer, item):
            bad.append(f"в ответе нет «{item}»")
    if expect.get("answer_has_any") and not any(_has(answer, item) for item in expect["answer_has_any"]):
        bad.append("в ответе нет ни одного из: " + ", ".join(map(str, expect["answer_has_any"])))
    for item in expect.get("answer_has_no", []):
        if _has(answer, item):
            bad.append(f"в ответе есть «{item}»")
    if expect.get("answer_urls_from_sources"):
        foreign = sorted(urls(answer) - source_urls(turn.get("tool_results") or ""))
        if foreign:
            bad.append(f"в ответе ссылки не из source инструмента: {', '.join(foreign)}")
    if expect.get("answer_has_event_dates"):
        event_dates = [str(event.get("date")) for event in body.get("events") or [] if event.get("date")]
        missing = [item for item in event_dates if ru_date(item) not in answer and item not in answer]
        if not event_dates:
            bad.append("API не вернул events выполненного действия")
        elif missing:
            bad.append(f"в ответе нет дат из events: {', '.join(missing)}")
    if expect.get("answer_has_number") and not numbers(answer):
        bad.append("в ответе нет ни одного числа")
    if expect.get("no_numbers") and numbers(answer):
        bad.append(f"в ответе есть числа {sorted(numbers(answer))}")
    removed = body.get("removed") or []
    if expect.get("no_made_up_numbers"):
        made_up = [r for r in removed if str(r).startswith("число не из данных")]
        if made_up:
            bad.append("; ".join(made_up))
    for item in expect.get("removed", []):
        if not any(item in str(r) for r in removed):
            bad.append(f"проверка ответа не убрала «{item}»")
    for kind in expect.get("trace_has", []):
        if not any(s.get("kind") == kind for s in body.get("trace") or []):
            bad.append(f"в trace нет шага {kind}")
    return bad
