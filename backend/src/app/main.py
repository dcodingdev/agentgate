"""FastAPI application entry point with lifespan management."""

import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator
# pyrefly: ignore[missing-import]
from fastapi import FastAPI
# pyrefly: ignore[missing-import]
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router as runs_router
from app.config import get_settings
from app.database.connection import close_db, init_db
from app.tools.mcp_auth import MCPAuthMiddleware
from app.tools.mcp_client import close_mcp_client, init_mcp_client
from app.tools.repo_tools_server import mcp_app
from app.agents.graph import build_graph
from app.utils.redaction import SecretRedactingFilter

# Configure structured logging with secret redaction filter
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
_redacting_filter = SecretRedactingFilter()
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_redacting_filter)
logging.getLogger().addFilter(_redacting_filter)
logger = logging.getLogger("agentgate")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan context manager for database, checkpointer, and graph initialization.

    The internal MCP server is mounted at /tools (SSE transport). Individual
    tool calls open short-lived SSE connections via tool_gateway.call_mcp_tool
    with a 5-second timeout; each connection initializes its own session, so no
    long-running session_manager.run() is needed in the lifespan.
    """
    settings = get_settings()
    logger.info("Initializing AgentGate backend (Debug: %s)...", settings.debug)

    # 1. Initialize PostgreSQL Connection Pool & Checkpointer
    pool, checkpointer = await init_db()

    # 2. Initialize MultiServer MCP Client (GitHub REST)
    await init_mcp_client()

    # 3. Assemble and compile StateGraph with checkpointer
    graph = build_graph(checkpointer=checkpointer)
    app.state.graph = graph
    app.state.pool = pool
    app.state.checkpointer = checkpointer

    logger.info("AgentGate initialization complete. Ready to receive requests.")
    yield

    # Teardown on shutdown
    logger.info("Shutting down AgentGate backend...")
    await close_mcp_client()
    await close_db()
    logger.info("AgentGate shutdown complete.")


# Initialize FastAPI app
settings = get_settings()

app = FastAPI(
    title="AgentGate API",
    description="Autonomous SWE Agent system with LangGraph, MCP, E2B Sandbox, and HITL guardrails.",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS Middleware (Honors exact production origins from CORS_ORIGINS; tightens Vercel previews to project domain)
vercel_preview_regex = (
    r"^https://agentgate(-[a-z0-9-]+)?\.vercel\.app$"
    if any("vercel.app" in o for o in settings.cors_origins)
    else None
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=vercel_preview_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=[
        "accept",
        "accept-language",
        "authorization",
        "cache-control",
        "content-type",
        "last-event-id",
        "x-access-code",
    ],
)

# Security headers middleware (HSTS, X-Content-Type-Options) — protects all API responses
@app.middleware("http")
async def security_headers_middleware(request, call_next):
    response = await call_next(request)
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    return response


# Auth middleware for /tools — added first so it wraps the mounted MCP app
app.add_middleware(MCPAuthMiddleware)

# Mount internal MCP server (risk scorer + test parser) at /tools.
# Clients connect to /tools/mcp (SSE endpoint) with X-Internal-Token header.
app.mount("/tools", mcp_app)

# Mount routes under both /api/v1 and root prefixes
app.include_router(runs_router, prefix="/api/v1")
app.include_router(runs_router)


@app.get("/health", tags=["System"])
async def health_check() -> dict:
    """Service health check endpoint."""
    return {"status": "healthy", "service": "agentgate-backend", "version": "0.1.0"}


@app.get("/", tags=["System"])
async def root() -> dict:
    """Service root endpoint."""
    return {
        "message": "Welcome to AgentGate SWE Agent Backend",
        "docs_url": "/docs",
        "health_url": "/health",
    }


if __name__ == "__main__":
    # pyrefly: ignore[missing-import]
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.fastapi_host,
        port=settings.fastapi_port,
        reload=settings.debug,
    )
