"""DatabaseSync against a real PostgreSQL 18 (spec §6.6).

Needs the throwaway server from the plan's Global Constraints (PowerShell):

    docker run --rm -d --name timeclock-clock-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55433:5432 postgres:18
    $env:TIMECLOCK_TEST_PG_DSN = "postgresql://postgres:test@127.0.0.1:55433/postgres"

Without the variable every test here skips. Each test gets its own freshly migrated database and clock login.
"""

# Standard library imports
import asyncio
import contextlib
import gzip
import os
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, LiteralString, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

# Third party imports
import bcrypt
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretBytes, SecretStr
from timeclock_schema.enums import (
  AfisPrintSource,
  BypassReason,
  EmployeeRole,
  Finger,
  FingerprintMatcher,
  MatcherName,
  PunchKind,
  ScanResult,
)
from timeclock_schema.migrations import load_migrations
from timeclock_schema.models import AfisPrint, AfisPrintImage, Employee, Fingerprint, FingerprintBypass, FingerprintScan, Punch
from timeclock_schema.shifts import EmployeeState

# First party imports
from timeclock_system.afis import ScanImage
from timeclock_system.clock import Approval, Clock, NewEmployee
from timeclock_system.matching import PressData
from timeclock_system.scanner import ScanReport
from timeclock_system.store import LocalStore
from timeclock_system.sync import DatabaseSync, DbStatus

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

pytestmark = pytest.mark.skipif(
  not os.environ.get("TIMECLOCK_TEST_PG_DSN"), reason="needs TIMECLOCK_TEST_PG_DSN (see module docstring)"
)

WAIT = 5.0
SCAN_EMPLOYEE = 7


@dataclass(frozen=True)
class Pg:
  admin_dsn: str
  """The test database as `postgres`, the owner's stand-in."""
  clock_dsn: str
  role: str


@pytest.fixture
def pg() -> Iterator[Pg]:
  server = os.environ["TIMECLOCK_TEST_PG_DSN"]
  hex_ = uuid4().hex
  name, role = f"tcc_{hex_}", f"tcc_clock_{hex_}"
  with psycopg.connect(server, autocommit=True) as admin:
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
  try:
    admin_dsn = make_conninfo(server, dbname=name)
    with psycopg.connect(admin_dsn) as conn:
      for m in load_migrations():
        with conn.transaction():
          conn.execute(cast("LiteralString", m.sql))  # package data, not user input
      with conn.transaction():
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'pw' IN ROLE timeclock_clock_access").format(sql.Identifier(role)))
    yield Pg(admin_dsn, make_conninfo(server, dbname=name, user=role, password="pw"), role)
  finally:
    with psycopg.connect(server, autocommit=True) as admin:
      admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
      admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


async def admin_execute(pg: Pg, query: LiteralString, params: dict[str, Any] | None = None) -> list[tuple[Any, ...]]:
  async with await psycopg.AsyncConnection.connect(pg.admin_dsn, autocommit=True) as conn:
    cur = await conn.execute(query, params)
    return await cur.fetchall() if cur.description else []


async def seed_employee(
  pg: Pg, first_name: str = "Ann", *, pin_username: str = "1001", role: EmployeeRole = EmployeeRole.EMPLOYEE
) -> int:
  rows = await admin_execute(
    pg,
    "INSERT INTO employees (first_name, last_name, pin_username, pin_hash, role) VALUES (%(n)s, 'Lee', %(u)s, crypt('1234', gen_salt('bf')), %(r)s::employee_role) "
    "RETURNING id",
    {"n": first_name, "u": pin_username, "r": role.value},
  )
  return rows[0][0]


async def eventually(predicate: Callable[[], bool | Awaitable[bool]], what: str) -> None:
  """Poll `predicate` for up to WAIT seconds."""
  deadline = asyncio.get_running_loop().time() + WAIT
  while True:
    result = predicate()
    if result if isinstance(result, bool) else await result:
      return
    if asyncio.get_running_loop().time() > deadline:
      pytest.fail(f"timed out waiting for {what}")
    await asyncio.sleep(0.05)


@dataclass
class Rig:
  pg: Pg
  path: Path
  store: LocalStore
  clock: Clock
  sync: DatabaseSync
  statuses: list[bool]
  alerts: list[tuple[str, str]]


@pytest.fixture
async def rig(pg: Pg, tmp_path: Path) -> AsyncIterator[Callable[[], Awaitable[Rig]]]:
  """Yields a starter: each call builds a DatabaseSync over a fresh store and returns once it has connected."""
  tasks: list[asyncio.Task[None]] = []
  stores: list[LocalStore] = []

  async def start() -> Rig:
    path = tmp_path / "clock.sqlite3"
    store = LocalStore(path)
    stores.append(store)
    clock = Clock(store, instance_id="1", clock_number=1, tz=ZoneInfo("America/New_York"), alert=lambda _s, _b: None)
    await clock.load()
    alerts: list[tuple[str, str]] = []
    sync = DatabaseSync(clock, store, pg.clock_dsn, alert=lambda reason, details: alerts.append((reason, details)))
    clock.add_scan_listener(sync.wake)  # as app.py wires it
    statuses: list[bool] = []
    sync.add_status_listener(lambda s: statuses.append(s.connected))
    tasks.append(asyncio.create_task(sync.run()))
    await eventually(lambda: sync.status.connected, "the first connect")
    return Rig(pg, path, store, clock, sync, statuses, alerts)

  yield start
  for task in tasks:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
      await task
  for store in stores:
    store.close()


