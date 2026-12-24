import asyncio
import json
import os
import re

import asyncpg


async def main() -> None:
    raw_url = os.environ["DATABASE_URL"]
    url = re.sub(r"^postgresql\+\w+://", "postgresql://", raw_url)
    conn = await asyncpg.connect(url)
    try:
        rows = await conn.fetch(
            "SELECT id, status, created_at, state "
            "FROM agent_sessions ORDER BY created_at DESC LIMIT 2"
        )
        for r in rows:
            print("=== ID:", r["id"], "| STATUS:", r["status"], "| CREATED:", r["created_at"])
            state = r["state"]
            parsed = json.loads(state) if isinstance(state, str) else state
            print(json.dumps(parsed, indent=2))
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
