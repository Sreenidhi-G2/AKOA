"""MongoDB collection `scaling_actions`: one document per approved or rejected recommendation.

The document is the current state of that action (with its own timeline). The append-only record that
people read on the Action History page is written separately, to the `actions` audit log, at every step.
"""
import re

from .store import Store


class ScalingStore:
    def __init__(self, store: Store):
        self.store = store
        self._indexed = False

    async def _col(self):
        await self.store.ready()
        col = self.store._db.scaling_actions  # same database handle the rest of the app uses
        if not self._indexed:
            await col.create_index([("ts", -1), ("_id", -1)])
            await col.create_index([("service", 1), ("applied_at", -1)])
            self._indexed = True
        return col

    async def insert(self, doc: dict) -> None:
        await (await self._col()).insert_one(doc)

    async def update(self, action_id: str, fields: dict, entry: dict | None = None) -> None:
        op: dict = {"$set": fields}
        if entry:
            op["$push"] = {"timeline": entry}
        await (await self._col()).update_one({"_id": action_id}, op)

    async def get(self, action_id: str) -> dict | None:
        return await (await self._col()).find_one({"_id": action_id})

    async def last_applied_at(self, service: str) -> str | None:
        """When a live change last reached the cluster for this service (for the cooldown)."""
        rows = await (await self._col()).find({"service": service, "applied_at": {"$ne": None}}) \
            .sort([("applied_at", -1)]).limit(1).to_list(length=1)
        return rows[0]["applied_at"] if rows else None

    async def list(self, *, service: str | None, status: str | None, cursor: str | None, limit: int):
        col = await self._col()
        flt: dict = {}
        if service:
            flt["service"] = service
        if status:
            flt["status"] = status
        total = await col.count_documents(flt)
        page = dict(flt)
        if cursor:
            ts, _, last_id = cursor.partition("|")
            older = {"$or": [{"ts": {"$lt": ts}}, {"ts": ts, "_id": {"$lt": last_id}}]}
            page = {"$and": [flt, older]} if flt else older
        rows = await col.find(page).sort([("ts", -1), ("_id", -1)]).limit(limit).to_list(length=limit)
        return rows, total


CURSOR = re.compile(r"^[0-9T:.\-Z]+\|[0-9a-f]+$")
