"""Idempotent Phase 1 bootstrap: the default organization and the sample users the frontend
used to keep in memory (same ids, so existing browser records keep resolving). Never
overwrites or deletes anything that already exists."""
import json
from pathlib import Path

from lib.auth import DEFAULT_ORG_ID, now_iso
from lib.db import db

SEED_USERS = json.loads((Path(__file__).parent.parent / "seed" / "users.json").read_text())
SEED_GROUPS = json.loads((Path(__file__).parent.parent / "seed" / "groups.json").read_text())


async def seed_phase1() -> None:
    if not await db.organizations.find_one({"id": DEFAULT_ORG_ID}):
        await db.organizations.insert_one({"id": DEFAULT_ORG_ID, "name": "CreativeWebo Demo Institute", "type": "Training Institute",
                                           "status": "Active", "settings": {}, "created_at": now_iso(), "updated_at": now_iso(),
                                           "created_by": "system", "updated_by": "system"})
    await db.courses.update_many({"org_id": {"$exists": False}}, {"$set": {"org_id": DEFAULT_ORG_ID}})
    if not await db.meta.find_one({"_id": "groups_seeded"}):
        for g in SEED_GROUPS:  # the sample groups the UI used to hold in memory
            if not await db.groups.find_one({"id": g["id"]}):
                await db.groups.insert_one({**g, "org_id": DEFAULT_ORG_ID, "institute_id": None, "created_at": now_iso(), "updated_at": now_iso(),
                                            "created_by": "system", "updated_by": "system"})
        await db.meta.update_one({"_id": "groups_seeded"}, {"$set": {"at": now_iso()}}, upsert=True)
    if await db.meta.find_one({"_id": "users_seeded"}):
        return
    for u in SEED_USERS:
        if not await db.users.find_one({"$or": [{"id": u["id"]}, {"email": u["email"].lower()}]}):
            await db.users.insert_one({**u, "email": u["email"].lower(), "org_id": DEFAULT_ORG_ID, "institute_id": None, "clerk_id": None,
                                       "created_at": now_iso(), "updated_at": now_iso(), "created_by": "system", "updated_by": "system"})
    await db.meta.update_one({"_id": "users_seeded"}, {"$set": {"at": now_iso()}}, upsert=True)