def local_punch(employee_id: int, kind: PunchKind = PunchKind.CLOCK_IN) -> Punch:
  return Punch(id=uuid4(), employee_id=employee_id, kind=kind, at=datetime.now(UTC), instance_id="1")


def origin_of(rig: Rig, punch: Punch) -> str | None:
  with contextlib.closing(sqlite3.connect(rig.path)) as conn:
    row = conn.execute("SELECT origin FROM punches WHERE id = ?", (str(punch.id),)).fetchone()
  return None if row is None else row[0]


async def test_catch_up_mirrors_employees_and_settings(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg, role=EmployeeRole.ADMIN)
  await admin_execute(
    pg,
    "UPDATE config.settings SET breaks_enabled = false, lunches_enabled = false, paid_break_minutes = 20, break_limit_minutes = 10,"
    " weekly_hours_alert = 37.5",
  )
  r = await rig()
  employee = r.clock.employee(ann)
  assert employee is not None
  assert employee.display_name == "Ann Lee"
  assert employee.role is EmployeeRole.ADMIN
  assert r.clock.settings().breaks_enabled is False
  assert r.clock.settings().lunches_enabled is False
  assert (r.clock.settings().paid_break_minutes, r.clock.settings().break_limit_minutes) == (20, 10)
  assert r.clock.settings().weekly_hours_alert == Decimal("37.5")
  assert r.sync.status.last_contact is not None


