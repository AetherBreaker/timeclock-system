# ruff: noqa: F811
"""The owner-run SourceAFIS SQL in `scripts/sql/` (monitoring queries, operations one-liners) runs against the migrated schema.

Needs `TIMECLOCK_TEST_PG_DSN` like test_sync.py, whose `pg` fixture it reuses.
"""

# Standard library imports
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, LiteralString, cast
from uuid import UUID, uuid4

# Third party imports
import psycopg
import pytest
from psycopg.rows import dict_row
from test_sync import pg, pytestmark, seed_employee, seed_print  # noqa: F401  # pg is a fixture; pytestmark skips without a DB

if TYPE_CHECKING:
  # Third party imports
  from test_sync import Pg

SQL_DIR = Path(__file__).parent.parent / "scripts" / "sql"
SQL_FILE = SQL_DIR / "afis_monitoring.sql"


def load_queries() -> dict[str, str]:
  """Split the file on its `-- name:` lines; psql's `:lead` becomes a bound parameter."""
  parts = re.split(r"^-- name: (\w+)\s*$", SQL_FILE.read_text(encoding="utf-8"), flags=re.MULTILINE)
  return {name: re.sub(r"(?<!:):lead\b", "%(lead)s", body) for name, body in zip(parts[1::2], parts[2::2], strict=True)}


def run(pg: Pg, query: str) -> list[dict[str, Any]]:
  with psycopg.connect(pg.admin_dsn) as conn, conn.cursor(row_factory=dict_row) as cur:
    return cur.execute(cast("LiteralString", query), {"lead": 10}).fetchall()


async def test_monitoring_queries(pg: Pg) -> None:
  queries = load_queries()
  assert set(queries) == {"daily_decisions", "disagreements", "uncovered_fingers", "lead_rule_what_if", "afis_timing"}

  ann = await seed_employee(pg, "Ann", pin_username="1001")
  bob = await seed_employee(pg, "Bob", pin_username="1002")
  ann_print = await seed_print(pg, ann)
  bob_print = await seed_print(pg, bob)
  with psycopg.connect(pg.admin_dsn) as conn:
    conn.execute("INSERT INTO backend.environment (tz) VALUES ('America/Chicago')")
    # Bob's print is covered; Ann's has only an inactive version, so it isn't.
    for fingerprint_id, active in ((bob_print, True), (ann_print, False)):
      conn.execute(
        "INSERT INTO afis_prints (id, fingerprint_id, templates, source, active, built_at, instance_id)"
        " VALUES (%s, %s, ARRAY['t'::bytea], 'registration', %s, now(), '2')",
        (uuid4(), fingerprint_id, active),
      )

    def scan(punched: int, old: tuple[str, int], afis: tuple[int, float, float | None, int | None]) -> UUID:
      # As a clock writes a SourceAFIS-decided match: the punch is SourceAFIS's pick. `old` is (result, best employee),
      # `afis` (best employee, best score, runner-up score, ms).
      punch_id, scan_id = uuid4(), uuid4()
      conn.execute(
        "INSERT INTO punches (id, employee_id, kind, at, instance_id) VALUES (%s, %s, 'clock_in', now(), '2')", (punch_id, punched)
      )
      conn.execute(
        "INSERT INTO fingerprint_scans (id, at, instance_id, result, margin, punch_id, old_result, best_employee_id,"
        " afis_best_employee_id, afis_best_score, afis_other_score, afis_ms, afis_result, matcher_setting, decided_by)"
        " VALUES (%s, now(), '2', 'matched', 25, %s, %s, %s, %s, %s, %s, %s, 'matched', 'sourceafis', 'sourceafis')",
        (scan_id, punch_id, *old, *afis),
      )
      return punch_id

    # Under the lead: the old matcher matched Ann, SourceAFIS punched Bob, and the punch was later voided.
    voided = scan(bob, ("matched", ann), (bob, 50, 45, 10))
    conn.execute("INSERT INTO punch_corrections (punch_id, action) VALUES (%s, 'void')", (voided,))
    scan(ann, ("too_weak", ann), (ann, 50, 42, None))  # under the lead, nothing against it
    # A clear lead (no runner-up): its amend and the old matcher's other pick don't count.
    amended = scan(ann, ("matched", bob), (ann, 80, None, 30))
    conn.execute("INSERT INTO punch_corrections (punch_id, action, new_kind) VALUES (%s, 'amend', 'clock_out')", (amended,))
    agree_id = uuid4()
    conn.execute(
      "INSERT INTO fingerprint_scans (id, at, instance_id, result, margin, old_result, best_employee_id, afis_best_employee_id,"
      " afis_best_score, afis_ms, afis_result, matcher_setting, decided_by)"
      " VALUES (%s, now(), '3', 'matched', 25, 'matched', %s, %s, 80, 7, 'matched', 'old', 'old')",
      (agree_id, ann, ann),
    )

  results = {name: run(pg, query) for name, query in queries.items()}

  decisions = sorted((r["decided_by"], r["scans"], r["matched"]) for r in results["daily_decisions"])
  assert decisions == [("old", 1, 1), ("sourceafis", 3, 3)]
  assert len(results["disagreements"]) == 3  # noqa: PLR2004  # every SourceAFIS-decided scan above; not the agreeing one
  assert agree_id not in {r["id"] for r in results["disagreements"]}
  assert {r["afis_employee_name"] for r in results["disagreements"]} == {"Ann Lee", "Bob Lee"}
  assert {r["employee_name"]: r["uncovered"] for r in results["uncovered_fingers"]} == {"Ann Lee": 1}
  [what_if] = results["lead_rule_what_if"]
  assert (what_if["matches"], what_if["under_lead"], what_if["corrected"], what_if["old_disagrees"]) == (3, 2, 1, 1)
  timing = {r["instance_id"]: (r["scans"], r["median_ms"], r["p95_ms"], r["max_ms"]) for r in results["afis_timing"]}
  assert timing == {"2": (2, 20, pytest.approx(29), 30), "3": (1, 7, 7, 7)}  # a scan with no afis_ms isn't counted
  assert len({r["day"] for r in results["afis_timing"]}) == 1


