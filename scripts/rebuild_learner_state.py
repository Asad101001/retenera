import argparse
import os

from sqlalchemy import text

from retenera_core.db import make_engine
from retenera_core.learning.store import rebuild_user


def main() -> None:
    parser = argparse.ArgumentParser(description="Rebuild schedules and mastery from attempts")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    args = parser.parse_args()
    engine = make_engine(args.database_url)
    with engine.begin() as conn:
        users = conn.execute(text("select distinct user_id from attempts")).all()
        totals = {"questions": 0, "concepts": 0}
        for row in users:
            counts = rebuild_user(conn, row.user_id)
            totals["questions"] += counts["questions"]
            totals["concepts"] += counts["concepts"]
    print(f"rebuilt {totals['questions']} question schedules and {totals['concepts']} concepts")


if __name__ == "__main__":
    main()
