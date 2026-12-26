from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import guide, health, invoices
from app.logs import configure_logging
from app.mcp_server import public_app

configure_logging()

mcp_app = public_app()


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp_app.router.lifespan_context(mcp_app):
        yield


app = FastAPI(title="Enterprise Document Intake Agent", lifespan=lifespan)
app.include_router(health.router)
app.include_router(invoices.router)
app.include_router(guide.router)
app.mount("/", mcp_app)  # Serves /mcp. Last, because it matches every path.
