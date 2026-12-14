from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, text


def main() -> int:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print(
            "DATABASE_URL must point to the database you intend to migrate; refusing to guess.",
            file=sys.stderr,
        )
        return 2

    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            has_attempts = conn.execute(text("select to_regclass('public.attempts')")).scalar_one()
            if has_attempts is None:
                print("No attempts table found; migration 0013 has no legacy rows to inspect.")
                return 0

            has_session_id = conn.execute(
                text(
                    "select exists (select 1 from information_schema.columns "
                    "where table_schema = 'public' and table_name = 'attempts' "
                    "and column_name = 'session_id')"
                )
            ).scalar_one()
            if not has_session_id:
                print(
                    "attempts.session_id does not exist; migration 0011 must run "
                    "before the migration 0013 preflight."
                )
                return 0

            duplicates = (
                conn.execute(
                    text(
                        "select session_id, question_id, count(*) as attempts "
                        "from attempts where session_id is not null "
                        "group by session_id, question_id having count(*) > 1 "
                        "order by attempts desc, session_id, question_id limit 20"
                    )
                )
                .mappings()
                .all()
            )
    finally:
        engine.dispose()

    if duplicates:
        print(
            "BLOCKED: migration 0013 creates a unique index on "
            "(session_id, question_id), but duplicate legacy rows exist.",
            file=sys.stderr,
        )
        for row in duplicates:
            print(
                f"session_id={row['session_id']} "
                f"question_id={row['question_id']} attempts={row['attempts']}",
                file=sys.stderr,
            )
        print(
            "No rows were changed. Back up the database and review the duplicate "
            "attempts before migrating; do not delete attempt history automatically.",
            file=sys.stderr,
        )
        return 1

    print("OK: no duplicate session/question attempts; migration 0013 unique index is safe.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
