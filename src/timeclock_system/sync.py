"""Mirror PostgreSQL into the local store and push this clock's records, through the backend's relay (spec §6.6).

One task owns one connection. Any database or network error drops it and the loop starts over from connecting, except
the database refusing one pushed record: that record is alerted, kept and retried (a scan is dropped), and the push goes
on (see _push).
"""

# Standard library imports
import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, LiteralString, cast
from uuid import UUID

# Third party imports
import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from timeclock_schema.models import (
  AfisPrint,
  AfisScanTemplate,
  BusinessHours,
  Employee,
  Fingerprint,
  Group,
  Punch,
  PunchCorrection,
  RuleRow,
  Settings,
)
from timeclock_schema.wire import NOTIFY_CHANNEL, Notification

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Callable

  # Third party imports
  from psycopg import AsyncConnection
  from timeclock_schema.base import TimeclockModel

  # First party imports
  from timeclock_system.clock import ChangeTable, Clock
  from timeclock_system.store import LocalStore, MirrorTable

logger = logging.getLogger(__name__)

# Explicit column lists: a list keeps `extra="ignore"` meaningful (a newer schema's columns don't reach an older clock).
_SELECT: Final[dict[str, LiteralString]] = {
  "employees": (
    "SELECT id, first_name, middle_name, last_name, pin_username, pin_hash, role, active, group_id, phone, email, fingerprint_exempt, updated_at FROM employees"
  ),
  "groups": "SELECT id, name FROM groups",
  "rules": "SELECT id, kind, params, group_id, employee_id, on_violation, updated_at FROM rules",
  "config.business_hours": "SELECT id, weekday, opens, closes FROM config.business_hours",
  "config.settings": (
    "SELECT auto_clock_out_enabled, auto_clock_out_run_time, auto_clock_out_stamp_time, lunches_enabled, breaks_enabled, "
    "paid_break_minutes, break_limit_minutes, weekly_hours_alert, save_scan_images, fingerprint_match_margin, "
    "fingerprint_match_min_score, registration_min_detail_points, registration_max_detail_points, registration_centre_tolerance, "
    "registration_agreement_bar, registration_agreement_needed, registration_resemblance_bar, fingerprint_matcher, "
    "afis_match_min_score, afis_match_margin, afis_refine_wait_days, afis_refine_scans, afis_refine_screen_bar, "
    "afis_centre_tolerance, afis_min_detail_points, afis_max_detail_points, afis_agreement_bar, afis_agreement_needed, "
    "afis_resemblance_bar, afis_resemblance_days FROM config.settings"
  ),
  "punches": "SELECT id, employee_id, kind, at, instance_id, automatic, received_at, db_login FROM punches",
  "punch_corrections": "SELECT id, punch_id, action, new_at, new_kind, note, recorded_at FROM punch_corrections",
  "fingerprints": "SELECT id, employee_id, finger, template, registered_at, instance_id, db_login FROM fingerprints",
  # Only the active version is mirrored; a swap notifies both rows, and the one now inactive drops out of the by-id fetch.
  "afis_prints": "SELECT id, fingerprint_id, templates, source, active, built_at, instance_id FROM afis_prints WHERE active",
  "afis_scan_templates": "SELECT id, fingerprint_id, employee_id, at, template FROM afis_scan_templates",
}
# Every employee's punches before the window with no clock-out at or after them: an open shift's tail, however old, so a
# shift begun at another clock while this one was offline across Monday 00:00 still offers a clock-out (§6.6 step 3).
_OPEN_TAILS: Final = (
  _SELECT["punches"] + " p WHERE at < %(since)s AND NOT EXISTS (SELECT 1 FROM punches o WHERE o.employee_id = p.employee_id "
  "AND o.kind = 'clock_out' AND o.at >= p.at AND o.at < %(since)s)"
)
# The small tables a notification updates row by row; business hours and settings are re-fetched whole.
_ROW_MIRRORED: Final[dict[MirrorTable, type[TimeclockModel]]] = {"employees": Employee, "groups": Group, "rules": RuleRow}
_CHANGE_NAME: Final[dict[str, ChangeTable]] = {
  "employees": "employees",
  "groups": "groups",
  "rules": "rules",
  "fingerprints": "fingerprints",
  "afis_prints": "fingerprints",  # the gallery rebuilds on a print change, and the SourceAFIS side rides on it
  "afis_scan_templates": "afis_scan_templates",
  "punches": "punches",
  "punch_corrections": "punch_corrections",
  "config.business_hours": "business_hours",
  "config.settings": "settings",
}