async def test_pushes_a_local_punch_with_its_override(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann, mo = await seed_employee(pg), await seed_employee(pg, "Mo", pin_username="1002", role=EmployeeRole.MANAGER)
  r = await rig()
  punch = local_punch(ann)
  override = FingerprintBypass(
    id=uuid4(),
    punch_id=punch.id,
    employee_id=ann,
    manager_id=mo,
    reason=BypassReason.OVERRIDE_NO_FINGERPRINT,
    pin_only=True,
    at=punch.at,
    instance_id="1",
  )
  r.store.insert_punch(punch, origin="local", bypass=override)
  r.sync.wake()

  async def pushed() -> bool:
    return bool(await admin_execute(pg, "SELECT 1 FROM punches WHERE id = %(id)s", {"id": punch.id}))

  await eventually(pushed, "the punch to reach PostgreSQL")
  assert await admin_execute(pg, "SELECT db_login FROM punches WHERE id = %(id)s", {"id": punch.id}) == [(pg.role,)]
  overrides = await admin_execute(
    pg, "SELECT manager_id, reason::text, pin_only FROM fingerprint_bypasses WHERE punch_id = %(id)s", {"id": punch.id}
  )
  assert overrides == [(mo, "override_no_fingerprint", True)]
  await eventually(lambda: r.store.unsynced_punches() == [], "the local row to be marked synced")


async def test_push_is_idempotent(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  # Review Focus 2: a re-push after a lost acknowledgement inserts nothing new.
  ann = await seed_employee(pg)
  r = await rig()
  punch = local_punch(ann)
  r.store.insert_punch(punch, origin="local")
  r.sync.wake()
  await eventually(lambda: r.store.unsynced_punches() == [], "the first push")
  with contextlib.closing(sqlite3.connect(r.path)) as conn, conn:
    conn.execute("UPDATE punches SET synced = 0")
  r.sync.wake()
  await eventually(lambda: r.store.unsynced_punches() == [], "the re-push")
  assert await admin_execute(pg, "SELECT count(*) FROM punches") == [(1,)]


async def test_a_refused_punch_doesnt_hold_back_later_ones(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  # An employee deleted on the server (by mistake: they're only ever disabled) while this clock held their punch.
  ann = await seed_employee(pg)
  r = await rig()
  refused = local_punch(ann + 1000)
  later = local_punch(ann)
  r.store.insert_punch(refused, origin="local")
  r.store.insert_punch(later, origin="local")
  r.sync.wake()
  await eventually(lambda: [p.id for p, _ in r.store.unsynced_punches()] == [refused.id], "the later punch's push")
  last = local_punch(ann, PunchKind.CLOCK_OUT)
  r.store.insert_punch(last, origin="local")
  r.sync.wake()
  await eventually(lambda: [p.id for p, _ in r.store.unsynced_punches()] == [refused.id], "the next push, retrying the refused")
  assert await admin_execute(pg, "SELECT count(*) FROM punches") == [(2,)]
  [(reason, details)] = r.alerts  # once, though the refused punch was retried
  assert "refused" in reason
  assert str(refused.id) in details
  assert r.sync.status.connected


async def test_reconnects_after_the_connection_is_killed(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  # Review Focus 2: a punch recorded while the connection is down arrives once it's back.
  ann = await seed_employee(pg)
  r = await rig()
  await admin_execute(pg, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %(role)s", {"role": pg.role})
  punch = local_punch(ann)
  r.store.insert_punch(punch, origin="local")
  r.sync.wake()

  async def pushed() -> bool:
    return bool(await admin_execute(pg, "SELECT 1 FROM punches WHERE id = %(id)s", {"id": punch.id}))

  await eventually(pushed, "the punch to arrive after the reconnect")
  assert r.statuses[:3] == [True, False, True]


async def test_catch_up_fetches_open_shifts_from_before_the_week(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  # A shift begun at another clock while this one was offline across Monday 00:00 must still be offered a clock-out.
  ann = await seed_employee(pg)
  bob = await seed_employee(pg, "Bob", pin_username="1002")
  old = datetime.now(UTC) - timedelta(days=10)  # before this week's start, whatever today is
  insert = "INSERT INTO punches (id, employee_id, kind, at, instance_id) VALUES (%(id)s, %(e)s, %(kind)s::punch_kind, %(at)s, '2')"
  ann_in = uuid4()
  await admin_execute(pg, insert, {"id": ann_in, "e": ann, "kind": "clock_in", "at": old})
  await admin_execute(pg, insert, {"id": uuid4(), "e": bob, "kind": "clock_in", "at": old})
  await admin_execute(pg, insert, {"id": uuid4(), "e": bob, "kind": "clock_out", "at": old + timedelta(hours=8)})
  r = await rig()
  assert [p.id for p in r.store.punches(ann)] == [ann_in]
  assert r.store.punches(bob) == []  # a closed shift from before the week stays on the server
  assert (await r.clock.menu_info(ann)).state is not EmployeeState.OFF


async def test_notification_inserts_another_clocks_punch(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg)
  r = await rig()
  punch = Punch(id=uuid4(), employee_id=ann, kind=PunchKind.CLOCK_IN, at=datetime.now(UTC), instance_id="2")
  await admin_execute(
    pg,
    "INSERT INTO punches (id, employee_id, kind, at, instance_id) VALUES (%(id)s, %(e)s, 'clock_in', %(at)s, '2')",
    {"id": punch.id, "e": ann, "at": punch.at},
  )
  await eventually(lambda: origin_of(r, punch) is not None, "the other clock's punch to arrive")
  assert origin_of(r, punch) == "db"


async def test_echo_of_own_punch_keeps_one_row(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  # Review Focus 4: the notification for the clock's own pushed punch updates its row; it doesn't add one.
  ann = await seed_employee(pg)
  r = await rig()
  punch = local_punch(ann)
  r.store.insert_punch(punch, origin="local")
  r.sync.wake()
  # Only the echo fills in db_login, which the clock never sends.
  await eventually(lambda: [p.db_login for p in r.store.punches()] == [pg.role], "the echo to be applied")
  assert len(r.store.punches()) == 1
  assert origin_of(r, punch) == "local"


async def test_owner_delete_removes_the_local_row(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  # Review Focus 4.
  ann = await seed_employee(pg)
  r = await rig()
  punch = local_punch(ann)
  r.store.insert_punch(punch, origin="local")
  r.sync.wake()
  await eventually(lambda: r.store.unsynced_punches() == [], "the push")
  await admin_execute(pg, "DELETE FROM punches WHERE id = %(id)s", {"id": punch.id})
  await eventually(lambda: r.store.punches() == [], "the local row to be deleted")


async def test_owner_update_of_settings_refetches(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  r = await rig()
  assert r.clock.settings().breaks_enabled is True
  await admin_execute(pg, "UPDATE config.settings SET breaks_enabled = false")
  await eventually(lambda: not r.clock.settings().breaks_enabled, "the settings to be re-fetched")


async def test_notification_for_unknown_table_is_ignored(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  # A newer migration's table reaches clocks that don't know it yet.
  r = await rig()
  await admin_execute(pg, """NOTIFY timeclock, '{"table": "future_table", "op": "INSERT", "id": "1"}'""")
  await admin_execute(pg, "UPDATE config.settings SET breaks_enabled = false")
  await eventually(lambda: not r.clock.settings().breaks_enabled, "the notification after the unknown one")
  assert r.statuses == [True], "the unknown table neither raised nor dropped the connection"


async def test_last_contact_survives_a_restart(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  r = await rig()
  saved = r.sync.status.last_contact
  assert saved is not None
  # The status changes before its store write lands on a worker thread, and a restart reads only the store.
  await eventually(lambda: r.store.get_meta("last_contact") == saved.isoformat(), "the contact time's store write")
  assert DatabaseSync(r.clock, r.store, pg.clock_dsn, alert=lambda _r, _d: None).status == DbStatus(
    connected=False, last_contact=saved
  )


NEW_HASH = bcrypt.hashpw(b"4321", bcrypt.gensalt(rounds=4)).decode()


def added_here(employee_id: int = 10001, pin_hash: str = NEW_HASH) -> Employee:
  """An employee this clock added (§6.4), as the store holds it until the database accepts it."""
  return Employee(
    id=employee_id,
    first_name="New",
    middle_name="Q",
    last_name="Hire",
    pin_username=str(employee_id),
    pin_hash=SecretStr(pin_hash),
    role=EmployeeRole.MANAGER,
    phone="+15551234567",
    email="new@example.com",
    updated_at=datetime.now(UTC),
  )


def prefill(path: Path, *employees: Employee, punches: tuple[Punch, ...] = ()) -> None:
  """Leave records in the store file before the rig opens it, as a clock that was offline would."""
  store = LocalStore(path)
  try:
    for e in employees:
      store.insert_pending_employee(e)
    for p in punches:
      store.insert_punch(p, origin="local")
  finally:
    store.close()


async def test_an_employee_added_here_goes_first_then_its_punch(pg: Pg, rig: Callable[[], Awaitable[Rig]], tmp_path: Path) -> None:
  new = added_here()
  punch = local_punch(new.id)
  prefill(tmp_path / "clock.sqlite3", new, punches=(punch,))
  r = await rig()
  await eventually(lambda: r.store.unsynced_punches() == [], "the punch to be pushed")
  rows = await admin_execute(
    pg, "SELECT id, first_name, middle_name, last_name, role::text, phone, email, fingerprint_exempt FROM employees"
  )
  assert rows == [(new.id, "New", "Q", "Hire", "manager", "+15551234567", "new@example.com", False)]
  assert await admin_execute(pg, "SELECT employee_id FROM punches") == [(new.id,)]
  assert r.store.pending_employees() == []
  assert r.alerts == []


async def test_add_employee_on_a_connected_clock_is_pushed(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  r = await rig()
  e = await r.clock.add_employee(NewEmployee("Ann", None, "Lee", None, None, EmployeeRole.EMPLOYEE, 1), SecretStr("1234"))
  assert e.id == 10001  # noqa: PLR2004  # clock 1's block
  r.sync.wake()  # the app wires every new record to this
  await eventually(lambda: r.store.pending_employees() == [], "the employee to be accepted")
  assert await admin_execute(pg, "SELECT id, pin_username, crypt('1234', pin_hash) = pin_hash FROM employees") == [
    (10001, "10001", True)
  ]


async def test_a_refused_employee_and_its_punch_stay_here(pg: Pg, rig: Callable[[], Awaitable[Rig]], tmp_path: Path) -> None:
  # The owner hand-added someone else with the number while the clock was offline.
  await admin_execute(
    pg,
    "INSERT INTO employees (id, first_name, last_name, pin_username, pin_hash) VALUES (10001, 'Other', 'One', '777', crypt('1', gen_salt('bf')))",
  )
  new = added_here()
  punch = local_punch(new.id)
  prefill(tmp_path / "clock.sqlite3", new, punches=(punch,))
  r = await rig()
  await eventually(lambda: len(r.alerts) == 1, "the refusal alert")
  assert r.alerts[0][0] == "Database refused a employee"
  r.sync.wake()
  await asyncio.sleep(0.5)  # another push: retried, not alerted again
  assert len(r.alerts) == 1
  assert [p.id for p, _ in r.store.unsynced_punches()] == []  # held: its employee isn't accepted
  assert [p.id for p in r.store.punches(new.id)] == [punch.id]
  assert await admin_execute(pg, "SELECT count(*) FROM punches") == [(0,)]
  held = r.clock.employee(new.id)
  assert held is not None and held.first_name == "New"  # this clock keeps the number for its own employee


async def test_a_lost_acknowledgement_settles_at_catch_up(pg: Pg, rig: Callable[[], Awaitable[Rig]], tmp_path: Path) -> None:
  # The insert committed but the clock never heard back: the row is in the database with the clock's own pin_hash.
  new = added_here()
  await admin_execute(
    pg,
    "INSERT INTO employees (id, first_name, middle_name, last_name, pin_username, pin_hash, role) VALUES (%(id)s, 'New', 'Q', 'Hire', %(u)s, %(h)s, 'manager')",
    {"id": new.id, "u": new.pin_username, "h": NEW_HASH},
  )
  prefill(tmp_path / "clock.sqlite3", new)
  r = await rig()
  assert r.store.pending_employees() == []
  assert r.alerts == []


async def test_a_pin_login_bypass_is_pushed(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  admin = await seed_employee(pg, role=EmployeeRole.ADMIN)
  r = await rig()
  employee = r.clock.employee(admin)
  assert employee is not None
  await r.clock.record_pin_login(employee)
  r.sync.wake()
  rows: list[tuple[Any, ...]] = []

  async def pushed() -> bool:
    rows[:] = await admin_execute(pg, "SELECT employee_id, reason::text, punch_id, manager_id, pin_only FROM fingerprint_bypasses")
    return bool(rows)

  await eventually(pushed, "the bypass to be pushed")
  assert rows == [(admin, BypassReason.ADMIN_PIN_LOGIN.value, None, None, None)]
  assert r.store.unsynced_bypasses() == []


async def seed_print(pg: Pg, employee_id: int, finger: Finger = Finger.LEFT_INDEX) -> UUID:
  fid = uuid4()
  await admin_execute(
    pg,
    "INSERT INTO fingerprints (id, employee_id, finger, template, registered_at, instance_id) "
    "VALUES (%(id)s, %(e)s, %(f)s::finger, 'tmpl', now(), '2')",
    {"id": fid, "e": employee_id, "f": finger.value},
  )
  return fid


async def db_prints(pg: Pg) -> list[tuple[Any, ...]]:
  return await admin_execute(pg, "SELECT id, employee_id, finger::text FROM fingerprints ORDER BY id")


async def test_a_removal_reaches_the_database(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann, ada = await seed_employee(pg), await seed_employee(pg, "Ada", pin_username="1002", role=EmployeeRole.ADMIN)
  fid = await seed_print(pg, ann)
  r = await rig()
  assert await r.clock.prints_by_finger(ann) == {Finger.LEFT_INDEX: fid}
  await r.clock.remove_fingerprint(ann, fid, Finger.LEFT_INDEX, Approval(ada, pin_only=False))
  r.sync.wake()

  async def logged() -> bool:
    rows = await admin_execute(pg, "SELECT action::text, finger::text, approved_by, pin_only FROM fingerprint_changes")
    return rows == [("remove", "left_index", ada, False)]

  async def deleted() -> bool:
    return await db_prints(pg) == []

  await eventually(logged, "the change row to reach PostgreSQL")
  # A push already past its removals when this one was queued sends the change row first, the delete on the next push.
  await eventually(deleted, "the print to leave PostgreSQL")
  await eventually(lambda: r.store.pending_removals() == [] and r.store.unsynced_fingerprint_changes() == [], "the queues to clear")
  assert await r.clock.prints_by_finger(ann) == {}


async def test_a_replacement_swaps_the_print_in_one_transaction(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann, ada = await seed_employee(pg), await seed_employee(pg, "Ada", pin_username="1002", role=EmployeeRole.ADMIN)
  old = await seed_print(pg, ann)
  r = await rig()
  new = await r.clock.register_fingerprint(ann, b"new", Finger.LEFT_INDEX, approval=Approval(ada, pin_only=True), replaces=old)
  r.sync.wake()

  async def swapped() -> bool:
    return await db_prints(pg) == [(new.id, ann, "left_index")]

  await eventually(swapped, "the new print to replace the old")
  await eventually(lambda: r.store.unsynced_fingerprints() == [], "the new print to be marked synced")
  assert await r.clock.prints_by_finger(ann) == {Finger.LEFT_INDEX: new.id}


async def test_remove_then_add_the_same_finger_while_offline(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg)
  old = await seed_print(pg, ann)
  r = await rig()
  new = Fingerprint(
    id=uuid4(),
    employee_id=ann,
    finger=Finger.LEFT_INDEX,
    template=SecretBytes(b"new"),
    registered_at=datetime.now(UTC),
    instance_id="1",
  )
  # No await between the two, so no push runs before both are queued.
  r.store.remove_fingerprint(old)
  r.store.insert_fingerprint(new, origin="local")
  r.sync.wake()

  async def only_new() -> bool:
    return await db_prints(pg) == [(new.id, ann, "left_index")]

  await eventually(only_new, "the removal to land before the insert")
  assert r.alerts == []


async def test_pushes_scans_and_deletes_them_here(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  r = await rig()
  print_id = uuid4()
  scan = FingerprintScan(
    id=uuid4(),
    at=datetime.now(UTC),
    instance_id="1",
    result=ScanResult.NO_MATCH,
    best_fingerprint_id=print_id,
    best_employee_id=7,
    best_finger=Finger.LEFT_INDEX,
    best_score=12,
    scores={print_id: 12},
    margin=15,
    probe=SecretBytes(b"probe"),
    image=SecretBytes(b"image"),
    image_width=2,
    image_height=3,
  )
  r.store.insert_scan(scan, settled=True)
  r.sync.wake()

  async def pushed() -> bool:
    return bool(await admin_execute(pg, "SELECT 1 FROM fingerprint_scans WHERE id = %(id)s", {"id": scan.id}))

  await eventually(pushed, "the scan to reach PostgreSQL")
  [row] = await admin_execute(
    pg,
    "SELECT result::text, best_finger::text, scores, probe, image, image_width, image_height, outcome, db_login "
    "FROM fingerprint_scans WHERE id = %(id)s",
    {"id": scan.id},
  )
  assert row == ("no_match", "left_index", {str(print_id): 12}, b"probe", b"image", 2, 3, None, pg.role)
  await eventually(lambda: r.store.unsynced_scans() == [], "the local scan to be deleted")
  assert r.alerts == []


async def test_a_pushed_scan_carries_both_matchers(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  r = await rig()
  best, other = uuid4(), uuid4()
  scan = FingerprintScan(
    id=uuid4(),
    at=datetime.now(UTC),
    instance_id="1",
    result=ScanResult.MATCHED,
    margin=20,
    old_result=ScanResult.TOO_WEAK,
    afis_best_fingerprint_id=best,
    afis_best_employee_id=7,
    afis_best_finger=Finger.LEFT_INDEX,
    afis_best_score=52.5,
    afis_other_fingerprint_id=other,
    afis_other_employee_id=8,
    afis_other_finger=Finger.RIGHT_THUMB,
    afis_other_score=12.25,
    afis_scores={best: 52.5, other: 12.25},
    afis_result=ScanResult.MATCHED,
    afis_ms=37,
    matcher_setting=FingerprintMatcher.SOURCEAFIS,
    decided_by=MatcherName.SOURCEAFIS,
  )
  r.store.insert_scan(scan, settled=True)
  r.sync.wake()

  async def pushed() -> bool:
    return bool(await admin_execute(pg, "SELECT 1 FROM fingerprint_scans WHERE id = %(id)s", {"id": scan.id}))

  await eventually(pushed, "the scan to reach PostgreSQL")
  [row] = await admin_execute(
    pg,
    "SELECT old_result::text, afis_best_fingerprint_id, afis_best_employee_id, afis_best_finger::text, afis_best_score, "
    "afis_other_fingerprint_id, afis_other_employee_id, afis_other_finger::text, afis_other_score, afis_scores, "
    "afis_result::text, afis_ms, matcher_setting::text, decided_by::text FROM fingerprint_scans WHERE id = %(id)s",
    {"id": scan.id},
  )
  assert row == (
    "too_weak",
    best,
    7,
    "left_index",
    52.5,
    other,
    8,
    "right_thumb",
    12.25,
    {str(best): 52.5, str(other): 12.25},
    "matched",
    37,
    "sourceafis",
    "sourceafis",
  )
  assert r.alerts == []


async def test_a_settled_scan_reaches_the_database_without_a_wake(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  r = await rig()
  empty = ScanReport(ScanResult.NO_MATCH, None, None, (), 15, probe=b"", image=None)  # empty bytes must reach psycopg as bytes
  scan_id = await r.clock.record_scan(empty)

  async def pushed() -> bool:
    return bool(await admin_execute(pg, "SELECT 1 FROM fingerprint_scans WHERE id = %(id)s", {"id": scan_id}))

  await eventually(pushed, "the scan to reach PostgreSQL")
  [(probe,)] = await admin_execute(pg, "SELECT probe FROM fingerprint_scans WHERE id = %(id)s", {"id": scan_id})
  assert probe == b""
  assert r.alerts == []


async def test_a_backlog_drains_without_further_wakes(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  r = await rig()
  for _ in range(120):  # more than two batches
    r.store.insert_scan(
      FingerprintScan(id=uuid4(), at=datetime.now(UTC), instance_id="1", result=ScanResult.NO_MATCH, margin=15), settled=True
    )
  r.sync.wake()
  await eventually(lambda: r.store.unsynced_scans(limit=1) == [], "the backlog to drain")
  assert await admin_execute(pg, "SELECT count(*) FROM fingerprint_scans") == [(120,)]


async def test_refused_scans_are_dropped_and_dont_hold_back_later_ones(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  await admin_execute(pg, "ALTER TABLE fingerprint_scans ADD CONSTRAINT refuse_no_match CHECK (result <> 'no_match')")
  r = await rig()
  # More refused than a batch (50), all older than the one the database accepts.
  *_, accepted = scans = [
    FingerprintScan(id=uuid4(), at=datetime.now(UTC), instance_id="1", result=result, margin=15)
    for result in [ScanResult.NO_MATCH] * 60 + [ScanResult.RETRY]
  ]
  for scan in scans:
    r.store.insert_scan(scan, settled=True)
  r.sync.wake()
  await eventually(lambda: r.store.unsynced_scans(limit=1) == [], "every scan to leave the clock")
  assert await admin_execute(pg, "SELECT id FROM fingerprint_scans") == [(accepted.id,)]
  [(reason, _)] = r.alerts  # once, for 60 refusals
  assert reason == "Database refused a fingerprint scan"


async def test_catch_up_mirrors_the_scan_switches(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  await admin_execute(
    pg, "UPDATE config.settings SET save_scan_images = false, fingerprint_match_margin = 7, fingerprint_match_min_score = 50"
  )
  r = await rig()
  s = r.clock.settings()
  assert (s.save_scan_images, s.fingerprint_match_margin, s.fingerprint_match_min_score) == (False, 7, 50)


async def test_catch_up_mirrors_the_registration_bars(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  await admin_execute(
    pg,
    "UPDATE config.settings SET registration_min_detail_points = 11, registration_max_detail_points = 99,"
    " registration_centre_tolerance = 77, registration_agreement_bar = 55, registration_agreement_needed = 2,"
    " registration_resemblance_bar = 33",
  )
  r = await rig()
  s = r.clock.settings()
  assert (
    s.registration_min_detail_points,
    s.registration_max_detail_points,
    s.registration_centre_tolerance,
    s.registration_agreement_bar,
    s.registration_agreement_needed,
    s.registration_resemblance_bar,
  ) == (11, 99, 77, 55, 2, 33)


async def seed_afis(pg: Pg, fid: UUID, *, active: bool = True, built_at: datetime | None = None) -> UUID:
  vid = uuid4()
  await admin_execute(
    pg,
    "INSERT INTO afis_prints (id, fingerprint_id, templates, source, active, built_at, instance_id) "
    "VALUES (%(id)s, %(f)s, %(t)s, 'registration', %(a)s, %(b)s, '2')",
    {"id": vid, "f": fid, "t": [bytes([1, 2]), bytes([3])], "a": active, "b": built_at or datetime.now(UTC)},
  )
  return vid


def local_afis(fid: UUID, *, images: int = 2) -> tuple[AfisPrint, list[AfisPrintImage]]:
  v = AfisPrint(
    id=uuid4(),
    fingerprint_id=fid,
    templates=(SecretBytes(b"a"), SecretBytes(b"bb")),
    source=AfisPrintSource.REGISTRATION,
    active=True,
    built_at=datetime.now(UTC),
    instance_id="1",
  )
  return v, [
    AfisPrintImage(afis_print_id=v.id, position=n, image=SecretBytes(b"img%d" % n), width=3, height=2, scan_id=None)
    for n in range(images)
  ]


async def test_catch_up_copies_only_active_afis_versions(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg)
  fid = await seed_print(pg, ann)
  await seed_afis(pg, fid, active=False, built_at=datetime.now(UTC) - timedelta(days=1))
  active = await seed_afis(pg, fid)
  r = await rig()
  assert [v.id for v in r.store.afis_prints()] == [active]
  assert [bytes(t.get_secret_value()) for t in r.store.afis_prints()[0].templates] == [b"\x01\x02", b"\x03"]
  with contextlib.closing(sqlite3.connect(r.path)) as conn:
    assert conn.execute("SELECT count(*) FROM afis_prints").fetchone() == (1,)


async def test_a_new_version_is_mirrored_and_announced_as_a_print_change(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg)
  fid = await seed_print(pg, ann)
  r = await rig()
  changed: list[frozenset[str]] = []
  r.clock.add_change_listener(changed.append)
  vid = await seed_afis(pg, fid)
  # notify_changed runs after the store write returns, so wait for both.
  await eventually(
    lambda: [v.id for v in r.store.afis_prints()] == [vid] and frozenset({"fingerprints"}) in changed,
    "the version mirrored and announced",
  )


async def test_an_undone_version_leaves_the_store(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg)
  fid = await seed_print(pg, ann)
  await seed_afis(pg, fid)
  r = await rig()
  assert len(r.store.afis_prints()) == 1
  await admin_execute(pg, "SELECT backend.afis_undo(%(f)s)", {"f": fid})  # the only version: deactivated
  await eventually(lambda: r.store.afis_prints() == [], "the inactive version to be dropped")


async def test_a_local_version_and_its_images_are_pushed(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg)
  r = await rig()
  f = Fingerprint(
    id=uuid4(), employee_id=ann, finger=Finger.LEFT_INDEX, template=SecretBytes(b"t"), registered_at=datetime.now(UTC), instance_id="1"
  )
  v, images = local_afis(f.id)
  # No await between the inserts, so one push carries both: the version goes up after its print.
  r.store.insert_fingerprint(f, origin="local")
  r.store.insert_afis_print(v, images)
  r.sync.wake()

  async def landed() -> bool:
    return await admin_execute(pg, "SELECT 1 FROM afis_prints WHERE id = %(id)s", {"id": v.id}) != []

  await eventually(landed, "the version to reach PostgreSQL")
  rows = await admin_execute(pg, "SELECT templates, source::text, active FROM afis_prints WHERE id = %(id)s", {"id": v.id})
  assert [[bytes(t) for t in rows[0][0]], rows[0][1], rows[0][2]] == [[b"a", b"bb"], "registration", True]
  stored = await admin_execute(
    pg, "SELECT position, image, width, height FROM afis_print_images WHERE afis_print_id = %(id)s ORDER BY position", {"id": v.id}
  )
  assert [(p, bytes(i), w, h) for p, i, w, h in stored] == [(0, b"img0", 3, 2), (1, b"img1", 3, 2)]
  await eventually(
    lambda: r.store.unsynced_afis_prints() == [] and r.store.afis_print_images(v.id) == [], "the version to be marked synced"
  )
  assert r.alerts == []


async def test_a_registered_print_pushes_the_fingerprint_then_the_version_then_the_images(
  pg: Pg, rig: Callable[[], Awaitable[Rig]]
) -> None:
  ann = await seed_employee(pg)
  r = await rig()
  pixels = gzip.decompress((Path(__file__).parent / "fixtures" / "afis" / "ridges-0a.raw.gz").read_bytes())
  f = await r.clock.register_fingerprint(ann, b"tmpl", Finger.LEFT_INDEX, presses=[PressData(b"p", ScanImage(pixels, 384, 290))] * 2)
  r.sync.wake()

  async def landed() -> bool:
    return await admin_execute(pg, "SELECT 1 FROM afis_print_images") != []

  await eventually(landed, "the registered version's images to reach PostgreSQL")
  [(fid, templates)] = await admin_execute(pg, "SELECT fingerprint_id, templates FROM afis_prints")
  assert (fid, len(templates)) == (f.id, 2)
  rows = await admin_execute(pg, "SELECT position, width, height, scan_id FROM afis_print_images ORDER BY position")
  assert rows == [(0, 384, 290, None), (1, 384, 290, None)]
  await eventually(lambda: r.store.unsynced_afis_prints() == [], "the version to be marked synced")


async def test_a_version_whose_fingerprint_was_deleted_is_dropped_after_one_alert(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg)
  r = await rig()
  # Synced here, but the database never had it (or deleted it).
  f = Fingerprint(
    id=uuid4(), employee_id=ann, finger=Finger.LEFT_INDEX, template=SecretBytes(b"t"), registered_at=datetime.now(UTC), instance_id="1"
  )
  r.store.insert_fingerprint(f, origin="db")
  v, images = local_afis(f.id)
  r.store.insert_afis_print(v, images)
  r.sync.wake()
  await eventually(lambda: r.store.unsynced_afis_prints() == [], "the version to be dropped")
  assert r.store.afis_prints() == []
  [(subject, body)] = r.alerts
  assert subject == "SourceAFIS print dropped"
  assert body.startswith(f"Fingerprint {f.id} was deleted in the database, so this clock dropped its SourceAFIS version {v.id}")
  r.sync.wake()
  await asyncio.sleep(0.3)
  assert len(r.alerts) == 1


async def test_a_version_whose_fingerprint_isnt_pushed_yet_is_kept(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  ann = await seed_employee(pg)
  r = await rig()
  f = Fingerprint(
    id=uuid4(), employee_id=ann, finger=Finger.LEFT_INDEX, template=SecretBytes(b"t"), registered_at=datetime.now(UTC), instance_id="1"
  )
  v, images = local_afis(f.id)
  r.store.insert_afis_print(v, images)  # its fingerprint isn't stored, so nothing is pushed
  r.sync.wake()
  await asyncio.sleep(0.3)
  assert [x.id for x in r.store.afis_prints()] == [v.id]
  assert r.alerts == []


async def test_catch_up_mirrors_the_afis_settings(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  await admin_execute(
    pg,
    "UPDATE config.settings SET fingerprint_matcher = 'sourceafis_any', afis_match_min_score = 33.5, afis_match_margin = 2.5,"
    " afis_refine_wait_days = 3, afis_refine_scans = 4, afis_refine_screen_bar = 21.5",
  )
  r = await rig()
  s = r.clock.settings()
  assert (
    s.fingerprint_matcher.value,
    s.afis_match_min_score,
    s.afis_match_margin,
    s.afis_refine_wait_days,
    s.afis_refine_scans,
    s.afis_refine_screen_bar,
  ) == ("sourceafis_any", 33.5, 2.5, 3, 4, 21.5)


async def seed_scan_template(pg: Pg, *, age_days: float = 1, template: bytes | None = b"tpl") -> UUID:
  """A confirmed scan and its template row (the backend fills these in; the clock only reads them)."""
  scan_id = uuid4()
  await admin_execute(
    pg,
    "INSERT INTO fingerprint_scans (id, at, instance_id, result, margin) VALUES (%(id)s, now() - %(age)s * interval '1 day', '2', 'matched', 0)",
    {"id": scan_id, "age": age_days},
  )
  await admin_execute(
    pg,
    "INSERT INTO afis_scan_templates (id, fingerprint_id, employee_id, at, template) "
    "VALUES (%(id)s, %(f)s, %(e)s, now() - %(age)s * interval '1 day', %(t)s)",
    {"id": scan_id, "f": uuid4(), "e": SCAN_EMPLOYEE, "age": age_days, "t": template},
  )
  return scan_id


async def test_catch_up_mirrors_the_scan_templates(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  kept = await seed_scan_template(pg, age_days=2)
  unreadable = await seed_scan_template(pg, template=None)
  r = await rig()
  rows = {s.id: s for s in r.store.afis_scan_templates(datetime.now(UTC) - timedelta(days=28))}
  assert set(rows) == {kept, unreadable}
  assert rows[kept].employee_id == SCAN_EMPLOYEE
  template = rows[kept].template
  assert template is not None
  assert template.get_secret_value() == b"tpl"
  assert rows[unreadable].template is None


async def test_a_notified_scan_template_is_added_and_removed(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  # Review Focus 5: the delete is the database's prune, and reaches the clock as an ordinary notification.
  r = await rig()
  changed: list[frozenset[str]] = []
  r.clock.add_change_listener(changed.append)
  since = datetime.now(UTC) - timedelta(days=28)
  scan_id = await seed_scan_template(pg)
  await eventually(lambda: [s.id for s in r.store.afis_scan_templates(since)] == [scan_id], "the template to be mirrored")
  await eventually(lambda: frozenset({"afis_scan_templates"}) in changed, "the change to be announced")
  await admin_execute(pg, "DELETE FROM afis_scan_templates WHERE id = %(id)s", {"id": scan_id})
  await eventually(lambda: r.store.afis_scan_templates(since) == [], "the template to be removed")


async def test_catch_up_mirrors_the_afis_registration_settings(pg: Pg, rig: Callable[[], Awaitable[Rig]]) -> None:
  await admin_execute(
    pg,
    "UPDATE config.settings SET afis_centre_tolerance = 70, afis_min_detail_points = 12, afis_max_detail_points = 90,"
    " afis_agreement_bar = 31.5, afis_agreement_needed = 2, afis_resemblance_bar = 28.5, afis_resemblance_days = 14",
  )
  s = (await rig()).clock.settings()
  assert (
    s.afis_centre_tolerance,
    s.afis_min_detail_points,
    s.afis_max_detail_points,
    s.afis_agreement_bar,
    s.afis_agreement_needed,
    s.afis_resemblance_bar,
    s.afis_resemblance_days,
  ) == (70, 12, 90, 31.5, 2, 28.5, 14)
