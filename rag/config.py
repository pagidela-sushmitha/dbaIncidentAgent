"""Configure the runbook knowledge-base tool (reused from my Week 2 RAG project).

Load .env before importing LangChain, LangGraph, or their tracing clients.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
# Keep this module free of LangChain imports. Entrypoints import it first so
# tracing settings are available when LangChain/LangSmith initialize.
load_dotenv(ROOT_DIR / ".env", override=False)

NEBIUS_API_KEY = os.getenv("NEBIUS_API_KEY", "").strip()
NEBIUS_BASE_URL = os.getenv(
    "NEBIUS_BASE_URL", "https://api.tokenfactory.nebius.com/v1/"
).strip() or "https://api.tokenfactory.nebius.com/v1/"
EMBED_MODEL = os.getenv("EMBED_MODEL", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
FAST_LLM_MODEL = os.getenv("FAST_LLM_MODEL", "").strip()
missing_models = [name for name, value in (
    ("LLM_MODEL", LLM_MODEL),
    ("FAST_LLM_MODEL", FAST_LLM_MODEL),
) if not value]
if missing_models:
    raise RuntimeError(f"Missing required model settings in .env: {', '.join(missing_models)}")
LANGSMITH_TRACING = os.getenv("LANGSMITH_TRACING", "false").strip().lower()
LANGSMITH_API_KEY = os.getenv("LANGSMITH_API_KEY", "").strip()
LANGSMITH_PROJECT = os.getenv("LANGSMITH_PROJECT", "dba-incident-agent").strip() or "dba-incident-agent"

# LangChain/LangGraph read tracing settings directly from the environment.
os.environ.setdefault("LANGSMITH_TRACING", LANGSMITH_TRACING)
os.environ["LANGSMITH_PROJECT"] = LANGSMITH_PROJECT

if not NEBIUS_API_KEY:
    raise RuntimeError(
        "NEBIUS_API_KEY is missing. Copy .env.example to .env and set your Nebius API key."
    )
