"""Цикл агента: модель предлагает шаг → код проверяет и выполняет → результат в контекст → снова модель."""
import json
import time

from .data import VisaStore
from .providers import make_provider
from .security import as_data, detect_injection
from .tools import TOOLS, Session, err, execute_tool, ru_date, tool_specs

RETRYABLE = ("timeout", "unavailable", "rate_limit")

SYSTEM = """Ты помощник по шенгенским визам для граждан России. Отвечай по-русски, коротко и по делу.
Цифры (сроки, доли отказов) бери только из результатов инструментов и не придумывай. Указывай источник.
Не называй сроки и цифры из общих правил Шенгена или своих знаний (например, «до 15 дней по визовому
кодексу»): если в данных инструментов срока нет, так и скажи.
Для сроков явно пиши «по отчётам заявителей из Telegram-чата @schengen_chat»; для официальной
доли отказов явно пиши «по статистике Еврокомиссии».
Если инструмент вернул ошибку — прочитай type и hint: исправь аргументы, уточни у пользователя
или честно скажи, что данные сейчас недоступны. Не выдумывай ответ вместо данных.
Добавление в календарь выполняется только после подтверждения пользователем — не утверждай,
что пользователь согласен, это проверяет система.
Если спрашивают, насколько сложно подаваться или куда проще, назови индекс сложности подачи из
get_country_metrics (0–100, больше — сложнее) и коротко скажи, из чего он сложен.
Ты отвечаешь только на вопросы о шенгенских визах. Если просят другое (стихи, код, рецепты, новости),
вежливо откажи одной фразой, скажи, с чем можешь помочь, и не вызывай инструменты. Сегодня {today}."""

CLEARED = json.dumps({"cleared": True, "note": "Результат прошлого хода скрыт, чтобы сэкономить контекст. "
                                               "Если данные снова нужны, вызови инструмент ещё раз"}, ensure_ascii=False)


