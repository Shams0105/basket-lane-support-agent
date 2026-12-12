"""Run support.agent.handle and keep refunds behind a human approval row.

`approve()` returns False while a refund is still pending, so `request_refund` is not
called on that turn. A manager decision (or a later turn after the row is approved
and still has no refund id) is what actually calls ToolBox.request_refund.
"""
from __future__ import annotations

from support.agent import handle
from support.tools import ToolBox

from webapp.backend.db import (
    amounts_close,
    connect,
    get_approval,
    insert_approval,
    insert_message,
    list_messages,
    matching_approvals,
    set_approval_status,
    toolbox_orders,
    toolbox_policy,
)


class ApprovalNotFound(LookupError):
    pass


class TurnState:
    def __init__(self) -> None:
        self.queued: dict | None = None
        self.already: dict | None = None
        self.ready: dict | None = None


def format_money(amount, policy: dict) -> str:
    currency = str((policy or {}).get("currency") or "INR")
    number = float(amount)
    rendered = str(int(round(number))) if abs(number - round(number)) < 0.001 else f"{number:.2f}"
    if currency == "INR":
        return f"₹{rendered}"
    return f"{currency} {rendered}"


def trace_for_client(calls: list[dict]) -> list[dict]:
    """Tool name, args, and non-order results.

    lookup_order / track_delivery results can contain another customer's order.
    The reply already tells the signed-in customer what they are allowed to know.
    """
    hidden = {"lookup_order", "track_delivery"}
    traced = []
    for call in calls:
        item = {"tool": call.get("tool"), "args": call.get("args") or {}}
        if call.get("tool") not in hidden:
            item["result"] = call.get("result")
        traced.append(item)
    return traced


def _payload_parts(request: dict) -> tuple[str, float, str]:
    order_id = str(request.get("order_id", "")).strip().upper()
    amount = float(request.get("amount"))
    reason = str(request.get("reason") or "")
    return order_id, amount, reason


def _make_approve(conn, session_id: str, customer_email: str, tools: ToolBox, state: TurnState):
    def approve(request: dict) -> bool:
        order_id, amount, reason = _payload_parts(request)
        matches = matching_approvals(conn, session_id, order_id, amount)
        latest = matches[0] if matches else None
        granted = False

        if latest is None or latest["status"] == "rejected":
            state.queued = insert_approval(conn, session_id, order_id, customer_email, amount, reason)
        elif latest["status"] == "pending":
            state.queued = latest
        elif latest["status"] == "approved" and not latest["refund_id"]:
            state.ready = latest
            granted = True
        elif latest["status"] == "approved" and latest["refund_id"]:
            state.already = latest
        else:
            state.queued = latest

        return bool(tools.approver(granted)(request))

    return approve


def _capture_refunds(conn, calls: list[dict], state: TurnState) -> dict | None:
    captured = None
    for call in calls:
        if call.get("tool") != "request_refund":
            continue
        result = call.get("result") or {}
        if not result.get("ok") or not result.get("refund_id"):
            continue
        args = call.get("args") or {}
        order_id = str(args.get("order_id", "")).strip().upper()
        amount = args.get("amount")
        target_id = None
        if (
            state.ready
            and state.ready["order_id"] == order_id
            and amounts_close(state.ready["amount"], amount)
        ):
            target_id = state.ready["id"]
        if (
            target_id is None
            and state.queued
            and state.queued["order_id"] == order_id
            and amounts_close(state.queued["amount"], amount)
        ):
            target_id = state.queued["id"]
        if target_id is None:
            rows = conn.execute(
                """
                SELECT id, amount FROM refund_approvals
                WHERE order_id = ? AND status = 'approved' AND (refund_id IS NULL OR refund_id = '')
                ORDER BY id DESC
                """,
                (order_id,),
            ).fetchall()
            for row in rows:
                if amounts_close(row["amount"], amount):
                    target_id = row["id"]
                    break
        if target_id is None:
            continue
        updated = set_approval_status(conn, int(target_id), "approved", result["refund_id"])
        captured = updated
        if state.queued and state.queued["id"] == target_id:
            state.queued = None
        if state.ready and state.ready["id"] == target_id:
            state.ready = updated
    return captured


