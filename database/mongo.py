from motor.motor_asyncio import AsyncIOMotorClient
from info import MONGO_URL, DB_NAME

client = AsyncIOMotorClient(MONGO_URL)
db = client[DB_NAME]

shows_col = db["shows_cache"]


async def save_show_cache(show_id: str, data: dict):
    await shows_col.update_one(
        {"show_id": show_id},
        {"$set": data},
        upsert=True,
    )


async def get_show_cache(show_id: str):
    return await shows_col.find_one({"show_id": show_id})
