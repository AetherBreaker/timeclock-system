# ruff: noqa: F811
"""The owner-run SourceAFIS monitoring queries in `scripts/sql/afis_monitoring.sql` run against the migrated schema.

Needs `TIMECLOCK_TEST_PG_DSN` like test_sync.py, whose `pg` fixture it reuses.
"""

# Standard library imports
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, LiteralString, cast
from uuid import uuid4

# Third party imports
import psycopg
from psycopg.rows import dict_row
from test_sync import pg, pytestmark, seed_employee, seed_print  # noqa: F401  # pg is a fixture; pytestmark skips without a DB

if TYPE_CHECKING:
  # Third party imports
  from test_sync import Pg

SQL_FILE = Path(__file__).parent.parent / "scripts" / "sql" / "afis_monitoring.sql"


def load_queries() -> dict[str, str]:
  """Split the file on its `-- name:` lines; psql's `:lead` becomes a bound parameter."""
  parts = re.split(r"^-- name: (\w+)\s*$", SQL_FILE.read_text(encoding="utf-8"), flags=re.MULTILINE)
  return {name: re.sub(r"(?<!:):lead\b", "%(lead)s", body) for name, body in zip(parts[1::2], parts[2::2], strict=True)}


def run(pg: Pg, query: str) -> list[dict[str, Any]]:
  with psycopg.connect(pg.admin_dsn) as conn, conn.cursor(row_factory=dict_row) as cur:
    return cur.execute(cast("LiteralString", query), {"lead": 10}).fetchall()


async def test_monitoring_queries(pg: Pg) -> None:
  queries = load_queries()
  assert set(queries) == {"daily_decisions", "disagreements", "uncovered_fingers", "lead_rule_what_if"}

  ann = await seed_employee(pg, "Ann", pin_username="1001")
  bob = await seed_employee(pg, "Bob", pin_username="1002")
  ann_print = await seed_print(pg, ann)
  bob_print = await seed_print(pg, bob)
  punch_id, scan_id, agree_id = uuid4(), uuid4(), uuid4()
  with psycopg.connect(pg.admin_dsn) as conn:
    conn.execute("INSERT INTO backend.environment (tz) VALUES ('America/Chicago')")
    conn.execute(
      "INSERT INTO punches (id, employee_id, kind, at, instance_id) VALUES (%s, %s, 'clock_in', now(), '2')", (punch_id, ann)
    )
    conn.execute(
      "INSERT INTO fingerprint_scans (id, at, instance_id, result, margin, punch_id, old_result, best_employee_id, best_fingerprint_id,"
      " afis_best_employee_id, afis_best_fingerprint_id, afis_best_score, afis_other_score, afis_result, matcher_setting, decided_by)"
      " VALUES (%s, now(), '2', 'matched', 25, %s, 'matched', %s, %s, %s, %s, 50, 45, 'matched', 'sourceafis', 'sourceafis')",
      (scan_id, punch_id, ann, ann_print, bob, bob_print),
    )
    conn.execute(
      "INSERT INTO fingerprint_scans (id, at, instance_id, result, margin, old_result, best_employee_id, afis_best_employee_id,"
      " afis_best_score, afis_result, matcher_setting, decided_by)"
      " VALUES (%s, now(), '2', 'matched', 25, 'matched', %s, %s, 80, 'matched', 'old', 'old')",
      (agree_id, ann, ann),
    )

  results = {name: run(pg, query) for name, query in queries.items()}

  decisions = sorted((r["decided_by"], r["scans"], r["matched"]) for r in results["daily_decisions"])
  assert decisions == [("old", 1, 1), ("sourceafis", 1, 1)]
  assert [r["id"] for r in results["disagreements"]] == [scan_id]
  assert "Bob" in results["disagreements"][0]["afis_employee_name"]
  assert {r["employee_name"]: r["uncovered"] for r in results["uncovered_fingers"]} == {"Ann Lee": 1, "Bob Lee": 1}
  assert [(r["matches"], r["under_lead"], r["wrong_person"]) for r in results["lead_rule_what_if"]] == [(1, 1, 1)]
