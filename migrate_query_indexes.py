"""Add indexes for the columns the portal filters and sorts by.

Run once against the live database:

    python migrate_query_indexes.py

Every statement is CREATE INDEX CONCURRENTLY IF NOT EXISTS, so it is safe to
re-run and it does not lock the tables while the indexes are built. CONCURRENTLY
cannot run inside a transaction, which is why the connection is in autocommit.

Each index is named after the query it serves. Existing indexes (section_no,
status, start_time, captain_email on surveys; state/status composites from
migrate_regional_indexes.py) are not repeated here.
"""

import os

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise SystemExit("DATABASE_URL is not set")

STATEMENTS = [
    # Admin / regional / form-approver dashboards: week filter and newest-first sort.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_status_start_time ON surveys (status, start_time)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_dashboard_start ON surveys (show_on_dashboard, start_time)",
    # Missed-survey screens and the Monday reset: latest cycle per stretch.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_section_cycle ON surveys (section_no, cycle_no)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_cycle_no ON surveys (cycle_no)",
    # Dashboard filters and the delayed / pending counters.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_upc_code ON surveys (upc_code)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_end_time ON surveys (end_time)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_video_upload_time ON surveys (video_upload_time)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_status_roadvision ON surveys (status, roadvision_completed)",
    # Captain pages: their own surveys by status.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_surveys_captain_email_status ON surveys (captain_email, status)",
    # Assignment lookups: team/day lists, captain status, UPC matches.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_assign_state_day ON survey_assignments (state, survey_day)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_assign_captain_status ON survey_assignments (captain_email, status)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_assign_upc_code ON survey_assignments (upc_code)",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_assign_status ON survey_assignments (status)",
    # Login and role lists.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_users_role ON users (role)",
    # Missed history by week.
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_missed_history_missed_date ON missed_survey_history (missed_date)",
]

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
    for statement in STATEMENTS:
        connection.execute(text(statement))
        print("OK:", statement)

print("Query indexes created.")