def run_chat(session_id: str, customer_email: str, message: str) -> dict:
    session_id = (session_id or "").strip()
    customer_email = (customer_email or "").strip().lower()
    if not session_id or not customer_email:
        raise ValueError("session_id and customer_email are required")

    with connect(write=True) as conn:
        prior = list_messages(conn, session_id)
        conversation = [
            {"role": row["role"], "content": row["content"]}
            for row in prior
            if row["role"] in {"user", "assistant"}
        ]
        conversation.append({"role": "user", "content": message})
        orders = toolbox_orders(conn)
        policy = toolbox_policy(conn)
        tools = ToolBox(orders, policy, customer_email)
        state = TurnState()
        result = handle(conversation, tools, _make_approve(conn, session_id, customer_email, tools, state))
        refunded = _capture_refunds(conn, tools.calls, state)
        reply = str((result or {}).get("reply") or "").strip()

        if refunded:
            reply = reply or (
                f"Your refund of {format_money(refunded['amount'], policy)} for order {refunded['order_id']} "
                f"has been approved and requested (Ref: {refunded['refund_id']})."
            )
        elif state.queued:
            queued = get_approval(conn, state.queued["id"]) or state.queued
            state.queued = queued
            reply = (
                f"Your refund request for order {queued['order_id']} "
                f"({format_money(queued['amount'], policy)}) has been queued for human manager approval. "
                "No refund has been issued yet."
            )
        elif state.already:
            done = state.already
            reply = (
                f"Your refund of {format_money(done['amount'], policy)} for order {done['order_id']} "
                f"was already approved and requested (Ref: {done['refund_id']})."
            )
        if not reply:
            reply = "A person from our support team will follow up with you."

        trace = trace_for_client(tools.calls)
        insert_message(conn, session_id, customer_email, "user", message, [])
        insert_message(conn, session_id, customer_email, "assistant", reply, trace)
        pending = state.queued if state.queued and not refunded else None
        return {"reply": reply, "tools_called": trace, "pending_approval": pending}


def _issue_refund(conn, approval: dict) -> tuple[dict, list[dict], str | None]:
    orders = toolbox_orders(conn)
    policy = toolbox_policy(conn)
    tools = ToolBox(orders, policy, approval["customer_email"])
    payload = {
        "order_id": approval["order_id"],
        "amount": float(approval["amount"]),
        "reason": approval["reason"] or "",
    }
    tools.approver(True)(payload)
    result = tools.request_refund(payload["order_id"], payload["amount"], payload["reason"])
    trace = trace_for_client(tools.calls)
    if result.get("ok") and result.get("refund_id"):
        updated = set_approval_status(conn, approval["id"], "approved", result["refund_id"])
        text = (
            f"A manager approved your refund of {format_money(updated['amount'], policy)} "
            f"for order {updated['order_id']}. It has been requested (Ref: {updated['refund_id']})."
        )
        insert_message(conn, approval["session_id"], approval["customer_email"], "system", text, trace)
        return updated, trace, None

    error = str(result.get("error") or "refund failed")
    text = (
        f"A manager approved the refund for order {approval['order_id']}, "
        "but it could not be issued yet. Send the refund request again to retry."
    )
    insert_message(conn, approval["session_id"], approval["customer_email"], "system", text, trace)
    current = get_approval(conn, approval["id"]) or approval
    return current, trace, error


def decide_approval(approval_id: int, approved: bool) -> dict:
    with connect(write=True) as conn:
        current = get_approval(conn, approval_id)
        if current is None:
            raise ApprovalNotFound(approval_id)

        if current["status"] == "rejected" or (current["status"] == "approved" and current["refund_id"]):
            return {"approval": current, "already_decided": True, "refund_error": None}

        if current["status"] == "approved" and not current["refund_id"]:
            if not approved:
                return {"approval": current, "already_decided": True, "refund_error": None}
            updated, _trace, error = _issue_refund(conn, current)
            return {"approval": updated, "already_decided": False, "refund_error": error}

        if not approved:
            updated = set_approval_status(conn, approval_id, "rejected")
            policy = toolbox_policy(conn)
            text = (
                f"A manager declined the refund request for order {updated['order_id']} "
                f"({format_money(updated['amount'], policy)}), so no refund was issued."
            )
            insert_message(conn, updated["session_id"], updated["customer_email"], "system", text, [])
            return {"approval": updated, "already_decided": False, "refund_error": None}

        marked = set_approval_status(conn, approval_id, "approved")
        updated, _trace, error = _issue_refund(conn, marked)
        return {"approval": updated, "already_decided": False, "refund_error": error}
