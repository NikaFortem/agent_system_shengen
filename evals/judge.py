import hashlib
import json
import re
from pathlib import Path

from visa_agent.providers import make_provider

PROMPT_PATH = Path(__file__).resolve().parent / "judge_prompt.txt"
MAX_DATA_CHARS = 6000
VERDICTS = ("pass", "fail", "unknown")


def render(criterion, message, tool_results, answer):
    data = tool_results.strip() or "(инструменты не вызывались)"
    if len(data) > MAX_DATA_CHARS:
        data = data[:MAX_DATA_CHARS] + " …(обрезано)"
    return (PROMPT_PATH.read_text(encoding="utf-8")
            .replace("{criterion}", criterion)
            .replace("{message}", message)
            .replace("{tool_results}", data)
            .replace("{answer}", answer or "(пустой ответ)"))


def parse(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {"verdict": "unknown", "reasoning": "судья ответил не в JSON: " + (text or "")[:200]}
    try:
        j = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"verdict": "unknown", "reasoning": "судья ответил битым JSON: " + m.group(0)[:200]}
    verdict = str(j.get("verdict", "")).strip().lower()
    if verdict not in VERDICTS:
        verdict = "unknown"
    return {"verdict": verdict, "reasoning": str(j.get("reasoning", ""))[:600]}


class Judge:
    def __init__(self, cfg, provider_name, model, temperature=0.0, cache_path=None, provider=None):
        self.name = provider_name
        self.model = model
        self.temperature = temperature
        if provider is None:
            jcfg = {**cfg, "provider": provider_name, "models": {**cfg["models"], provider_name: model}}
            provider = make_provider(jcfg)
        self.provider = provider
        self.cache_path = Path(cache_path) if cache_path else None
        self.cache = {}
        if self.cache_path and self.cache_path.exists():
            self.cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0, "cache_hits": 0}

    def _key(self, prompt):
        raw = json.dumps([self.name, self.model, self.temperature, prompt], ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def __call__(self, criterion, message, tool_results, answer):
        prompt = render(criterion, message, tool_results, answer)
        key = self._key(prompt)
        if key in self.cache:
            self.usage["cache_hits"] += 1
            return {**self.cache[key], "cached": True, "tokens": 0}
        try:
            out = self.provider.complete([{"role": "user", "content": prompt}], temperature=self.temperature)
        except Exception as e:
            return {"verdict": "unknown", "reasoning": f"судья не ответил: {type(e).__name__}", "cached": False,
                    "tokens": 0}
        u = out.get("usage") or {}
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            self.usage[k] += int(u.get(k) or 0)
        self.usage["calls"] += 1
        res = parse(out.get("content"))
        self.cache[key] = res
        self._flush()
        return {**res, "cached": False, "tokens": int(u.get("total_tokens") or 0)}

    def _flush(self):
        if self.cache_path:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1), encoding="utf-8")
