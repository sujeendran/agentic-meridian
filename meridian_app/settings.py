"""Paths and environment for Meridian App v2.

Everything the app writes lives under the var dir (default `meridian_app/var`,
override with MERIDIAN_APP_VAR, which tests do). Paths are functions so a test
can change the env var before use.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

APP_DIR = Path(__file__).resolve().parent
REPO_DIR = APP_DIR.parent
load_dotenv(APP_DIR / ".env")

# Meridian picks its backend at import time. The app standardizes on TF
# (float32, ~2x faster than JAX on this GPU); workers inherit this.
os.environ.setdefault("MERIDIAN_BACKEND", "tensorflow")


def var_dir() -> Path:
    path = Path(os.environ.get("MERIDIAN_APP_VAR", APP_DIR / "var"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return var_dir() / "app.db"


def sessions_db_path() -> Path:
    return var_dir() / "sessions.db"


def projects_dir() -> Path:
    path = var_dir() / "projects"
    path.mkdir(parents=True, exist_ok=True)
    return path


def enabled_recipes() -> set[str]:
    """Client-specific recipes this install offers to every project (MERIDIAN_APP_RECIPES,
    comma-separated names). Empty by default: projects see a client recipe only once
    they have packages built with it."""
    return {n.strip() for n in os.environ.get("MERIDIAN_APP_RECIPES", "").split(",") if n.strip()}


def worker_env(lane: str) -> dict[str, str]:
    """Environment for a worker subprocess on the given lane ("gpu" or "cpu")."""
    env = dict(os.environ)
    env["MERIDIAN_BACKEND"] = "tensorflow"
    env["PYTHONUNBUFFERED"] = "1"
    env["TF_CPP_MIN_LOG_LEVEL"] = env.get("TF_CPP_MIN_LOG_LEVEL", "2")
    if lane == "gpu":
        env["TF_FORCE_GPU_ALLOW_GROWTH"] = "true"
    else:
        # Never touch the GPU from the CPU lane: no PTX JIT, no memory grab
        # while a fit is running.
        env["CUDA_VISIBLE_DEVICES"] = "-1"
    return env


SECRET_ENV_PREFIXES = ("DATABRICKS_", "LITELLM_", "OPENAI_", "ANTHROPIC_", "AWS_", "AZURE_",
                       "GOOGLE_API", "GEMINI_", "HF_", "GITHUB_", "GH_")


def scrubbed_env(lane: str = "cpu") -> dict[str, str]:
    """worker_env without credentials, for running LLM-written code."""
    return {k: v for k, v in worker_env(lane).items()
            if not k.startswith(SECRET_ENV_PREFIXES) and "TOKEN" not in k and "SECRET" not in k
            and "PASSWORD" not in k and not k.endswith("_KEY")}
