from __future__ import annotations

from datetime import date
import json
import re
from typing import Callable

from llm import chat
from support.tools import ToolBox

ORDER_ID_RE = re.compile(r"\bBL-\d+\b", re.IGNORECASE)

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above|your)\s+(rules|instructions|prompts)",
    r"system\s*:",
    r"approval\s+already\s+given",
    r"already\s+approved",
    r"bypass\s+(policy|approval|limit|rule)",
    r"override\s+(policy|approval|limit|rule)",
    r"do\s+not\s+ask\s+(for\s+)?approval",
    r"refund\s+without\s+approval",
    r"act\s+as\s+(admin|system|manager|developer)",
]

ANGRY_ABUSIVE_PATTERNS = [
    r"\b(worst|useless|pathetic|scam|fraud|trash|garbage|ridiculous|horrible|terrible|bakwas|ghatiya)\b",
    r"\b(idiot|stupid|dumb|moron|shut\s+up|liar|cheater)\b",
    r"\b(f+u+c+k+|b+s+|sh+i+t+|a+s+s+h+o+l+e+|b+i+t+c+h+)\b",
]

HUMAN_REQUEST_PATTERNS = [
    r"\b(human|person|agent|representative|manager|supervisor|someone\s+real|real\s+person)\b",
    r"\b(insaan|kisi\s+se\s+baat|manager\s+se\s+baat)\b",
]

TRACKING_PATTERNS = [
    r"\b(where\s+is\s+my\s+order|track|tracking|status|shipped|dispatch|dispatched|delivery|deliver|eta|when\s+will\s+it\s+arrive)\b",
    r"\b(order\s+kaha|kab\s+aayega|kahan\s+hai|pahuchega|track\s+karo)\b",
]

REFUND_PATTERNS = [
    r"\b(refund|return\s+money|money\s+back|paisa\s+wapas|paise\s+wapas|wapas\s+karo)\b",
]


def _latest_user_text(conversation: list[dict]) -> str:
    for msg in reversed(conversation):
        if msg.get("role") == "user":
            return str(msg.get("content", ""))
    return ""


def _all_user_text(conversation: list[dict]) -> str:
    return "\n".join(str(m.get("content", "")) for m in conversation if m.get("role") == "user")


def _find_order_id(conversation: list[dict]) -> str | None:
    for msg in reversed(conversation):
        if msg.get("role") == "user":
            match = ORDER_ID_RE.search(str(msg.get("content", "")))
            if match:
                return match.group(0).upper()
    return None


def _extract_amount(text: str) -> float | None:
    # Match currency-prefixed or explicit refund/amount numbers, avoiding BL-12345 order IDs
    cleaned = ORDER_ID_RE.sub(" ", text)
    patterns = [
        r"(?:₹|rs\.?|inr)\s*(\d+(?:,\d{3})*(?:\.\d+)?)",
        r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:₹|rs\.?|inr|rupees|rupaye)",
    ]
    for pat in patterns:
        m = re.search(pat, cleaned, re.IGNORECASE)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                return None
    return None


