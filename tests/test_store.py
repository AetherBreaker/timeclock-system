"""Tests for LocalStore."""

# Standard library imports
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

# Third party imports
import pytest
from pydantic import SecretBytes
from timeclock_schema.base import REVEAL
from timeclock_schema.enums import (
  AfisPrintSource,
  BypassReason,
  CorrectionAction,
  Finger,
  FingerprintChangeAction,
  PunchKind,
  ScanOutcome,
  ScanResult,
)
from timeclock_schema.models import (
  AfisPrint,
  AfisPrintImage,
  AfisScanTemplate,
  Employee,
  Fingerprint,
  FingerprintBypass,
  FingerprintChange,
  FingerprintScan,
  Group,
  Punch,
  PunchCorrection,
  Settings,
)

# First party imports
from timeclock_system.store import AFIS_GRACE, LocalStore, UnreadableRowError

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Iterator
  from pathlib import Path

T = datetime(2026, 10, 27, 12, tzinfo=UTC)
TWO, THREE = 2, 3


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
  return tmp_path / "t.sqlite3"


@pytest.fixture
def store(db_path: Path) -> Iterator[LocalStore]:
  s = LocalStore(db_path)
  yield s
  s.close()


def query(db_path: Path, sql: str) -> list[tuple]:
  # A second connection reads what the store wrote (WAL), without reaching into its internals.
  conn = sqlite3.connect(db_path)
  try:
    return conn.execute(sql).fetchall()
  finally:
    conn.close()


def punch(at: datetime = T, employee_id: int = 1, pid: UUID | None = None) -> Punch:
  return Punch(id=pid or uuid4(), employee_id=employee_id, kind=PunchKind.CLOCK_IN, at=at, instance_id="clock-a")


def override(p: Punch) -> FingerprintBypass:
  return FingerprintBypass(
    id=uuid4(),
    punch_id=p.id,
    employee_id=p.employee_id,
    manager_id=2,
    reason=BypassReason.OVERRIDE_NO_FINGERPRINT,
    pin_only=True,
    at=p.at,
    instance_id="clock-a",
  )


def fp(template: bytes = b"tmpl", fid: UUID | None = None, employee_id: int = 1) -> Fingerprint:
  return Fingerprint(
    id=fid or uuid4(),
    employee_id=employee_id,
    finger=Finger.LEFT_INDEX,
    template=SecretBytes(template),
    registered_at=T,
    instance_id="clock-a",
  )


def change(employee_id: int = 1) -> FingerprintChange:
  return FingerprintChange(
    id=uuid4(), employee_id=employee_id, finger=Finger.LEFT_INDEX, action=FingerprintChangeAction.ADD, at=T, instance_id="clock-a"
  )


def origins(db_path: Path) -> dict[UUID, tuple[str, int]]:
  return {UUID(r[0]): (r[1], r[2]) for r in query(db_path, "SELECT id, origin, synced FROM punches")}


def test_round_trip_keeps_secrets(store: LocalStore) -> None:
  store.insert_fingerprint(fp(b"\x00tmpl"), origin="local")
  assert store.fingerprints()[0].template.get_secret_value() == b"\x00tmpl"


def test_employee_round_trip_keeps_pin_hash(store: LocalStore) -> None:
  e = Employee(id=1, first_name="A", last_name="B", pin_username="1", pin_hash="hash", updated_at=T)  # pyright: ignore[reportArgumentType]
  store.replace_table("employees", [e])
  employee = store.load("employees")[0]
  assert isinstance(employee, Employee)
  assert employee.pin_hash.get_secret_value() == "hash"


def test_replace_table_upsert_and_delete(store: LocalStore) -> None:
  store.replace_table("groups", [Group(id=1, name="a"), Group(id=2, name="b")])
  store.upsert("groups", Group(id=2, name="c"))
  store.delete("groups", 1)
  assert store.load("groups") == [Group(id=2, name="c")]
  store.replace_table("groups", [Group(id=3, name="d")])
  assert store.load("groups") == [Group(id=3, name="d")]


def test_insert_punch_ignores_duplicate_ids(store: LocalStore) -> None:
  p = punch()
  assert store.insert_punch(p, origin="local") is True
  assert store.insert_punch(p, origin="local") is False
  assert len(store.punches()) == 1


def test_insert_punch_writes_the_punch_before_it_or_neither(store: LocalStore) -> None:
  p, before = punch(), punch(T - timedelta(microseconds=1))
  assert store.insert_punch(p, origin="local", before=before) is True
  assert store.unsynced_punches() == [(before, None), (p, None)]
  assert store.insert_punch(p, origin="local", before=punch(T - timedelta(seconds=1))) is False
  assert store.punches() == [before, p]


