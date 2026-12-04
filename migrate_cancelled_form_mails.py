"""Create the table that records each Wednesday cancelled-form mail sent.

Safe to re-run. Run once before the first automatic Wednesday run, with
DATABASE_URL configured.

    python migrate_cancelled_form_mails.py
"""

import os

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise SystemExit("DATABASE_URL is not set - check your .env")

STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS cancelled_form_mails (
        id SERIAL PRIMARY KEY,
        team VARCHAR(20) NOT NULL,
        week_no INTEGER NOT NULL,
        survey_id INTEGER NOT NULL REFERENCES surveys(id),
        upc_code VARCHAR(60),
        sent_to TEXT,
        sent_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
        CONSTRAINT uq_cancelled_form_mail UNIQUE (team, week_no, survey_id)
    )
    """,
]

engine = create_engine(DATABASE_URL)
with engine.begin() as conn:
    for statement in STATEMENTS:
        conn.execute(text(statement))

print("Migration complete: cancelled_form_mails")
