"""Application configuration loaded from environment variables."""

from dataclasses import dataclass
import os
from pathlib import Path
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    """Runtime settings for API keys and repository targets."""

    github_token: str | None = os.getenv("GITHUB_TOKEN") or None
    github_default_repo: str | None = os.getenv("GITHUB_DEFAULT_REPO") or None
    openrouter_api_key: str | None = os.getenv("OPENROUTER_API_KEY") or None
    groq_api_key: str | None = os.getenv("GROQ_API_KEY") or None
    gemini_api_key: str | None = os.getenv("GEMINI_API_KEY") or None
    anthropic_api_key: str | None = os.getenv("ANTHROPIC_API_KEY") or None


settings = Settings()
