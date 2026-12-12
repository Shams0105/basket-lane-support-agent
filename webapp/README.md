# Basket Lane support desk

Full-stack UI around the existing `support.agent.handle` contract. Assignment files (`support/agent.py`, `support/tools.py`, and `tests/`) are unchanged.

From the project root:

```bash
pip install -r requirements.txt
uvicorn webapp.backend.main:app --reload
```

Open http://localhost:8000/

Check the original suite still passes:

```bash
python -m pytest
```

The API and the page are the same process. On first startup, if `webapp/backend/basket_lane.db` has no orders, it loads `data/orders.json` and `data/policy.json` when both exist, otherwise `tests/my_conversations.json`. Sample orders from the conversation file are added when those ids are missing, so the sidebar prompts (`BL-10001`, `BL-10002`, `BL-10003`) still resolve.

Delete `webapp/backend/basket_lane.db` (and the `-wal` / `-shm` files next to it) to reseed.

In-policy refunds are stored as `pending` and `approve()` returns false, so `request_refund` does not run yet. Approving a card in the manager queue calls `ToolBox.request_refund` and stores the `refund_id`.
