"""Run D1 alone: `uvicorn app.forecast.standalone:app`. In the shared app, include the router."""
from fastapi import FastAPI

from .api import router

app = FastAPI(title="GRI D1 Occupancy & Revenue Forecast")
app.include_router(router)