# Never name db_login, received_at or automatic: the clocks' column grants refuse them. An employee's insert has no ON
# CONFLICT: a taken number or username is a refusal (§6.6), and a lost acknowledgement is settled at catch-up instead.
_INSERT_EMPLOYEE: Final = (
  "INSERT INTO employees (id, first_name, middle_name, last_name, pin_username, pin_hash, role, group_id, phone, email) "
  "VALUES (%(id)s, %(first_name)s, %(middle_name)s, %(last_name)s, %(pin_username)s, %(pin_hash)s, %(role)s::employee_role, %(group_id)s, %(phone)s, %(email)s)"
)
_INSERT_PUNCH: Final = (
  "INSERT INTO punches (id, employee_id, kind, at, instance_id) "
  "VALUES (%(id)s, %(employee_id)s, %(kind)s::punch_kind, %(at)s, %(instance_id)s) ON CONFLICT (id) DO NOTHING"
)
_INSERT_BYPASS: Final = (
  "INSERT INTO fingerprint_bypasses (id, punch_id, employee_id, manager_id, reason, pin_only, at, instance_id) "
  "VALUES (%(id)s, %(punch_id)s, %(employee_id)s, %(manager_id)s, %(reason)s::bypass_reason, %(pin_only)s, %(at)s, "
  "%(instance_id)s) ON CONFLICT (id) DO NOTHING"
)
_BYPASS_COLUMNS: Final[set[str]] = {"id", "punch_id", "employee_id", "manager_id", "pin_only", "at", "instance_id"}
_INSERT_FINGERPRINT: Final = (
  "INSERT INTO fingerprints (id, employee_id, finger, template, registered_at, instance_id) "
  "VALUES (%(id)s, %(employee_id)s, %(finger)s, %(template)s, %(registered_at)s, %(instance_id)s) ON CONFLICT (id) DO NOTHING"
)
_INSERT_AFIS_PRINT: Final = (
  "INSERT INTO afis_prints (id, fingerprint_id, templates, source, active, built_at, instance_id) "
  "VALUES (%(id)s, %(fingerprint_id)s, %(templates)s, %(source)s::afis_print_source, %(active)s, %(built_at)s, %(instance_id)s) "
  "ON CONFLICT (id) DO NOTHING"
)
_INSERT_AFIS_PRINT_IMAGE: Final = (
  "INSERT INTO afis_print_images (afis_print_id, position, image, width, height, scan_id) "
  "VALUES (%(afis_print_id)s, %(position)s, %(image)s, %(width)s, %(height)s, %(scan_id)s) ON CONFLICT DO NOTHING"
)
_DELETE_FINGERPRINT: Final = "DELETE FROM fingerprints WHERE id = %(id)s"  # zero rows (already gone) is fine
_INSERT_FINGERPRINT_CHANGE: Final = (
  "INSERT INTO fingerprint_changes (id, employee_id, finger, action, approved_by, pin_only, at, instance_id) "
  "VALUES (%(id)s, %(employee_id)s, %(finger)s, %(action)s, %(approved_by)s, %(pin_only)s, %(at)s, %(instance_id)s) "
  "ON CONFLICT (id) DO NOTHING"
)
# Every column the clock role may insert; `scores` and `afis_scores` go in as jsonb.
_INSERT_SCAN: Final = (
  "INSERT INTO fingerprint_scans (id, at, instance_id, result, best_fingerprint_id, best_employee_id, best_finger, "
  "best_score, other_fingerprint_id, other_employee_id, other_finger, other_score, scores, margin, outcome, punch_id, "
  "retry_message, probe, image, image_width, image_height, old_result, afis_best_fingerprint_id, afis_best_employee_id, "
  "afis_best_finger, afis_best_score, afis_other_fingerprint_id, afis_other_employee_id, afis_other_finger, "
  "afis_other_score, afis_scores, afis_result, afis_ms, matcher_setting, decided_by) "
  "VALUES (%(id)s, %(at)s, %(instance_id)s, %(result)s::scan_result, %(best_fingerprint_id)s, %(best_employee_id)s, "
  "%(best_finger)s::finger, %(best_score)s, %(other_fingerprint_id)s, %(other_employee_id)s, %(other_finger)s::finger, "
  "%(other_score)s, %(scores)s, %(margin)s, %(outcome)s::scan_outcome, %(punch_id)s, %(retry_message)s, %(probe)s, "
  "%(image)s, %(image_width)s, %(image_height)s, %(old_result)s::scan_result, %(afis_best_fingerprint_id)s, "
  "%(afis_best_employee_id)s, %(afis_best_finger)s::finger, %(afis_best_score)s, %(afis_other_fingerprint_id)s, "
  "%(afis_other_employee_id)s, %(afis_other_finger)s::finger, %(afis_other_score)s, %(afis_scores)s, "
  "%(afis_result)s::scan_result, %(afis_ms)s, %(matcher_setting)s::fingerprint_matcher, %(decided_by)s::matcher_name) "
  "ON CONFLICT (id) DO NOTHING"
)
_SCAN_COLUMNS: Final[set[str]] = {
  "id", "at", "instance_id", "best_fingerprint_id", "best_employee_id", "best_score", "other_fingerprint_id",
  "other_employee_id", "other_score", "margin", "punch_id", "retry_message", "image_width", "image_height",
  "afis_best_fingerprint_id", "afis_best_employee_id", "afis_best_score", "afis_other_fingerprint_id",
  "afis_other_employee_id", "afis_other_score", "afis_ms",
}  # fmt: skip

