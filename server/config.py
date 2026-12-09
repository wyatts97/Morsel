"""Settings, read from environment variables or a .env file in the project root."""
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env()

HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "8787"))

# Optional. The shared secret from before accounts: it still works as a token for the first admin account
# (so an existing widget or shortcut keeps working) and as the setup code for creating that account.
APP_TOKEN = os.getenv("APP_TOKEN", "")

# Who can create an account once the first (admin) account exists:
#   invite = only people with an invite link from an admin (default), open = anyone, closed = nobody.
REGISTRATION = os.getenv("REGISTRATION", "invite").strip().lower()
if REGISTRATION not in ("invite", "open", "closed"):
    REGISTRATION = "invite"

# The address people use to reach Morsel, e.g. https://morsel.example.com. Used in invite links and the
# widget setup in Settings. Empty = whatever address the page was opened at.
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip().rstrip("/")

DB_PATH = Path(os.getenv("DB_PATH", str(ROOT / "data" / "morsel.db")))

# Any OpenAI-compatible chat endpoint: Ollama, LM Studio, llama.cpp, vLLM, or a cloud API.
# Set LLM_BASE_URL=mock to run without a model (simple rule-based parser, for trying the app).
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:3b")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "90"))
# Extra JSON merged into every chat request, e.g. {"think": false} or provider-specific options.
LLM_EXTRA_BODY = json.loads(os.getenv("LLM_EXTRA_BODY", "{}") or "{}")
# Give the model the exact JSON shape to reply in (structured outputs). Servers that don't support it are
# detected and get plain JSON mode instead; set 0 to always use plain JSON mode.
LLM_JSON_SCHEMA = os.getenv("LLM_JSON_SCHEMA", "1") != "0"

# Free key from https://fdc.nal.usda.gov/api-key-signup (DEMO_KEY is heavily rate limited).
USDA_API_KEY = os.getenv("USDA_API_KEY", "DEMO_KEY")

# IANA timezone name used to decide what "today" is, e.g. America/Chicago. Empty = server's local time.
TIMEZONE = os.getenv("TIMEZONE", "")

# Lets the server run with a short APP_TOKEN. Only for local testing, never behind a tunnel.
ALLOW_INSECURE = os.getenv("ALLOW_INSECURE", "") == "1"

# Speech-to-text for the web app's mic (faster-whisper, runs on this machine).
# "base.en" is fast on CPU; "small.en" is more accurate; "off" disables voice in the app.
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base.en")
WHISPER_MODEL = "" if WHISPER_MODEL.lower() in ("", "off", "none") else WHISPER_MODEL
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "auto")  # auto, cpu or cuda
# 1 = fastest (greedy). 5 is slightly more accurate but takes about twice as long on a CPU.
WHISPER_BEAM_SIZE = max(1, int(os.getenv("WHISPER_BEAM_SIZE", "1")))
MAX_AUDIO_MB = float(os.getenv("MAX_AUDIO_MB", "15"))
