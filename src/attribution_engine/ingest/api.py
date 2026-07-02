"""Ingest API."""

from fastapi import FastAPI

app = FastAPI(title="Attribution Engine - Ingest")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