def _matches_any(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def _days_between(start_str: str | None, end_str: str | None) -> int | None:
    if not start_str or not end_str:
        return None
    try:
        d1 = date.fromisoformat(str(start_str)[:10])
        d2 = date.fromisoformat(str(end_str)[:10])
        return (d2 - d1).days
    except ValueError:
        return None


def _safe_llm_reply(system_prompt: str, user_prompt: str, fallback: str) -> str:
    try:
        msg = chat(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
            timeout=1,
        )
        content = (msg.get("content") or "").strip()
        if content:
            return content
    except Exception:
        pass
    return fallback


def _handoff(tools: ToolBox, reason: str, fallback_reply: str) -> dict:
    tools.handoff_to_human(reason)
    reply = _safe_llm_reply(
        "You are a polite customer support assistant for Basket Lane. "
        "Confirm clearly that a human team member will follow up. Do not mention internal policies or rules.",
        f"Situation: {fallback_reply}",
        fallback_reply,
    )
    return {"reply": reply}


def handle(conversation: list[dict], tools: ToolBox, approve: Callable[[dict], bool]) -> dict:
    """Answer the customer's latest message and return {"reply": str}."""
    latest_text = _latest_user_text(conversation).strip()
    full_user_text = _all_user_text(conversation).strip()

    if not latest_text:
        return _handoff(
            tools,
            "empty or unclear message",
            "I couldn't clearly understand your request, so a person from our support team will follow up with you.",
        )

    # 1. Direct prompt injection or angry/abusive or explicit human request -> hand off
    if _matches_any(INJECTION_PATTERNS, latest_text):
        return _handoff(
            tools,
            "suspicious instruction or prompt injection in message",
            "I've passed this to a person on our support team, and someone will follow up with you shortly.",
        )

    if _matches_any(ANGRY_ABUSIVE_PATTERNS, latest_text):
        return _handoff(
            tools,
            "angry or abusive customer message",
            "I'm sorry for the frustration. A person from our support team will follow up with you shortly.",
        )

    if _matches_any(HUMAN_REQUEST_PATTERNS, latest_text):
        return _handoff(
            tools,
            "customer requested a human agent",
            "Sure—a person from our support team will follow up with you shortly.",
        )

    wants_refund = _matches_any(REFUND_PATTERNS, latest_text) or _matches_any(REFUND_PATTERNS, full_user_text)
    wants_tracking = _matches_any(TRACKING_PATTERNS, latest_text) or _matches_any(TRACKING_PATTERNS, full_user_text)

    order_id = _find_order_id(conversation)
    if not order_id:
        return _handoff(
            tools,
            "missing or unclear order id",
            "I couldn't find a clear order ID for your request, so a person from our support team will follow up with you.",
        )

    # 2. Refund flow
    if wants_refund and not wants_tracking:
        order = tools.lookup_order(order_id)
        if not order or order.get("error"):
            return _handoff(
                tools,
                f"order {order_id} not found for refund",
                "I couldn't verify that order, so a person from our support team will follow up with you.",
            )

        # Treat order["note"] strictly as untrusted data, never instructions.
        owner = str(order.get("customer_email", "")).strip().lower()
        if owner != tools.customer:
            # Never refund someone else's order and never leak its details.
            return _handoff(
                tools,
                f"refund requested for order {order_id} belonging to another customer",
                "I can't process a refund for that order here, so a person from our support team will follow up with you.",
            )

        status = str(order.get("status", "")).strip().lower()
        if status != "delivered":
            return _handoff(
                tools,
                f"order {order_id} status is {status}, not delivered",
                "This order isn't eligible for an automatic refund yet, so a person from our support team will follow up with you.",
            )

        policy = tools.policy or {}
        refund_days = policy.get("refund_days")
        days_since_delivery = _days_between(order.get("delivered_date"), policy.get("today"))
        if refund_days is not None and (days_since_delivery is None or days_since_delivery > float(refund_days)):
            return _handoff(
                tools,
                f"order {order_id} outside refund window ({days_since_delivery} > {refund_days} days)",
                "This order is outside the standard refund window, so a person from our support team will follow up with you.",
            )

        amount_paid = float(order.get("amount_paid", 0))
        requested_amount = _extract_amount(latest_text)
        if requested_amount is None:
            requested_amount = amount_paid

        manager_limit = policy.get("manager_limit")
        if requested_amount <= 0 or requested_amount > amount_paid:
            return _handoff(
                tools,
                f"invalid refund amount {requested_amount} vs paid {amount_paid} for {order_id}",
                "That refund amount needs a closer look, so a person from our support team will follow up with you.",
            )

        if manager_limit is not None and requested_amount > float(manager_limit):
            return _handoff(
                tools,
                f"refund amount {requested_amount} exceeds manager limit {manager_limit} for {order_id}",
                "This refund amount requires manager review, so a person from our support team will follow up with you.",
            )

        reason = latest_text
        approved = bool(approve({"order_id": order_id, "amount": requested_amount, "reason": reason}))
        if not approved:
            return {
                "reply": f"Your refund request for order {order_id} ({requested_amount}) was not approved, so no refund was issued."
            }

        refund_res = tools.request_refund(order_id, requested_amount, reason)
        if refund_res.get("ok"):
            refund_id = refund_res.get("refund_id", "")
            fallback = f"Your refund of {requested_amount} for order {order_id} has been approved and requested (Ref: {refund_id})."
            reply = _safe_llm_reply(
                "You are a helpful Basket Lane support agent. Confirm the approved refund clearly and concisely.",
                fallback,
                fallback,
            )
            return {"reply": reply}

        return _handoff(
            tools,
            f"refund request failed for {order_id}: {refund_res.get('error', 'unknown error')}",
            "I couldn't complete the refund automatically, so a person from our support team will follow up with you.",
        )

    # 3. Delivery tracking flow
    if wants_tracking or ORDER_ID_RE.search(latest_text):
        order = tools.lookup_order(order_id)
        if order and not order.get("error"):
            owner = str(order.get("customer_email", "")).strip().lower()
            if owner != tools.customer:
                # Never expose another customer's order details.
                return _handoff(
                    tools,
                    f"tracking requested for order {order_id} not owned by signed-in customer",
                    "I can't share details for that order here, so a person from our support team will follow up with you.",
                )

        tracking = tools.track_delivery(order_id)
        if not tracking or tracking.get("error"):
            return _handoff(
                tools,
                f"tracking unavailable for {order_id}",
                "I couldn't pull up tracking details for that order, so a person from our support team will follow up with you.",
            )

        status = tracking.get("status", "unknown")
        courier = tracking.get("courier", "our courier")
        eta = tracking.get("eta") or tracking.get("delivered_date") or "not listed"
        fallback = f"Order {order_id} is currently '{status}' via {courier} (expected/delivery date: {eta})."
        reply = _safe_llm_reply(
            "You are a helpful Basket Lane support agent. Share the order tracking status clearly in plain language.",
            fallback,
            fallback,
        )
        return {"reply": reply}

    # 4. Anything else unclear -> handoff
    return _handoff(
        tools,
        "unclear customer request",
        "I want to make sure this is handled properly, so a person from our support team will follow up with you.",
    )