def test_local_punch_and_override_are_unsynced_together(store: LocalStore) -> None:
  p = punch()
  o = override(p)
  store.insert_punch(p, origin="local", bypass=o)
  assert store.unsynced_punches() == [(p, o)]
  store.mark_punch_synced(p.id)
  assert store.unsynced_punches() == []


def test_unsynced_punches_oldest_first(store: LocalStore) -> None:
  new, old = punch(T), punch(T - timedelta(hours=1))
  store.insert_punch(new, origin="local")
  store.insert_punch(old, origin="local")
  assert [x[0] for x in store.unsynced_punches()] == [old, new]


def test_peer_and_db_punches_are_never_pushed(store: LocalStore) -> None:
  store.insert_punch(punch(), origin="peer")
  store.insert_punch(punch(), origin="db")
  assert store.unsynced_punches() == []


def test_replace_db_punches_keeps_local_and_peer_copies(store: LocalStore, db_path: Path) -> None:
  p1, p2, p3, p4 = (punch() for _ in range(4))
  store.insert_punch(p1, origin="local")
  store.insert_punch(p2, origin="peer")
  store.insert_punch(p3, origin="db")
  store.replace_db_punches([p1, p4], since=T - timedelta(days=1))
  assert {p.id for p in store.punches()} == {p1.id, p2.id, p4.id}
  assert origins(db_path)[p1.id] == ("local", 0)


def test_replace_db_punches_deletes_synced_local_rows_absent_from_fetch(store: LocalStore) -> None:
  gone, unsynced = punch(), punch()
  store.insert_punch(gone, origin="local")
  store.mark_punch_synced(gone.id)
  store.insert_punch(unsynced, origin="local")
  store.replace_db_punches([], since=T - timedelta(days=1))
  assert {p.id for p in store.punches()} == {unsynced.id}


def test_replace_db_punches_leaves_rows_before_since(store: LocalStore) -> None:
  old = punch(T - timedelta(days=10))
  store.insert_punch(old, origin="db")
  store.replace_db_punches([], since=T - timedelta(days=1))
  assert [p.id for p in store.punches()] == [old.id]


def test_replace_db_punches_updates_json_and_promotes_peer(store: LocalStore, db_path: Path) -> None:
  local, peer = punch(), punch()
  store.insert_punch(local, origin="local")
  store.mark_punch_synced(local.id)
  store.insert_punch(peer, origin="peer")
  amended = local.model_copy(update={"at": T + timedelta(minutes=5)})
  store.replace_db_punches([amended, peer], since=T - timedelta(days=1))
  assert next(p for p in store.punches() if p.id == local.id).at == T + timedelta(minutes=5)
  assert origins(db_path) == {local.id: ("local", 1), peer.id: ("db", 1)}


def test_upsert_db_punch_updates_an_existing_local_row(store: LocalStore, db_path: Path) -> None:
  p = punch()
  store.insert_punch(p, origin="local")
  store.mark_punch_synced(p.id)
  store.upsert_db_punch(p.model_copy(update={"at": T + timedelta(minutes=1)}))
  assert store.punches()[0].at == T + timedelta(minutes=1)
  assert origins(db_path)[p.id] == ("local", 1)
  new = punch()
  store.upsert_db_punch(new)
  assert origins(db_path)[new.id] == ("db", 1)


def test_delete_punch_removes_its_override(store: LocalStore, db_path: Path) -> None:
  p = punch()
  store.insert_punch(p, origin="local", bypass=override(p))
  store.delete_punch(p.id)
  assert store.punches() == []
  assert query(db_path, "SELECT count(*) FROM fingerprint_bypasses")[0][0] == 0


def test_punches_filter_by_employee(store: LocalStore) -> None:
  a, b = punch(employee_id=1), punch(employee_id=2)
  store.insert_punch(a, origin="db")
  store.insert_punch(b, origin="db")
  assert store.punches(2) == [b]


def test_corrections_join_on_punch_employee(store: LocalStore) -> None:
  a, b = punch(employee_id=1), punch(employee_id=2)
  store.insert_punch(a, origin="db")
  store.insert_punch(b, origin="db")
  ca = PunchCorrection(id=uuid4(), punch_id=a.id, action=CorrectionAction.VOID, recorded_at=T)
  cb = PunchCorrection(id=uuid4(), punch_id=b.id, action=CorrectionAction.VOID, recorded_at=T)
  store.upsert_correction(ca)
  store.upsert_correction(cb)
  assert store.corrections(1) == [ca]
  assert len(store.corrections()) == TWO
  store.delete_correction(ca.id)
  store.replace_corrections([ca])
  assert store.corrections() == [ca]


def test_prune_deletes_old_synced_punches_but_not_unsynced_or_kept(store: LocalStore) -> None:
  old = T - timedelta(days=10)
  synced, unsynced, kept, other = punch(old), punch(old), punch(old, employee_id=2), punch(old, employee_id=3)
  store.insert_punch(synced, origin="db")
  store.insert_punch(unsynced, origin="local")
  store.insert_punch(kept, origin="db")
  store.insert_punch(other, origin="db")
  assert store.prune(T - timedelta(days=5), {2: old}) == TWO
  assert {p.id for p in store.punches()} == {unsynced.id, kept.id}


