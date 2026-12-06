"""scripts/demo_reset.py: one command leaves the demo shop in the scripted start state."""
from app.ledger.hashing import verify_chain
from app.ledger.store import Ledger
from scripts.demo_reset import reset


async def test_demo_reset_twice_gives_scripted_state(db, shop, monkeypatch):
    monkeypatch.setenv("WA_TEST_RECIPIENT", "+919000000009")
    # Leftovers from an earlier run: an outbox row and a message record of this shop, one of another shop.
    await db.collection("outbox").document(f"obx_old_{shop}").set({"payload": {"shop_id": shop}, "state": "PENDING"})
    await db.collection("messages").document(f"rcpt-{shop}-1").set({"shop_id": shop, "state": "SENT"})
    await db.collection("messages").document(f"rcpt-other-{shop}").set({"shop_id": "shop_other", "state": "SENT"})
    for _ in range(2):
        await reset(db, shop)
        ledger = Ledger(db)
        entries = await ledger.entries(shop)
        assert verify_chain(entries)[:2] == (True, 1)
        assert (await ledger.balance(shop, "cus_ramesh_sharma")).value["balance_paise"] == 125000
        customers = await ledger.customers(shop)
        assert len(customers) == 8
        assert [c for c in customers.values() if c.get("phone_e164")] == [customers["cus_ramesh_sharma"]]
        outbox = [d async for d in db.collection("outbox").stream() if (d.to_dict().get("payload") or {}).get("shop_id") == shop]
        assert outbox == []                                         # no receipt/reminder for the seed entry
        assert not (await db.collection("messages").document(f"rcpt-{shop}-1").get()).exists
    assert (await db.collection("messages").document(f"rcpt-other-{shop}").get()).exists
    assert (await db.collection("phones").document("+919000000009").get()).to_dict()["shop_id"] == shop
