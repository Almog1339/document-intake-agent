from fastapi import FastAPI

from app.api import health, invoices
from app.logs import configure_logging

configure_logging()

app = FastAPI(title="Enterprise Document Intake Agent")
app.include_router(health.router)
app.include_router(invoices.router)
