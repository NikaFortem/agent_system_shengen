"""Цикл агента: модель предлагает шаг → код проверяет и выполняет → результат в контекст → снова модель."""
import json

from .data import VisaStore
from .providers import make_provider
from .security import as_data, detect_injection
from .tools import TOOLS, Session, err, execute_tool, tool_specs

RETRYABLE = ("timeout", "unavailable", "rate_limit")

SYSTEM = """Ты помощник по шенгенским визам для граждан России. Отвечай по-русски, коротко и по делу.
Цифры (сроки, доли отказов) бери только из результатов инструментов и не придумывай. Указывай источник.
Если инструмент вернул ошибку — прочитай type и hint: исправь аргументы, уточни у пользователя
или честно скажи, что данные сейчас недоступны. Не выдумывай ответ вместо данных.
Добавление в календарь выполняется только после подтверждения пользователем — не утверждай,
что пользователь согласен, это проверяет система. Сегодня {today}."""


class ModelUnavailable(Exception):
    """Модель не ответила даже после повтора. Сервис превращает это в 503."""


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
        status = self._action_status()
        answer = self._loop(None)
        return f"**{status}**\n\n{answer}" if status else answer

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
            self.trace("tool", name, c["arguments"], res)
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

    def _loop(self, confirm) -> str:
        for step in range(self.cfg["agent"]["max_steps"]):
            out = None
            for attempt in range(2):                      # вызов модели без последствий — один повтор
                try:
                    out = self.provider.chat(self.messages, self.tools)
                    break
                except Exception as e:  # noqa: BLE001
                    self.trace("model_error", attempt + 1, type(e).__name__)
            if out is None:
                if self.raise_on_model_error:
                    raise ModelUnavailable()
                self.trace("final", "model unavailable")
                return "Сервис временно недоступен, попробуйте через минуту."
            calls = out.get("tool_calls") or []
            self.messages.append({"role": "assistant", "content": out.get("content"), "tool_calls": calls})
            if not calls:
                self.trace("final", out.get("content"))
                return out.get("content") or ""
            self.trace("model", step + 1, calls)
            if confirm is None:                               # режим UI: карточка вместо input()
                def confirm(name, card):
                    raise PendingConfirmation(card)
            self._run_calls(calls, confirm)
        msg = "Не удалось уложиться в лимит шагов. Попробуйте переформулировать вопрос."
        self.trace("final", msg)
        self.messages.append({"role": "assistant", "content": msg, "tool_calls": []})
        return msg