async def test_operations_run(pg: Pg) -> None:
  # Every one-liner, with each placeholder filled, against the migrated schema, rolled back.
  statements = [
    line for line in (SQL_DIR / "afis_operations.sql").read_text(encoding="utf-8").splitlines() if line and not line.startswith("--")
  ]
  flips = [line for line in statements if "fingerprint_matcher =" in line]
  assert flips[0].endswith("'old';")  # the emergency line comes first
  assert sum("<" in line for line in statements) == 6  # noqa: PLR2004  # refine, find, undo, clear a hold, waiting days, scan window
  fingerprint_id = await seed_print(pg, await seed_employee(pg, "Ann"))
  with psycopg.connect(pg.admin_dsn) as conn:
    conn.execute(
      "INSERT INTO afis_prints (id, fingerprint_id, templates, source, active, built_at, instance_id)"
      " VALUES (%s, %s, ARRAY['t'::bytea], 'registration', true, now(), '2')",
      (uuid4(), fingerprint_id),
    )
    conn.commit()
    with conn.transaction(force_rollback=True), conn.cursor(row_factory=dict_row) as cur:
      found: list[dict[str, Any]] = []
      fills = {"<name>": "ann lee", "<finger>": "left_index", "<fingerprint id>": str(fingerprint_id), "<days>": "3"}
      for line in statements:
        filled = line
        for placeholder, value in fills.items():
          filled = filled.replace(placeholder, value)
        cur.execute(cast("LiteralString", filled))
        if "ILIKE" in line:
          found = cur.fetchall()
      assert [(r["id"], r["covered"], r["held"]) for r in found] == [(fingerprint_id, True, False)]
      settings = cur.execute(
        "SELECT fingerprint_matcher, afis_refine_wait_days, afis_resemblance_days FROM config.settings"
      ).fetchone()
      assert settings == {"fingerprint_matcher": "sourceafis_any", "afis_refine_wait_days": 3, "afis_resemblance_days": 3}