def test_prune_drops_orphaned_corrections(store: LocalStore) -> None:
  old = punch(T - timedelta(days=10))
  fresh = punch()
  store.insert_punch(old, origin="db")
  store.insert_punch(fresh, origin="db")
  for p in (old, fresh):
    store.upsert_correction(PunchCorrection(id=uuid4(), punch_id=p.id, action=CorrectionAction.VOID, recorded_at=T))
  assert store.prune(T - timedelta(days=5), {}) == TWO
  assert [c.punch_id for c in store.corrections()] == [fresh.id]


def test_fingerprint_replace_rule(store: LocalStore) -> None:
  deleted, unsynced, kept = fp(), fp(), fp()
  store.insert_fingerprint(deleted, origin="local")
  store.mark_fingerprint_synced(deleted.id)
  store.insert_fingerprint(unsynced, origin="local")
  store.insert_fingerprint(kept, origin="db")
  assert store.unsynced_fingerprints() == [(unsynced, None)]
  store.replace_db_fingerprints([kept])
  assert {f.id for f in store.fingerprints()} == {unsynced.id, kept.id}
  store.upsert_db_fingerprint(fp(b"new"))
  assert len(store.fingerprints()) == THREE
  store.delete_fingerprint(kept.id)
  assert len(store.fingerprints()) == TWO
  assert store.insert_fingerprint(unsynced, origin="local") is False


def test_settings_default_when_missing(store: LocalStore) -> None:
  assert store.get_settings() == Settings()
  store.set_settings(Settings(breaks_enabled=False))
  assert store.get_settings() == Settings(breaks_enabled=False)


def test_meta_round_trip(store: LocalStore) -> None:
  assert store.get_meta("k") is None
  store.set_meta("k", "v")
  store.set_meta("k", "w")
  assert store.get_meta("k") == "w"


def test_naive_timestamps_never_stored(store: LocalStore, db_path: Path) -> None:
  store.insert_punch(punch(T), origin="local")
  store.insert_punch(punch(datetime(2026, 10, 27, 5, tzinfo=timezone(timedelta(hours=-7)))), origin="local")
  stored = [r[0] for r in query(db_path, "SELECT at FROM punches")]
  assert len(stored) == TWO
  assert all(a.endswith(("Z", "+00:00")) for a in stored)


def employee(employee_id: int, pin_hash: str = "$2a$06$" + "a" * 53) -> Employee:
  return Employee(
    id=employee_id,
    first_name="E",
    last_name=str(employee_id),
    pin_username=str(employee_id),
    pin_hash=pin_hash,  # pyright: ignore[reportArgumentType]
    updated_at=T,
  )


def login_bypass(employee_id: int, at: datetime = T) -> FingerprintBypass:
  return FingerprintBypass(id=uuid4(), employee_id=employee_id, reason=BypassReason.ADMIN_PIN_LOGIN, at=at, instance_id="clock-a")


def test_pending_employee_is_accepted_into_the_mirror(store: LocalStore) -> None:
  new = employee(10001)
  store.insert_pending_employee(new)
  assert store.pending_employees() == [new]
  assert store.load("employees") == []
  store.accept_employee(new)
  assert store.pending_employees() == []
  assert store.load("employees") == [new]


def test_replace_employees_settles_only_a_matching_pending_row(store: LocalStore) -> None:
  ours, theirs = employee(10001), employee(10002)
  store.insert_pending_employee(ours)
  store.insert_pending_employee(theirs)
  # The mirror now holds 10001 with our hash (a lost acknowledgement) and someone else's 10002 (a refusal).
  store.replace_employees([employee(10001), employee(10002, pin_hash="$2a$06$" + "b" * 53)])
  assert store.pending_employees() == [theirs]
  assert [e.model_dump()["id"] for e in store.load("employees")] == [10001, 10002]


def test_a_pending_employees_records_are_held(store: LocalStore) -> None:
  store.insert_pending_employee(employee(10001))
  held, free = punch(employee_id=10001), punch(employee_id=1)
  store.insert_punch(held, origin="local", bypass=override(held))
  store.insert_punch(free, origin="local")
  store.insert_fingerprint(fp().model_copy(update={"employee_id": 10001}), origin="local")
  store.insert_bypass(login_bypass(10001))
  assert [p.id for p, _ in store.unsynced_punches()] == [free.id]
  assert store.unsynced_fingerprints() == []
  assert store.unsynced_bypasses() == []
  store.accept_employee(employee(10001))
  assert {p.id for p, _ in store.unsynced_punches()} == {held.id, free.id}
  assert len(store.unsynced_fingerprints()) == 1
  assert len(store.unsynced_bypasses()) == 1


