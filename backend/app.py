"""FastAPI entrypoint for the Self-Maintaining APIs service."""

from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse

app = FastAPI(title="Self-Maintaining APIs", version="0.1.0")

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


@app.get("/health")
def health() -> dict[str, str]:
    """Basic health check endpoint."""
    return {"status": "ok"}


@app.get("/")
def index() -> FileResponse:
    """Serve the frontend dashboard."""
    return FileResponse(FRONTEND_DIR / "index.html")
