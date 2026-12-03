"""
Talent Pilot — Intelligent Career Agent
FastAPI Backend Entry Point
"""

from pathlib import Path
import sys

# Ensure backend directory is importable regardless of working directory (e.g. repo root / Vercel)
_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
import uvicorn

from routers import resume, evaluate, plan, quiz, interview, jobs, progress, auth

# ─────────────────────────────────────────────
# App Initialisation
# ─────────────────────────────────────────────
app = FastAPI(
    title="Talent Pilot — Intelligent Career Agent",
    description=(
        "An AI-powered platform bridging education and employability. "
        "Provides resume parsing, personalised upskilling plans, "
        "AI interview simulation, dynamic resource fetching, and career analytics."
    ),
    version="1.0.0",
    docs_url="/docs",          # Swagger UI
    redoc_url="/redoc",        # ReDoc alternative
    openapi_url="/openapi.json",
)

# ─────────────────────────────────────────────
# CORS & API Prefix Normalization Middleware
# ─────────────────────────────────────────────
class StripApiPrefixMiddleware:
    """Allow requests prefixed with /api (e.g. Vercel rewrites) to match FastAPI routes."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            if path == "/api":
                scope = {**scope, "path": "/", "raw_path": b"/"}
            elif path.startswith("/api/"):
                stripped = path[4:]
                scope = {**scope, "path": stripped, "raw_path": stripped.encode("ascii", errors="ignore")}
        await self.app(scope, receive, send)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(StripApiPrefixMiddleware)

# ─────────────────────────────────────────────
# Router Registration
# ─────────────────────────────────────────────
app.include_router(auth.router,      prefix="/auth",      tags=["Authentication"])
app.include_router(resume.router,    prefix="/resume",    tags=["Resume Intelligence"])
app.include_router(evaluate.router,  prefix="/evaluate",  tags=["Evaluation"])
app.include_router(plan.router,      prefix="/plan",      tags=["Upskilling Planner"])
app.include_router(quiz.router,      prefix="/quiz",      tags=["Quiz Engine"])
app.include_router(interview.router, prefix="/interview", tags=["AI Interview Simulator"])
app.include_router(jobs.router,      prefix="/jobs",      tags=["Job Recommendations"])
app.include_router(progress.router,  prefix="/progress",  tags=["Career Dashboard"])

# ─────────────────────────────────────────────
# Root redirect → Swagger docs
# ─────────────────────────────────────────────
@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse(url="/docs")

@app.get("/health", tags=["System"])
async def health_check():
    return {"status": "ok", "service": "Talent Pilot API", "version": "1.0.0"}

# ─────────────────────────────────────────────
# Exception Handlers for Graceful Degradation
# ─────────────────────────────────────────────
from fastapi.responses import JSONResponse
import httpx


@app.exception_handler(Exception)
async def openai_exception_handler(request, exc):
    openai_mod = sys.modules.get("openai")
    if openai_mod and isinstance(exc, openai_mod.APIError):
        err_str = str(exc).lower()
        if "insufficient_quota" in err_str or "429" in err_str:
            return JSONResponse(
                status_code=402,
                content={"detail": "OpenAI API Quota Exceeded (429). Please top-up your OpenAI credits or update the API Key in the .env file to use AI features."},
            )
        return JSONResponse(status_code=400, content={"detail": f"OpenAI API Error: {str(exc)}"})
    raise exc


@app.exception_handler(httpx.HTTPStatusError)
async def httpx_exception_handler(request, exc):
    return JSONResponse(
        status_code=400, 
        content={"detail": f"External API request failed ({exc.response.status_code}). This typically happens if the API keys in your .env are empty (e.g. YouTube, NewsAPI)."}
    )


# ─────────────────────────────────────────────
# Dev entry point
# ─────────────────────────────────────────────
if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