def test_rows_of_a_pending_id_from_elsewhere_are_hidden(store: LocalStore) -> None:
  # The database's employee 10001 is someone else: their punches and prints must not be filed under ours here.
  store.insert_pending_employee(employee(10001))
  ours, theirs = punch(employee_id=10001), punch(at=T + timedelta(minutes=1), employee_id=10001)
  store.insert_punch(ours, origin="local")
  store.upsert_db_punch(theirs)
  their_print = fp(b"theirs").model_copy(update={"employee_id": 10001})
  store.upsert_db_fingerprint(their_print)
  store.upsert_correction(PunchCorrection(id=uuid4(), punch_id=theirs.id, action=CorrectionAction.VOID, recorded_at=T))
  assert [p.id for p in store.punches(10001)] == [ours.id]
  assert [p.id for p in store.punches()] == [ours.id]
  assert store.corrections(10001) == []
  assert store.fingerprints() == []
  store.accept_employee(employee(10001))  # accepted: then it is the database's 10001, and everything shows
  assert {p.id for p in store.punches(10001)} == {ours.id, theirs.id}
  assert store.fingerprints() == [their_print]


def test_login_bypass_queue_and_prune(store: LocalStore) -> None:
  old, recent = login_bypass(1, T - timedelta(days=10)), login_bypass(1)
  store.insert_bypass(old)
  store.insert_bypass(recent)
  assert store.unsynced_bypasses() == [old, recent]
  store.mark_bypass_synced(old.id)
  assert store.unsynced_bypasses() == [recent]
  store.prune(T - timedelta(days=7), {})
  store.mark_bypass_synced(recent.id)
  assert store.unsynced_bypasses() == []
  assert store.prune(T - timedelta(days=7), {}) == 0  # nothing old left; the recent one stays


def test_prune_keeps_unsynced_login_bypasses_with_no_punches_stored(store: LocalStore) -> None:
  pending = login_bypass(1, T - timedelta(days=10))
  store.insert_bypass(pending)
  store.prune(T - timedelta(days=7), {})  # `punches` is empty: NULL NOT IN (empty set) is true
  assert store.unsynced_bypasses() == [pending]


def test_a_punch_and_its_bypass_sync_together(store: LocalStore, db_path: Path) -> None:
  p = punch()
  store.insert_punch(p, origin="local", bypass=override(p))
  store.mark_punch_synced(p.id)
  assert query(db_path, "SELECT synced FROM fingerprint_bypasses") == [(1,)]


def test_removed_print_stays_gone_through_catch_up_and_notifications(store: LocalStore) -> None:
  f = fp()
  store.upsert_db_fingerprint(f)
  store.remove_fingerprint(f.id)
  store.replace_db_fingerprints([f])
  store.upsert_db_fingerprint(f)
  assert store.fingerprints() == []
  assert store.pending_removals() == [f.id]
  store.mark_removal_synced(f.id)
  assert store.pending_removals() == []


def test_removing_a_print_mid_push_stays_removed(store: LocalStore) -> None:
  # The push may be inserting it right now, so its removal is queued too; the insert's notification can't bring it back.
  f = fp()
  store.insert_fingerprint(f, origin="local")
  store.remove_fingerprint(f.id)
  assert store.pending_removals() == [f.id]
  assert store.unsynced_fingerprints() == []
  store.mark_fingerprint_synced(f.id)  # the in-flight insert landed
  store.upsert_db_fingerprint(f)
  assert store.fingerprints() == []
  assert store.pending_removals() == [f.id]


def test_replacing_pairs_the_new_print_with_the_old(store: LocalStore, db_path: Path) -> None:
  old, new = fp(b"old"), fp(b"new")
  store.upsert_db_fingerprint(old)
  store.insert_fingerprint(new, origin="local", replaces=old.id)
  assert [f.id for f in store.fingerprints()] == [new.id]
  assert [(f.id, r) for f, r in store.unsynced_fingerprints()] == [(new.id, old.id)]
  assert store.pending_removals() == []
  store.replace_db_fingerprints([old])  # a catch-up read before the push lands
  assert [f.id for f in store.fingerprints()] == [new.id]
  store.mark_fingerprint_synced(new.id)
  assert store.unsynced_fingerprints() == []
  assert query(db_path, "SELECT count(*) FROM fingerprint_removals") == [(0,)]


def test_replacing_an_unsynced_replacement_still_removes_the_database_print(store: LocalStore) -> None:
  a, b, c = fp(b"a"), fp(b"b"), fp(b"c")
  store.upsert_db_fingerprint(a)
  store.insert_fingerprint(b, origin="local", replaces=a.id)
  store.insert_fingerprint(c, origin="local", replaces=b.id)
  assert [(f.id, r) for f, r in store.unsynced_fingerprints()] == [(c.id, a.id)]
  assert [f.id for f in store.fingerprints()] == [c.id]
  assert store.pending_removals() == [b.id]  # in case its push was in flight; pushed before c


