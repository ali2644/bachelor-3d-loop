"""Optional standalone detector service for a separate model virtualenv."""
from fastapi import FastAPI

from qs.failure_api import router

app = FastAPI(title="Print Failure Detector")
app.include_router(router)