_BACKOFF_START, _BACKOFF_MAX = 1.0, 60.0
_SCAN_BATCH = 50
_PING_AFTER_SECS = 30.0
_LAST_CONTACT_KEY: Final = "last_contact"


@dataclass(frozen=True)
class DbStatus:
  """The idle screen's database indicator (§6.4)."""

  connected: bool
  last_contact: datetime | None
  """The last successful exchange with the database."""


class DatabaseSync:
  """Keeps the local store in step with PostgreSQL and pushes local records, forever."""

  def __init__(
    self,
    clock: Clock,
    store: LocalStore,
    conninfo: str,
    *,
    alert: Callable[[str, str], None],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
  ) -> None:
    """Create the sync; `run` starts it.

    Args:
      clock: Told which tables changed after every catch-up and notification.
      store: The local store it mirrors into and pushes from.
      conninfo: libpq connection string for the backend's relay, with its keepalives (`ClockSettings.conninfo`).
      alert: Sends an alert (reason, details) without waiting; told once about each record the database refuses.
      now: The wall clock, injectable for tests.
    """
    self._clock = clock
    self._alert = alert
    self._refused: set[UUID | int] = set()  # records already alerted
    self._scan_refused = False  # a refused scan already alerted this run
    self._store = store
    self._conninfo = conninfo
    self._now = now
    saved = store.get_meta(_LAST_CONTACT_KEY)  # one small read at startup, before the loop has work
    self._status = DbStatus(connected=False, last_contact=None if saved is None else datetime.fromisoformat(saved))
    self._listeners: list[Callable[[DbStatus], None]] = []
    self._wake = asyncio.Event()
    self._since: datetime | None = None
    self._last_exchange = 0.0

  @property
  def status(self) -> DbStatus:
    """Whether the database is reachable now, and when it last answered."""
    return self._status

  def add_status_listener(self, cb: Callable[[DbStatus], None]) -> None:
    """Call `cb` with the new status whenever `connected` flips."""
    self._listeners.append(cb)

  def wake(self) -> None:
    """A local record is waiting: push it soon."""
    self._wake.set()

  def _set_connected(self, *, connected: bool) -> None:
    if connected == self._status.connected:
      return
    self._status = DbStatus(connected=connected, last_contact=self._status.last_contact)
    for cb in self._listeners:
      cb(self._status)

  async def _contacted(self) -> None:
    now = self._now()
    self._last_exchange = time.monotonic()
    self._status = DbStatus(connected=self._status.connected, last_contact=now)
    await asyncio.to_thread(self._store.set_meta, _LAST_CONTACT_KEY, now.isoformat())

  async def run(self) -> None:
    """Connect, catch up, push and listen; on any database or network error, back off and start over."""
    backoff = _BACKOFF_START
    while True:
      try:
        async with await psycopg.AsyncConnection[DictRow].connect(self._conninfo, autocommit=True, row_factory=dict_row) as conn:
          await self._session(conn)
      except (psycopg.Error, OSError, TimeoutError) as e:
        if self._status.connected:
          logger.warning("database connection lost: %s", e)
          backoff = _BACKOFF_START  # a drop after a working session retries from the start
        else:
          logger.debug("database connect failed: %s", e)
      self._set_connected(connected=False)
      await asyncio.sleep(backoff)
      backoff = min(backoff * 2, _BACKOFF_MAX)

  async def _session(self, conn: AsyncConnection[DictRow]) -> None:
    await conn.execute(f"LISTEN {NOTIFY_CHANNEL}")
    await self._catch_up(conn)
    self._set_connected(connected=True)
    await self._contacted()
    self._wake.clear()
    await self._push(conn)
    while True:
      # No query may run while the generator is open, so collect first and apply afterwards.
      pending = [n.payload async for n in conn.notifies(timeout=1.0, stop_after=50)]
      for payload in pending:
        await self._apply(conn, payload)
      if pending:
        await self._contacted()
      if self._wake.is_set():
        self._wake.clear()
        await self._push(conn)
        await self._contacted()
      if time.monotonic() - self._last_exchange >= _PING_AFTER_SECS:
        await conn.execute("SELECT 1")
        await self._contacted()

  async def _fetch[M: TimeclockModel](
    self, conn: AsyncConnection[DictRow], model: type[M], query: LiteralString, **params: object
  ) -> list[M]:
    cur = await conn.execute(query, params or None)
    return [model.model_validate(row) for row in await cur.fetchall()]

  async def _catch_up(self, conn: AsyncConnection[DictRow]) -> None:
    """Fetch the local window and every small table, then replace the local copies (§6.6 step 3)."""
    since = await self._clock.catch_up_since()
    punches = await self._fetch(conn, Punch, _SELECT["punches"] + " WHERE at >= %(since)s", since=since)
    open_tails = await self._fetch(conn, Punch, _OPEN_TAILS, since=since)
    corrections = await self._fetch(
      conn,
      PunchCorrection,
      _SELECT["punch_corrections"] + " WHERE punch_id IN (SELECT id FROM punches WHERE at >= %(since)s) OR punch_id = ANY(%(tails)s)",
      since=since,
      tails=[t.id for t in open_tails],
    )
    small: dict[MirrorTable, list[TimeclockModel]] = {
      table: await self._fetch(conn, model, _SELECT[table]) for table, model in _ROW_MIRRORED.items()
    }
    hours = await self._fetch(conn, BusinessHours, _SELECT["config.business_hours"])
    fingerprints = await self._fetch(conn, Fingerprint, _SELECT["fingerprints"])
    afis_prints = await self._fetch(conn, AfisPrint, _SELECT["afis_prints"])
    scan_templates = await self._fetch(conn, AfisScanTemplate, _SELECT["afis_scan_templates"])
    settings = await self._fetch(conn, Settings, _SELECT["config.settings"])

    def store_all() -> None:
      # The tails are only upserted: outside the window, so never deleted here. Once stored they're open shifts the
      # clock holds, so the next catch_up_since reaches back to them and owner deletes land then.
      self._store.replace_db_punches([*open_tails, *punches], since=since)
      self._store.replace_corrections(corrections)
      for table, rows in small.items():
        if table == "employees":
          self._store.replace_employees(cast("list[Employee]", rows))  # also settles pending employees it now holds
        else:
          self._store.replace_table(table, rows)
      self._store.replace_table("business_hours", hours)
      self._store.replace_db_fingerprints(fingerprints)
      self._store.replace_db_afis_prints(afis_prints)
      self._store.replace_afis_scan_templates(scan_templates)
      self._store.set_settings(settings[0] if settings else Settings())

    await asyncio.to_thread(store_all)
    self._since = since
    self._clock.notify_changed(_CHANGE_NAME.values())

  def _refused_record(self, kind: str, record_id: UUID | int, summary: str, e: psycopg.Error) -> None:
    # One alert per record: it stays unsynced and is retried on every push, so the owner can correct it at the clock. For
    # a punch that means a mistaken delete or a bug (an employee is only ever disabled); for an employee added here, a
    # number or username the database already has.
    logger.warning("the database refused %s %s: %s", kind, record_id, e)
    if record_id not in self._refused:
      self._refused.add(record_id)
      self._alert(f"Database refused a {kind}", f"{kind} {record_id} ({summary}) stays on this clock and is retried: {e}")

  async def _push_employees(self, conn: AsyncConnection[DictRow]) -> None:
    """Push the employees added here; split out of `_push` for C901."""
    accepted = False
    for e in await asyncio.to_thread(self._store.pending_employees):
      try:
        await conn.execute(
          _INSERT_EMPLOYEE,
          {
            **e.model_dump(include={"id", "first_name", "middle_name", "last_name", "pin_username", "group_id", "phone", "email"}),
            "role": e.role.value,
            "pin_hash": e.pin_hash.get_secret_value(),
          },
        )
      except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as err:
        self._refused_record("employee", e.id, f"{e.display_name}, username {e.pin_username}", err)
        continue
      await asyncio.to_thread(self._store.accept_employee, e)
      accepted = True
    if accepted:
      self._clock.notify_changed({"employees"})

  async def _push_fingerprints(self, conn: AsyncConnection[DictRow]) -> None:
    """Push removals, then prints, then their SourceAFIS versions, then the change log; split out of `_push` for C901.

    Removals go first, so a finger removed and registered again while offline frees its one-per-finger slot before the
    new print lands. A re-register deletes the old print in the new one's transaction, for the same reason.
    """
    for fid in await asyncio.to_thread(self._store.pending_removals):
      await conn.execute(_DELETE_FINGERPRINT, {"id": fid})
      await asyncio.to_thread(self._store.mark_removal_synced, fid)
    for f, replaces in await asyncio.to_thread(self._store.unsynced_fingerprints):
      try:
        async with conn.transaction():
          if replaces is not None:
            await conn.execute(_DELETE_FINGERPRINT, {"id": replaces})
          await conn.execute(
            _INSERT_FINGERPRINT,
            {
              "id": f.id,
              "employee_id": f.employee_id,
              "finger": f.finger.value,
              "template": f.template.get_secret_value(),
              "registered_at": f.registered_at,
              "instance_id": f.instance_id,
            },
          )
      except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as e:
        self._refused_record("fingerprint", f.id, f"employee {f.employee_id}, {f.finger.value}", e)
        continue
      await asyncio.to_thread(self._store.mark_fingerprint_synced, f.id)
    await self._push_afis_prints(conn)
    for c in await asyncio.to_thread(self._store.unsynced_fingerprint_changes):
      try:
        await conn.execute(
          _INSERT_FINGERPRINT_CHANGE,
          {
            **c.model_dump(include={"id", "employee_id", "approved_by", "pin_only", "at", "instance_id"}),
            "finger": c.finger.value,
            "action": c.action.value,
          },
        )
      except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as e:
        self._refused_record("fingerprint change", c.id, f"employee {c.employee_id}, {c.action.value} {c.finger.value}", e)
        continue
      await asyncio.to_thread(self._store.mark_fingerprint_change_synced, c.id)

  async def _push_afis_prints(self, conn: AsyncConnection[DictRow]) -> None:
    """Push the SourceAFIS versions built here, each with its images in one transaction; split out for C901."""
    # Read after the prints are pushed, so a registration's version goes up in the same pass as its print.
    for v in await asyncio.to_thread(self._store.unsynced_afis_prints):
      try:
        async with conn.transaction():
          await conn.execute(
            _INSERT_AFIS_PRINT,
            {
              **v.model_dump(include={"id", "fingerprint_id", "active", "built_at", "instance_id"}),
              "templates": [t.get_secret_value() for t in v.templates],
              "source": v.source.value,
            },
          )
          for image in await asyncio.to_thread(self._store.afis_print_images, v.id):
            await conn.execute(
              _INSERT_AFIS_PRINT_IMAGE,
              {
                **image.model_dump(include={"afis_print_id", "position", "width", "height", "scan_id"}),
                "image": image.image.get_secret_value(),
              },
            )
      except psycopg.errors.ForeignKeyViolation as e:
        # The print was deleted in the database while this version waited: nothing to attach it to, so drop it, once.
        logger.warning("dropping SourceAFIS version %s: its fingerprint %s is gone from the database", v.id, v.fingerprint_id)
        self._alert(
          "SourceAFIS print dropped",
          f"Fingerprint {v.fingerprint_id} was deleted in the database, so this clock dropped its SourceAFIS version {v.id}: {e}",
        )
        await asyncio.to_thread(self._store.delete_afis_print, v.id)
        self._clock.notify_changed({"fingerprints"})
        continue
      except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as e:
        self._refused_record("SourceAFIS print", v.id, f"fingerprint {v.fingerprint_id}", e)
        continue
      await asyncio.to_thread(self._store.mark_afis_print_synced, v.id)

  async def _push(self, conn: AsyncConnection[DictRow]) -> None:
    """Push unsynced records (§6.6 step 4, R38): employees, punches, then fingerprints, then PIN logins that punched nothing.

    Punches go oldest first, one transaction each with its bypass. A record the database refuses doesn't hold back the
    ones after it: it's alerted, kept unsynced and retried next push; a refused scan is dropped. The store holds back a
    pending employee's records, so those of one accepted here go in this same push.
    """
    await self._push_employees(conn)
    for punch, bypass in await asyncio.to_thread(self._store.unsynced_punches):
      try:
        async with conn.transaction():
          await conn.execute(
            _INSERT_PUNCH,
            {
              "id": punch.id,
              "employee_id": punch.employee_id,
              "kind": punch.kind.value,
              "at": punch.at,
              "instance_id": punch.instance_id,
            },
          )
          if bypass is not None:
            await conn.execute(_INSERT_BYPASS, {**bypass.model_dump(include=_BYPASS_COLUMNS), "reason": bypass.reason.value})
      except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as e:
        self._refused_record("punch", punch.id, f"employee {punch.employee_id}, {punch.kind.value} at {punch.at}", e)
        continue
      await asyncio.to_thread(self._store.mark_punch_synced, punch.id)
    await self._push_fingerprints(conn)
    for b in await asyncio.to_thread(self._store.unsynced_bypasses):
      try:
        await conn.execute(_INSERT_BYPASS, {**b.model_dump(include=_BYPASS_COLUMNS), "reason": b.reason.value})
      except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as err:
        self._refused_record("fingerprint bypass", b.id, f"employee {b.employee_id}, {b.reason.value} at {b.at}", err)
        continue
      await asyncio.to_thread(self._store.mark_bypass_synced, b.id)
    # Last: scan rows have no foreign keys, so none waits on another record, and a backlog can't delay a punch.
    scans = await asyncio.to_thread(self._store.unsynced_scans, _SCAN_BATCH, self._now())
    for scan in scans:
      try:
        await conn.execute(
          _INSERT_SCAN,
          {
            **scan.model_dump(include=_SCAN_COLUMNS),
            "result": scan.result.value,
            "outcome": scan.outcome and scan.outcome.value,
            "best_finger": scan.best_finger and scan.best_finger.value,
            "other_finger": scan.other_finger and scan.other_finger.value,
            "scores": Jsonb({str(print_id): score for print_id, score in scan.scores.items()}),
            "old_result": scan.old_result and scan.old_result.value,
            "afis_best_finger": scan.afis_best_finger and scan.afis_best_finger.value,
            "afis_other_finger": scan.afis_other_finger and scan.afis_other_finger.value,
            "afis_scores": Jsonb({str(print_id): score for print_id, score in scan.afis_scores.items()}),
            "afis_result": scan.afis_result and scan.afis_result.value,
            "matcher_setting": scan.matcher_setting and scan.matcher_setting.value,
            "decided_by": scan.decided_by and scan.decided_by.value,
            "probe": None if scan.probe is None else scan.probe.get_secret_value(),
            "image": None if scan.image is None else scan.image.get_secret_value(),
          },
        )
      except (psycopg.errors.IntegrityError, psycopg.errors.DataError) as err:
        # Dropped, not kept (owner, 2026-11-04): unsynced scans go oldest first, so a kept batch of refused ones would hold
        # back every later scan. One alert per run, as a version mismatch refuses them all.
        logger.warning("the database refused fingerprint scan %s (%s at %s); dropped: %s", scan.id, scan.result.value, scan.at, err)
        if not self._scan_refused:
          self._scan_refused = True
          self._alert("Database refused a fingerprint scan", f"Refused scans are dropped from this clock's scan log: {err}")
      await asyncio.to_thread(self._store.delete_scan, scan.id)
    # A full batch means more may wait; the loop pushes again between notifications and punches.
    if len(scans) == _SCAN_BATCH:
      self._wake.set()

  async def _apply(self, conn: AsyncConnection[DictRow], payload: str) -> None:
    """Apply one notification (§4.4): re-read what it names and mirror it; a row that's gone is deleted locally."""
    n = Notification.model_validate_json(payload)
    change = _CHANGE_NAME.get(n.table)
    if change is None:
      return  # a newer migration's table; this clock doesn't mirror it
    if n.table == "config.business_hours":
      hours = await self._fetch(conn, BusinessHours, _SELECT[n.table])
      await asyncio.to_thread(self._store.replace_table, "business_hours", hours)
    elif n.table == "config.settings":
      settings = await self._fetch(conn, Settings, _SELECT[n.table])
      await asyncio.to_thread(self._store.set_settings, settings[0] if settings else Settings())
    elif not await self._apply_row(conn, n.table, n.id):
      return
    self._clock.notify_changed({change})

  async def _apply_row(self, conn: AsyncConnection[DictRow], table: str, row_id: str) -> bool:  # noqa: C901, PLR0912  # one branch per mirrored table
    """Mirror or delete the one row a notification names; False if it's ignored. Split out of `_apply` for C901."""
    by_id = _SELECT[table] + " WHERE id = %(id)s"  # afis_prints builds its own: its SELECT already has a WHERE
    if table in _ROW_MIRRORED:
      rows = await self._fetch(conn, _ROW_MIRRORED[table], by_id, id=int(row_id))
      await asyncio.to_thread(lambda: self._store.upsert(table, rows[0]) if rows else self._store.delete(table, int(row_id)))
    elif table == "punches":
      punches = await self._fetch(conn, Punch, by_id, id=UUID(row_id))
      if not punches:
        await asyncio.to_thread(self._store.delete_punch, UUID(row_id))
        return True
      punch = punches[0]
      stored = any(p.id == punch.id for p in await asyncio.to_thread(self._store.punches, punch.employee_id))
      if self._since is not None and punch.at < self._since and not stored:
        return False  # older than the window and not held here: it touches no open shift the clock knows (§6.6)
      await asyncio.to_thread(self._store.upsert_db_punch, punch)
    elif table == "punch_corrections":
      corrections = await self._fetch(conn, PunchCorrection, by_id, id=UUID(row_id))
      if corrections:
        await asyncio.to_thread(self._store.upsert_correction, corrections[0])
      else:
        await asyncio.to_thread(self._store.delete_correction, UUID(row_id))
    elif table == "afis_prints":
      versions = await self._fetch(conn, AfisPrint, _SELECT[table] + " AND id = %(id)s", id=UUID(row_id))
      if versions:
        await asyncio.to_thread(self._store.upsert_db_afis_print, versions[0])
      else:
        await asyncio.to_thread(self._store.delete_afis_print, UUID(row_id))
    elif table == "afis_scan_templates":
      scans = await self._fetch(conn, AfisScanTemplate, by_id, id=UUID(row_id))
      if scans:
        await asyncio.to_thread(self._store.upsert_afis_scan_template, scans[0])
      else:
        await asyncio.to_thread(self._store.delete_afis_scan_template, UUID(row_id))
    else:  # fingerprints
      fingerprints = await self._fetch(conn, Fingerprint, by_id, id=UUID(row_id))
      if fingerprints:
        await asyncio.to_thread(self._store.upsert_db_fingerprint, fingerprints[0])
      else:
        await asyncio.to_thread(self._store.delete_fingerprint, UUID(row_id))
    return True