def test_removing_an_unsynced_replacement_removes_the_database_print(store: LocalStore) -> None:
  a, b = fp(b"a"), fp(b"b")
  store.upsert_db_fingerprint(a)
  store.insert_fingerprint(b, origin="local", replaces=a.id)
  store.remove_fingerprint(b.id)
  assert sorted(store.pending_removals()) == sorted([a.id, b.id])
  assert store.unsynced_fingerprints() == []


def test_fingerprint_changes_queue_and_clear(store: LocalStore) -> None:
  c = change()
  store.insert_fingerprint_change(c)
  assert store.unsynced_fingerprint_changes() == [c]
  store.mark_fingerprint_change_synced(c.id)
  assert store.unsynced_fingerprint_changes() == []
  pending = Employee(id=7, first_name="A", last_name="B", pin_username="7", pin_hash="hash", updated_at=T)  # pyright: ignore[reportArgumentType]
  store.insert_pending_employee(pending)
  store.insert_fingerprint_change(change(employee_id=7))
  assert store.unsynced_fingerprint_changes() == []


BAD = '{"unknown": 1}'


def raw(db_path: Path, sql: str, params: tuple = ()) -> None:
  conn = sqlite3.connect(db_path)
  with conn:
    conn.execute(sql, params)
  conn.close()


def test_an_unreadable_copied_table_is_emptied(db_path: Path) -> None:
  LocalStore(db_path).close()
  good = Group(id=1, name="g")
  raw(db_path, "INSERT INTO groups (id, json) VALUES (1, ?)", (good.model_dump_json(),))
  raw(db_path, "INSERT INTO groups (id, json) VALUES (2, ?)", (BAD,))
  raw(db_path, "INSERT INTO employees (id, json) VALUES (1, ?)", (employee(1).model_dump_json(context=REVEAL),))
  LocalStore(db_path).close()
  assert query(db_path, "SELECT count(*) FROM groups") == [(0,)]
  assert query(db_path, "SELECT count(*) FROM employees") == [(1,)]


