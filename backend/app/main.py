"""FastAPI application entry point and process-scoped resources."""
# OOOGER BOOGER 
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.dependencies import Resources
from app.api.routes import ask, documents, health, search
from app.config import get_settings
from app.generation.base import build_llm_provider
from app.ingestion.embeddings import build_embedding_provider
from app.services.ask import AskUnavailableError, build_retrieval


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.embedding_dimensions != 1536:
        raise RuntimeError("Embedding dimensions must match the database vector size (1536)")

    embedder = build_embedding_provider(settings)
    llm = build_llm_provider(settings)
    timeout = settings.model_request_timeout_seconds
    engine = create_engine(
        settings.sqlalchemy_database_url,
        pool_pre_ping=True,
        pool_timeout=timeout,
        hide_parameters=True,
        connect_args={
            "connect_timeout": math.ceil(timeout),
            "options": f"-c statement_timeout={math.ceil(timeout * 1000)}",
        },
    )
    try:
        session_factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
        application.state.resources = Resources(settings, session_factory, embedder, llm)
        application.state.retrieval = build_retrieval(
            settings, session_factory=session_factory, embedder=embedder, llm=llm,
        )
        application.state.body_limit = 12 * settings.max_question_chars + 1024
        yield
    finally:
        engine.dispose()


app = FastAPI(lifespan=lifespan)
app.include_router(health.router)
app.include_router(ask.router)
app.include_router(search.router)
app.include_router(documents.router)


@app.exception_handler(AskUnavailableError)
async def unavailable(_request: Request, error: AskUnavailableError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, _error: RequestValidationError) -> JSONResponse:
    # Error locations and input values can contain arbitrary request text.
    return JSONResponse(status_code=422, content={"detail": "Invalid request"})
