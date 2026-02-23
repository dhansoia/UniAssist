"""
UniAssist — Main FastAPI Application
"""
import sentry_sdk
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from app.config.settings import settings
from app.core.logging import setup_logging, logger
from app.api.v1.endpoints.webhook import router as webhook_router
from app.api.v1.endpoints.integrations import router as integrations_router


# ─────────────────────────────────────────────
# Sentry
# ─────────────────────────────────────────────

if settings.SENTRY_DSN:
    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.APP_ENV,
        traces_sample_rate=0.1,
    )


# ─────────────────────────────────────────────
# Rate Limiting
# ─────────────────────────────────────────────

limiter = Limiter(key_func=get_remote_address)


# ─────────────────────────────────────────────
# Lifespan
# ─────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    logger.info("uniassist_starting", env=settings.APP_ENV)

    # Verify DB connection on startup
    from app.core.database import engine
    from app.models.models import Base
    async with engine.begin() as conn:
        # Tables should be managed by Alembic in production
        # await conn.run_sync(Base.metadata.create_all)
        pass

    logger.info("uniassist_ready")
    yield

    logger.info("uniassist_shutdown")
    await engine.dispose()


# ─────────────────────────────────────────────
# App
# ─────────────────────────────────────────────

app = FastAPI(
    title="UniAssist API",
    description="Privacy-First AI Administrative Assistant for Indian Universities",
    version="1.0.0",
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
    lifespan=lifespan,
)

# Rate limiting
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://yourdomain.com"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)


# ─────────────────────────────────────────────
# Global exception handler
# ─────────────────────────────────────────────

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error("unhandled_exception", path=str(request.url), error=str(exc))
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"}
    )


# ─────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────

app.include_router(webhook_router, prefix=settings.API_V1_PREFIX)
app.include_router(integrations_router, prefix=settings.API_V1_PREFIX)


# ─────────────────────────────────────────────
# Health Check
# ─────────────────────────────────────────────

@app.get("/health")
async def health_check():
    """Health check endpoint for load balancer."""
    return {"status": "healthy", "service": settings.APP_NAME, "env": settings.APP_ENV}


@app.get("/")
async def root():
    return {"message": "UniAssist API", "version": "1.0.0"}
