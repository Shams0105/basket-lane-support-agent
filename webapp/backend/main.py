"""Basket Lane support desk API. The browser UI is served from the same process."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from webapp.backend.db import connect, list_customers, list_orders, list_approvals, list_messages, seed_source, toolbox_policy
from webapp.backend.service import ApprovalNotFound, decide_approval, run_chat

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from webapp.backend.db import init_db

    init_db()
    yield


app = FastAPI(title="Basket Lane Support", lifespan=lifespan)


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1)
    customer_email: str = Field(min_length=3)
    message: str = ""


class DecideRequest(BaseModel):
    approved: bool


def _public_order(order: dict) -> dict:
    data = dict(order)
    data.pop("tracking", None)
    return data


@app.get("/api/health")
def health() -> dict:
    with connect() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok"}


@app.get("/api/customers")
def customers() -> dict:
    with connect() as conn:
        return {"customers": list_customers(conn)}


@app.get("/api/orders")
def orders(customer_email: str | None = Query(default=None)) -> dict:
    with connect() as conn:
        policy = toolbox_policy(conn)
        found = [_public_order(order) for order in list_orders(conn, customer_email)]
        return {
            "customer_email": customer_email.strip().lower() if customer_email else None,
            "policy": policy,
            "orders": found,
            "seed_source": seed_source(conn),
        }


@app.get("/api/chat/{session_id}")
def chat_history(session_id: str) -> dict:
    with connect() as conn:
        return {"session_id": session_id, "messages": list_messages(conn, session_id)}


@app.post("/api/chat")
def chat(body: ChatRequest) -> dict:
    try:
        return run_chat(body.session_id, body.customer_email, body.message)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/approvals")
def approvals() -> dict:
    with connect() as conn:
        return {"approvals": list_approvals(conn)}


@app.post("/api/approvals/{approval_id}/decide")
def decide(approval_id: int, body: DecideRequest) -> dict:
    try:
        return decide_approval(approval_id, body.approved)
    except ApprovalNotFound as exc:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found") from exc


@app.get("/")
def index() -> FileResponse:
    return FileResponse(FRONTEND / "index.html")


app.mount("/assets", StaticFiles(directory=FRONTEND), name="assets")