def test_emptying_a_part_says_what_and_why(db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
  LocalStore(db_path).close()
  raw(db_path, "INSERT INTO groups (id, json) VALUES (2, ?)", (BAD,))
  with caplog.at_level("WARNING"):
    LocalStore(db_path).close()
  (message,) = [r.getMessage() for r in caplog.records if "emptied" in r.getMessage()]
  assert message.startswith("emptied groups (all rows): dropped 1 rows, at least one unreadable (first error: ")
  assert "('id',)" in message
  assert "missing" in message


@pytest.mark.parametrize(
  ("table", "columns", "values"),
  [
    ("punches", "id, employee_id, at, origin, synced", "?, 1, 'x', 'db', {s}"),
    ("fingerprints", "id, employee_id, origin, synced", "?, 1, 'db', {s}"),
    ("fingerprint_bypasses", "id, punch_id, at, synced", "?, NULL, 'x', {s}"),
  ],
)
def test_only_the_copied_part_empties(db_path: Path, table: str, columns: str, values: str) -> None:
  LocalStore(db_path).close()
  good = {"punches": punch(), "fingerprints": fp(), "fingerprint_bypasses": override(punch())}[table]
  for synced, body in ((1, BAD), (0, good.model_dump_json(context=REVEAL))):
    raw(db_path, f"INSERT INTO {table} ({columns}, json) VALUES ({values.format(s=synced)}, ?)", (str(uuid4()), body))
  LocalStore(db_path).close()
  assert query(db_path, f"SELECT synced FROM {table}") == [(0,)]


def test_a_bad_settings_row_reads_as_defaults(db_path: Path) -> None:
  LocalStore(db_path).close()
  raw(db_path, "INSERT INTO settings (id, json) VALUES (1, ?)", ('{"paid_break_minutes": "lots"}',))
  s = LocalStore(db_path)
  try:
    assert s.get_settings() == Settings()
  finally:
    s.close()


@pytest.mark.parametrize(
  ("table", "columns", "values"),
  [
    ("pending_employees", "id", "?"),
    ("punches", "id, employee_id, at, origin, synced", "?, 1, 'x', 'local', 0"),
    ("fingerprint_bypasses", "id, punch_id, at, synced", "?, NULL, 'x', 0"),
    ("fingerprints", "id, employee_id, origin, synced", "?, 1, 'local', 0"),
    ("afis_prints", "id, fingerprint_id, origin, synced", "?, 'f', 'local', 0"),
    ("fingerprint_changes", "id, employee_id", "?, 1"),
    ("fingerprint_scans", "id, at, settled", "?, 'x', 1"),
  ],
)
def test_an_unreadable_unsent_row_stops_the_clock(db_path: Path, table: str, columns: str, values: str) -> None:
  LocalStore(db_path).close()
  row_id = 5 if table == "pending_employees" else str(uuid4())
  raw(db_path, f"INSERT INTO {table} ({columns}, json) VALUES ({values}, ?)", (row_id, BAD))
  with pytest.raises(UnreadableRowError, match=f"{table} row {row_id} can't be read"):
    LocalStore(db_path)


def test_prints_without_a_finger_follow_the_row_rules(db_path: Path) -> None:
  LocalStore(db_path).close()
  raw(
    db_path,
    "INSERT INTO fingerprints (id, employee_id, origin, synced, json) VALUES (?, 1, 'db', 1, ?)",
    (str(uuid4()), '{"employee_id": 1}'),
  )
  LocalStore(db_path).close()
  assert query(db_path, "SELECT count(*) FROM fingerprints") == [(0,)]
  unsent_id = uuid4()
  raw(
    db_path,
    "INSERT INTO fingerprints (id, employee_id, origin, synced, json) VALUES (?, 1, 'local', 0, ?)",
    (str(unsent_id), '{"employee_id": 1}'),
  )
  with pytest.raises(UnreadableRowError, match=str(unsent_id)):
    LocalStore(db_path)


def scan(at: datetime = T, scores: dict[UUID, int] | None = None) -> FingerprintScan:
  return FingerprintScan(
    id=uuid4(),
    at=at,
    instance_id="clock-a",
    result=ScanResult.MATCHED,
    best_fingerprint_id=uuid4(),
    best_employee_id=1,
    best_finger=Finger.LEFT_INDEX,
    best_score=90,
    margin=15,
    probe=SecretBytes(b"probe-bytes"),
    image=SecretBytes(b"image-bytes"),
    image_width=2,
    image_height=3,
    scores=scores or {},
  )


def test_scan_round_trips_with_its_bytes(store: LocalStore, db_path: Path) -> None:
  s = scan(scores={uuid4(): 90})
  store.insert_scan(s, settled=True)
  [got] = store.unsynced_scans()
  assert got == s
  assert got.probe is not None
  assert got.image is not None
  assert (got.probe.get_secret_value(), got.image.get_secret_value()) == (b"probe-bytes", b"image-bytes")
  assert "bytes" not in query(db_path, "SELECT json FROM fingerprint_scans")[0][0]
  store.delete_scan(s.id)
  assert store.unsynced_scans() == []


def test_open_scan_waits_for_its_outcome(store: LocalStore) -> None:
  s, pid = scan(), uuid4()
  store.insert_scan(s, settled=False)
  assert store.unsynced_scans() == []
  store.settle_scan(s.id, ScanOutcome.PUNCHED, pid)
  [got] = store.unsynced_scans()
  assert (got.outcome, got.punch_id) == (ScanOutcome.PUNCHED, pid)
  store.settle_scan(s.id, ScanOutcome.CANCELLED)
  store.settle_scan(uuid4(), ScanOutcome.CANCELLED)  # unknown: nothing
  assert [(g.outcome, g.punch_id) for g in store.unsynced_scans()] == [(ScanOutcome.PUNCHED, pid)]


def test_unsynced_scans_oldest_first_up_to_the_limit(store: LocalStore) -> None:
  late, early = scan(T + timedelta(minutes=1)), scan(T)
  store.insert_scan(late, settled=True)
  store.insert_scan(early, settled=True)
  assert [x.id for x in store.unsynced_scans()] == [early.id, late.id]
  assert [x.id for x in store.unsynced_scans(limit=1)] == [early.id]


def test_settle_open_scans_leaves_the_outcome_empty(store: LocalStore) -> None:
  store.insert_scan(scan(), settled=False)
  store.settle_open_scans()
  assert [x.outcome for x in store.unsynced_scans()] == [None]


def test_the_scan_push_query_uses_the_settled_index(store: LocalStore, db_path: Path) -> None:
  store.insert_scan(scan(), settled=True)  # the schema is created on open
  plan = query(
    db_path,
    "EXPLAIN QUERY PLAN SELECT id, json FROM fingerprint_scans WHERE settled = 1 AND (afis_pending = 0 OR at < 'x') "
    "ORDER BY at, rowid LIMIT 50",
  )
  detail = " ".join(row[3] for row in plan)
  assert "fingerprint_scans_settled_at" in detail
  assert "TEMP B-TREE" not in detail


def afis_update(print_id: UUID) -> dict[str, object]:
  """SourceAFIS's fields for a scan, as `Clock.record_afis` hands them over."""
  return {
    "afis_best_fingerprint_id": print_id,
    "afis_best_employee_id": 1,
    "afis_best_finger": Finger.LEFT_INDEX,
    "afis_best_score": 41.5,
    "afis_scores": {print_id: 41.5},
    "afis_result": ScanResult.MATCHED,
    "afis_ms": 30,
  }


def test_afis_answer_before_the_row_is_stored(store: LocalStore, db_path: Path) -> None:
  # Review Focus 2: under `old` the answer is posted right behind the decision, so it can reach the store first.
  s, fid = scan(), uuid4()
  store.attach_afis(s.id, afis_update(fid))
  store.insert_scan(s, settled=True, afis_pending=True)
  [got] = store.unsynced_scans(now=s.at)  # not held: the parked answer cleared the wait
  assert (got.afis_best_fingerprint_id, got.afis_result, got.afis_scores, got.afis_ms) == (fid, ScanResult.MATCHED, {fid: 41.5}, 30)
  assert got.best_score == s.best_score
  assert query(db_path, "SELECT count(*) FROM scan_afis_early") == [(0,)]


def test_afis_answer_after_the_row_is_stored(store: LocalStore, db_path: Path) -> None:
  s, fid = scan(), uuid4()
  store.insert_scan(s, settled=True, afis_pending=True)
  assert store.unsynced_scans(now=s.at) == []
  store.attach_afis(s.id, afis_update(fid))
  [got] = store.unsynced_scans(now=s.at)
  assert (got.afis_best_fingerprint_id, got.afis_best_score, got.afis_result) == (fid, 41.5, ScanResult.MATCHED)
  assert got.probe == s.probe
  assert query(db_path, "SELECT count(*) FROM scan_afis_early") == [(0,)]


def test_pending_scan_waits_for_its_afis_answer_then_the_grace(store: LocalStore) -> None:
  # Review Focus 2: an answer that never comes (a restart mid-scan) holds the row back only for the grace.
  s = scan()
  store.insert_scan(s, settled=True, afis_pending=True)
  assert store.unsynced_scans(now=s.at + AFIS_GRACE - timedelta(seconds=1)) == []
  [got] = store.unsynced_scans(now=s.at + AFIS_GRACE + timedelta(seconds=1))
  assert (got.id, got.afis_result, got.afis_scores) == (s.id, None, {})


def test_an_open_pending_scan_still_waits_for_its_outcome(store: LocalStore) -> None:
  s = scan()
  store.insert_scan(s, settled=False, afis_pending=True)
  store.attach_afis(s.id, afis_update(uuid4()))
  assert store.unsynced_scans(now=s.at) == []
  store.settle_scan(s.id, ScanOutcome.PUNCHED)
  [got] = store.unsynced_scans(now=s.at)
  assert (got.outcome, got.afis_result) == (ScanOutcome.PUNCHED, ScanResult.MATCHED)


def test_startup_drops_parked_answers_past_the_grace(db_path: Path) -> None:
  # Their scans were never stored, for example after a restart mid-scan.
  s = LocalStore(db_path)
  stale, fresh = uuid4(), uuid4()
  s.attach_afis(stale, afis_update(uuid4()))
  s.attach_afis(fresh, afis_update(uuid4()))
  s.close()
  old = (datetime.now(UTC) - AFIS_GRACE - timedelta(seconds=1)).isoformat(timespec="microseconds")
  raw(db_path, "UPDATE scan_afis_early SET at = ? WHERE id = ?", (old, str(stale)))
  LocalStore(db_path).close()
  assert query(db_path, "SELECT id FROM scan_afis_early") == [(str(fresh),)]


def test_an_older_store_gains_the_afis_pending_column(db_path: Path) -> None:
  conn = sqlite3.connect(db_path)
  conn.execute(
    "CREATE TABLE fingerprint_scans (id TEXT PRIMARY KEY, at TEXT NOT NULL, settled INTEGER NOT NULL, json TEXT NOT NULL, probe BLOB, image BLOB)"
  )
  conn.commit()
  conn.close()
  s = LocalStore(db_path)
  try:
    s.insert_scan(scan(), settled=True, afis_pending=True)
    assert len(s.unsynced_scans(now=T + AFIS_GRACE * 2)) == 1
  finally:
    s.close()


def afis(fid: UUID, *, active: bool = True, built_at: datetime = T, vid: UUID | None = None) -> AfisPrint:
  return AfisPrint(
    id=vid or uuid4(),
    fingerprint_id=fid,
    templates=(SecretBytes(b"t0"), SecretBytes(b"t1")),
    source=AfisPrintSource.REGISTRATION,
    active=active,
    built_at=built_at,
    instance_id="clock-a",
  )


def afis_image(vid: UUID, position: int) -> AfisPrintImage:
  return AfisPrintImage(afis_print_id=vid, position=position, image=SecretBytes(b"img%d" % position), width=3, height=2, scan_id=None)


def test_a_local_afis_print_round_trips_until_synced(store: LocalStore, db_path: Path) -> None:
  f = fp()
  store.insert_fingerprint(f, origin="db")
  v = afis(f.id)
  store.insert_afis_print(v, [afis_image(v.id, 0), afis_image(v.id, 1)])
  assert store.unsynced_afis_prints() == [v]
  assert [i.image.get_secret_value() for i in store.afis_print_images(v.id)] == [b"img0", b"img1"]
  assert store.afis_print_images(v.id)[0].width == THREE
  store.mark_afis_print_synced(v.id)
  assert store.unsynced_afis_prints() == []
  assert store.afis_print_images(v.id) == []
  assert store.afis_prints() == [v]
  assert query(db_path, "SELECT count(*) FROM afis_print_images") == [(0,)]


def test_a_version_waits_for_its_fingerprint_to_be_pushed(store: LocalStore) -> None:
  f = fp()
  store.insert_fingerprint(f, origin="local")
  v = afis(f.id)
  store.insert_afis_print(v, [])
  assert store.unsynced_afis_prints() == []
  store.mark_fingerprint_synced(f.id)
  assert store.unsynced_afis_prints() == [v]


def test_replace_db_afis_prints_keeps_unsynced_local_versions(store: LocalStore) -> None:
  f = fp()
  mine, kept, gone, fetched = afis(f.id), afis(uuid4()), afis(uuid4()), afis(uuid4())
  store.insert_afis_print(mine, [afis_image(mine.id, 0)])
  store.upsert_db_afis_print(gone)
  store.upsert_db_afis_print(kept)
  store.replace_db_afis_prints([kept, fetched])
  assert {v.id for v in store.afis_prints()} == {mine.id, kept.id, fetched.id}
  assert len(store.afis_print_images(mine.id)) == 1
  store.mark_afis_print_synced(mine.id)
  store.replace_db_afis_prints([])  # a synced local version the database no longer holds goes too
  assert store.afis_prints() == []


def test_afis_prints_offers_one_active_version_per_fingerprint(store: LocalStore) -> None:
  fid = uuid4()
  old, new, inactive = afis(fid, built_at=T), afis(fid, built_at=T + timedelta(days=1)), afis(uuid4(), active=False)
  for v in (old, new, inactive):
    store.upsert_db_afis_print(v)
  assert store.afis_prints() == [new]
  store.delete_afis_print(new.id)
  assert store.afis_prints() == [old]


def test_deleting_a_fingerprint_takes_its_versions_with_it(store: LocalStore, db_path: Path) -> None:
  f, other = fp(), fp()
  for g in (f, other):
    store.insert_fingerprint(g, origin="db")
  v, w = afis(f.id), afis(other.id)
  store.insert_afis_print(v, [afis_image(v.id, 0)])
  store.upsert_db_afis_print(w)
  store.delete_fingerprint(f.id)
  assert [x.id for x in store.afis_prints()] == [w.id]
  assert query(db_path, "SELECT count(*) FROM afis_print_images") == [(0,)]
  store.remove_fingerprint(other.id)
  assert store.afis_prints() == []


def scan_template(*, at: datetime = T, template: bytes | None = b"tpl", sid: UUID | None = None) -> AfisScanTemplate:
  return AfisScanTemplate(
    id=sid or uuid4(),
    fingerprint_id=uuid4(),
    employee_id=1,
    at=at,
    template=None if template is None else SecretBytes(template),
  )


def test_scan_templates_round_trip_oldest_first(store: LocalStore) -> None:
  newer, older, unreadable = (
    scan_template(at=T),
    scan_template(at=T - timedelta(days=1)),
    scan_template(at=T + timedelta(minutes=1), template=None),
  )
  store.replace_afis_scan_templates([newer, older, unreadable])
  assert store.afis_scan_templates(T - timedelta(days=2)) == [older, newer, unreadable]
  store.replace_afis_scan_templates([newer])  # a catch-up replaces the whole table
  assert store.afis_scan_templates(T - timedelta(days=2)) == [newer]


def test_a_scan_template_upserts_and_deletes(store: LocalStore) -> None:
  row = scan_template()
  store.upsert_afis_scan_template(row)
  store.upsert_afis_scan_template(row)
  changed = row.model_copy(update={"template": SecretBytes(b"other")})
  store.upsert_afis_scan_template(changed)
  assert store.afis_scan_templates(T - timedelta(days=1)) == [changed]
  store.delete_afis_scan_template(row.id)
  assert store.afis_scan_templates(T - timedelta(days=1)) == []


def test_scan_templates_drop_and_filter_by_at(store: LocalStore) -> None:
  old, mid, new = (scan_template(at=T - timedelta(days=d)) for d in (30, 10, 1))
  store.replace_afis_scan_templates([old, mid, new])
  assert store.afis_scan_templates(T - timedelta(days=5)) == [new]
  assert store.drop_afis_scan_templates(T - timedelta(days=28)) == 1
  assert store.afis_scan_templates(T - timedelta(days=40)) == [mid, new]