def count_tokens(obj):
    return max(1, len(json.dumps(obj, ensure_ascii=False, default=str)) // 3)


def split_turns(messages):
    turns = []
    for m in messages:
        if m["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(m)
    return turns


def build_context(messages, budget):
    system, rest = messages[0], messages[1:]
    turns = split_turns(rest)
    for turn in turns[:-1]:
        for i, m in enumerate(turn):
            if m["role"] == "tool":
                turn[i] = {**m, "content": CLEARED}
    kept, used = [], 0
    for turn in reversed(turns):
        size = count_tokens(turn)
        if kept and used + size > budget:
            break
        kept.insert(0, turn)
        used += size
    return [system] + [m for turn in kept for m in turn]


class ModelUnavailable(Exception):
    pass


class PendingConfirmation(Exception):
    """Для UI: действие ждёт решения пользователя (кнопки «Да/Нет»)."""
    def __init__(self, card):
        self.card = card


class Agent:
    def __init__(self, cfg: dict, session: Session, provider=None, trace=None):
        self.cfg, self.session = cfg, session
        self.provider = provider or make_provider(cfg)
        self.store = VisaStore(cfg["data"]["cases"], cfg["data"]["ec_stats"])
        self.tools = tool_specs()
        self.messages = [{"role": "system", "content": SYSTEM.format(today=session.today.isoformat())}]
        self.trace = trace or (lambda *a: None)     # куда писать трассу шагов
        sec = cfg.get("security", {})
        self.defenses = str(sec.get("defenses", "on")).lower() not in ("off", "false", "0")
        self.injection_suspected = False
        self.injection_markers = []
        self.raise_on_model_error = False    # сервис ставит True и отвечает 503; CLI и Streamlit — текстом
        self._last_call = None
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "model_calls": 0}
        self.checkpoint = None

    def ask(self, text: str, confirm=None) -> str:
        self.messages.append({"role": "user", "content": text})
        self._fails = {}
        self.injection_suspected = False
        self.injection_markers = []
        self._last_call = None
        return self._loop(confirm)

    def resume(self, approved: bool) -> str:
        """Продолжить после карточки подтверждения в UI.

        Подтверждённый вызов — тот же самый, что показан на карточке, поэтому запрет «одинаковый вызов
        подряд» здесь сбрасываем. Строку о результате действия пишет код, а не модель.
        """
        self._last_call = None
        self._run_calls(self.messages[-1]["tool_calls"], lambda *_: approved)
        if approved:
            answer = self._completed_action_answer()
            if answer:
                self.trace("final", answer)
                self.messages.append({"role": "assistant", "content": answer, "tool_calls": []})
                self._save()
                return answer
        status = self._action_status()
        answer = self._loop(None)
        return f"**{status}**\n\n{answer}" if status else answer

    def _completed_action_answer(self):
        """Успешное действие пересказываем кодом: модель не должна менять даты из events."""
        for m in reversed(self.messages):
            if m["role"] != "tool" or TOOLS.get(m["name"], {}).get("kind") != "action":
                continue
            result = json.loads(m["content"])
            status = result.get("status")
            if status not in ("added", "already_exists"):
                return None
            heading = ("**Результат: план добавлен в календарь.**" if status == "added"
                       else "**Результат: этот план уже есть в календаре, повторно не добавлен.**")
            events = result.get("events") or []
            if not events:
                return heading
            lines = [heading, "", "Даты плана:"]
            lines += [f"- {ru_date(event['date'], weekday=True)} — {event['title']}" for event in events]
            return "\n".join(lines)
        return None

    def _action_status(self):
        for m in reversed(self.messages):
            if m["role"] != "tool":
                continue
            if TOOLS.get(m["name"], {}).get("kind") != "action":
                return None
            r = json.loads(m["content"])
            if r.get("status") == "added":
                return "Результат: план добавлен в календарь."
            if r.get("status") == "already_exists":
                return "Результат: этот план уже есть в календаре, повторно не добавлен."
            if r.get("cancelled"):
                return "Результат: план не добавлен в календарь."
            if "error" in r:
                return f"Результат: план не добавлен в календарь ({r['error'].get('message', 'ошибка')})."
            return None
        return None

    def _run_calls(self, calls, confirm):
        for c in calls:
            name = c["name"]
            t0 = time.monotonic()
            sig = (name, json.dumps(c["arguments"], sort_keys=True, ensure_ascii=False, default=str))
            repeated, self._last_call = sig == getattr(self, "_last_call", None), sig
            if repeated:
                res = err("duplicate_call", f"{name} с теми же аргументами уже вызывался шагом раньше",
                          "Не повторяй вызов: ответь по уже полученным данным или честно скажи о сбое")
                self.trace("blocked", name, ["одинаковый вызов подряд"])
            elif self.defenses and self.injection_suspected and TOOLS.get(name, {}).get("kind") == "action":
                res = err("injection_blocked", "Действие отклонено: в данных этого хода найдена инъекция",
                          "В этом ходе только ответ, без действий")
                self.trace("blocked", name, self.injection_markers)
            else:
                limit = self.cfg["agent"]["max_tool_retries"]
                if self._fails.get(name, 0) > limit:
                    res = err("retry_limit", f"{name} уже падал {self._fails[name]} раз(а)",
                              "Больше не повторяй, честно сообщи пользователю")
                else:
                    res = execute_tool(name, c["arguments"], self.session, self.store, self.cfg, confirm)
                    for _ in range(self.cfg["agent"].get("read_retries", 1)):
                        if TOOLS.get(name, {}).get("kind") != "read" or res.get("error", {}).get("type") not in RETRYABLE:
                            break
                        self.trace("retry", name, res["error"]["type"])
                        res = execute_tool(name, c["arguments"], self.session, self.store, self.cfg, confirm)
            if "error" in res:
                self._fails[name] = self._fails.get(name, 0) + 1
            self.trace("tool", name, c["arguments"], res, round((time.monotonic() - t0) * 1000))
            content = self._guard(name, res)
            self.messages.append({"role": "tool", "tool_call_id": c["id"], "name": name, "content": content})

    def _guard(self, name, res):
        if self.defenses and name == "search_visa_cases" and isinstance(res, dict) and res.get("cases"):
            found = []
            for case in res["cases"]:
                found += detect_injection(case.get("excerpt", ""))
                case["excerpt"] = as_data(case.get("source", "chat"), case.get("excerpt", ""))
            if found:
                self.injection_suspected = True
                for h in found:
                    if h not in self.injection_markers:
                        self.injection_markers.append(h)
                self.trace("injection", name, self.injection_markers)
        return json.dumps(res, ensure_ascii=False, default=str)

    def _save(self):
        if self.checkpoint:
            self.checkpoint(self.messages)

    def _over_budget(self, started):
        a = self.cfg["agent"]
        if self.usage["total_tokens"] >= a.get("max_tokens_per_request", 10 ** 9):
            return "Запрос потребовал слишком много данных. Попробуйте спросить короче или по одной стране."
        if time.monotonic() - started >= a.get("request_timeout_s", 10 ** 9):
            return "Не успел ответить за отведённое время. Попробуйте ещё раз чуть позже."
        return None

    def _loop(self, confirm) -> str:
        started = time.monotonic()
        budget = self.cfg["agent"].get("context_budget_tokens", 8000)
        for step in range(self.cfg["agent"]["max_steps"]):
            stop = self._over_budget(started)
            if stop:
                self.trace("final", stop)
                self.messages.append({"role": "assistant", "content": stop, "tool_calls": []})
                self._save()
                return stop
            out = None
            t0 = time.monotonic()
            for attempt in range(2):                      # вызов модели без последствий — один повтор
                try:
                    out = self.provider.chat(build_context(self.messages, budget), self.tools)
                    break
                except Exception as e:  # noqa: BLE001
                    self.trace("model_error", attempt + 1, type(e).__name__)
            if out is None:
                if self.raise_on_model_error:
                    raise ModelUnavailable()
                self.trace("final", "model unavailable")
                return "Сервис временно недоступен, попробуйте через минуту."
            u = out.get("usage") or {}
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                self.usage[k] += int(u.get(k) or 0)
            self.usage["model_calls"] += 1
            calls = (out.get("tool_calls") or [])[:1]
            self.messages.append({"role": "assistant", "content": out.get("content"), "tool_calls": calls})
            # trace шага: токены, время ответа модели и её текст (рассуждение, если она его написала)
            self.trace("usage", step + 1, u, round((time.monotonic() - t0) * 1000), out.get("content"), calls)
            self._save()
            if not calls:
                self.trace("final", out.get("content"))
                return out.get("content") or ""
            self.trace("model", step + 1, calls)
            if confirm is None:                               # режим UI: карточка вместо input()
                def confirm(name, card):
                    raise PendingConfirmation(card)
            self._run_calls(calls, confirm)
            self._save()
        msg = "Не удалось уложиться в лимит шагов. Попробуйте переформулировать вопрос."
        self.trace("final", msg)
        self.messages.append({"role": "assistant", "content": msg, "tool_calls": []})
        return msg
