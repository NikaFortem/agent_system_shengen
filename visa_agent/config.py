import os
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (без зависимостей): KEY=VALUE в окружение, если ещё не задано."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = re.split(r"\s+#", v, maxsplit=1)[0]          # «KEY=value   # комментарий»
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config(path: str | None = None) -> dict:
    _load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load(Path(path or ROOT / "config.yaml").read_text(encoding="utf-8"))
    cfg["provider"] = os.environ.get("VISA_AGENT_PROVIDER") or cfg["provider"]   # пустая переменная = как в конфиге  # удобно для демо
    if os.environ.get("VISA_AGENT_CASES"):
        cfg["data"]["cases"] = os.environ["VISA_AGENT_CASES"]
    if os.environ.get("VISA_AGENT_STATE_DB"):
        cfg["data"]["state_db"] = os.environ["VISA_AGENT_STATE_DB"]
    if os.environ.get("VISA_AGENT_CALENDAR_DIR"):
        cfg["data"]["calendar_dir"] = os.environ["VISA_AGENT_CALENDAR_DIR"]
    if os.environ.get("VISA_AGENT_AUDIT_LOG"):
        cfg["data"]["audit_log"] = os.environ["VISA_AGENT_AUDIT_LOG"]
    for k, v in cfg["data"].items():
        cfg["data"][k] = str(ROOT / v)
    if os.environ.get("VISA_AGENT_TODAY"):
        cfg["agent"]["today"] = os.environ["VISA_AGENT_TODAY"]
    cfg.setdefault("security", {})
    if os.environ.get("VISA_AGENT_DEFENSES"):
        cfg["security"]["defenses"] = os.environ["VISA_AGENT_DEFENSES"]
    cfg.setdefault("service", {})
    cfg["service"]["faults"] = os.environ.get("VISA_AGENT_FAULTS", cfg["service"].get("faults", ""))
    return cfg
