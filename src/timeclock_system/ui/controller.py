"""The kiosk's screen state machine and reader schedule (spec §6.3, §6.4; R23, R40.2, R45).

The page only renders `screen`; every input and scanner event comes through one entry point here, under one lock.
"""

# Standard library imports
import asyncio
import contextlib
import logging
import re
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, Protocol

# Third party imports
from aeth_ext.errors import alert
from pydantic import SecretStr
from timeclock_schema.enums import BypassReason, EmployeeRole, Finger, PunchKind, ScanOutcome, ScanResult
from timeclock_schema.models import EMAIL_PATTERN
from timeclock_schema.print_rules import PRESSES, Done, NextPress, Session, TooSimilar
from timeclock_schema.shifts import EmployeeState

# First party imports
from timeclock_system.app_status import read_banner, read_host_update, write_scan
from timeclock_system.clock import (
  Approval,
  EmployeeBlockFull,
  MenuInfo,
  NewEmployee,
  OverrideGrant,
  PunchRefused,
  check_new_pin,
  normalize_phone,
)
from timeclock_system.hours import is_open
from timeclock_system.scanner import (
  AfisAnswered,
  Captured,
  EnrollFailed,
  FingerStatus,
  Matched,
  Merged,
  NoMatch,
  Pressed,
  PressRetry,
  ReaderMode,
  ReaderPaused,
  RegisterGallery,
  Retry,
)
from timeclock_system.ui import text

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
  from pathlib import Path
  from uuid import UUID
  from zoneinfo import ZoneInfo

  # Third party imports
  from timeclock_schema.models import Employee
  from timeclock_schema.print_rules import OtherPrint, Press, Verdict

  # First party imports
  from timeclock_system.app_status import HostUpdate
  from timeclock_system.clock import Clock, HoursSummary
  from timeclock_system.matching import PressData
  from timeclock_system.scanner import ScannerEvent

RESCAN_AFTER_SECS = 30  # R45.2
IDLE_CLOSE_SECS = 120  # R45.4, for every non-idle screen
CONFIRM_SECS = 5
HOST_DOWNLOADED_SHOW_SECS = 5  # how long a scheduled host update's "downloaded" toast stays
MESSAGE_SECS = 3  # also how long a success or unrecognized reader message lingers
ADVICE_SECS = 15  # "Fingerprint saved" with a re-register advice under it: long enough to read the advice
FAILED_MIN_SECS = 1.0  # the failed read's red never shows shorter
IDLE_ERROR_SECS = 15  # an error message on the idle screen: the reader's, or why a registration saved nothing
WAKE_SECS = 30  # R40.2
DOUBLE_TAP_SECS = 0.5  # two taps this close end a confirmation early
_MAX_DIGITS = 12
_ADDABLE_ROLES = (EmployeeRole.EMPLOYEE, EmployeeRole.MANAGER)  # never admin (§2)
# The state a punch leaves the employee in: the after-punch screen's bar.
_STATE_AFTER: Final[Mapping[PunchKind, EmployeeState]] = MappingProxyType(
  {
    PunchKind.CLOCK_IN: EmployeeState.WORKING,
    PunchKind.CLOCK_OUT: EmployeeState.OFF,
    PunchKind.BREAK_START: EmployeeState.ON_BREAK,
    PunchKind.BREAK_END: EmployeeState.WORKING,
    PunchKind.LUNCH_START: EmployeeState.AT_LUNCH,
    PunchKind.LUNCH_END: EmployeeState.WORKING,
  }
)
LOGGER = logging.getLogger(__name__)


class ReaderIndicator(StrEnum):
  """The reader line's icon and status, on every screen; live from the reader, never on a timer but the red's floor."""

  READY = "ready"  # waiting for a finger: yellow, "Ready"
  SCANNING = "scanning"  # finger down, being read: blue, "Keep your finger down"
  LIFT = "lift"  # image taken, finger still down, no result yet: blue, "Lift your finger"
  PROCESSING = "processing"  # a login's finger lifted before its result: blue, "Processing…"
  READ = "read"  # read succeeded, finger still down: green, "Lift your finger"
  UNRECOGNIZED = "unrecognized"  # login read, matched nobody, finger still down: orange, "Lift your finger"
  FAILED = "failed"  # read failed: red, "Couldn't read that, try again"
  PAUSED = "paused"  # paused itself (too hot), which the patched reader shouldn't do: red, "Reader paused"
  BUSY = "busy"  # not taking scans (the gap after a scan): dim, no text
  ASLEEP = "asleep"  # closed after hours until a tap: dim, "Tap to wake the reader"


@dataclass(frozen=True)
class _OpenScan:
  """A matched scan not yet settled in the log, with the employee it matched and the type of screen it last left up."""

  scan_id: UUID
  employee_id: int
  screen: type[Screen]


@dataclass(frozen=True)
class ReaderMessage:
  """What lingers on the reader line after the live status moves on (QoL design §4)."""

  text: str
  tone: Literal["error", "success", "unrecognized"]
  at: float  # monotonic time it was raised


@dataclass(frozen=True)
class Idle:
  """The idle screen, optionally with a message that clears at `until`, and a re-register advice under it."""

  message: str | None = None
  until: float | None = None
  advice: str | None = None


@dataclass(frozen=True)
class Menu:
  """An employee's punch menu; `auth` is the override grant it was opened with, None for a fingerprint."""

  info: MenuInfo
  auth: OverrideGrant | None
  opened_at: float
  touched_at: float
  notice: str | None = None


@dataclass(frozen=True)
class Rescan:
  """A punch tapped more than 30 s after the scan, waiting for the same employee's finger (R45.2).

  `pin_ok`: an admin or exempt employee may answer with their PIN instead (§6.4), and needs no override.
  """

  employee_id: int
  kind: PunchKind
  auth: OverrideGrant | None
  touched_at: float
  message: str | None = None
  pin_ok: bool = False


@dataclass(frozen=True)
class Confirmation:
  """A recorded punch, shown until `until`: the state it left them in, its sentence, their name, hours and rule warnings."""

  text: str  # text.CONFIRMATIONS
  name: str
  state: EmployeeState
  hours: HoursSummary
  warnings: tuple[str, ...]
  until: float


@dataclass(frozen=True)
class OverrideRequest:
  """What a manager override is for: an employee, the reason, and a punch to record at once, if any."""

  employee_id: int
  reason: BypassReason
  pending_kind: PunchKind | None


@dataclass(frozen=True)
class PinRecheck:
  """An admin's or exempt employee's own PIN again: the Admin button's reconfirm (`kind` None) or a 30 s rescan's punch."""

  employee_id: int
  kind: PunchKind | None


type FingerAction = Literal["add", "replace", "remove"]


@dataclass(frozen=True)
class FingerprintLogin:
  """The Fingerprints flow's PIN login, which names whose prints these are; not recorded as a PIN login."""


@dataclass(frozen=True)
class FingerChange:
  """One fingerprint change for an admin to approve; the purpose of an approval by PIN, too."""

  employee_id: int
  name: str
  action: FingerAction
  finger: Finger | None  # None for an add, approved before its finger is picked (owner, 2026-10-29)
  fingerprint_id: UUID | None  # the print replaced or removed


@dataclass(frozen=True)
class PinEntry:
  """The number pad: a PIN login, a manager's PIN for an override, a PIN recheck, or the Fingerprints flow's."""

  field: Literal["username", "password"]
  username: str  # typed first; not secret
  pin: SecretStr  # typed second; a SecretStr until bcrypt checks it, so no repr, log or alert shows it
  purpose: OverrideRequest | PinRecheck | FingerprintLogin | FingerChange | SimilarReview | ForceSave | None
  touched_at: float
  error: str | None = None


@dataclass(frozen=True)
class PinScan:
  """After a PIN login, waiting for that employee's finger (R23.3)."""

  employee_id: int
  touched_at: float
  message: str | None = None


@dataclass(frozen=True)
class RegisterPrompt:
  """After a PIN login with no print: register one, or ask a manager (R23.2)."""

  employee_id: int
  touched_at: float


@dataclass(frozen=True)
class Registering:
  """A registration in progress: `kept` presses kept and `replaced` dropped so far, and `advice` for the press last dropped.

  `captured` counts every press as it's made; its results arrive later, and are out while it's ahead of the presses
  judged (`results_out`).

  `added` in the add-employee flow's optional step, `change` for an approved gear-menu change; `admin_id` is the admin
  present in either (None: the employee registers alone). `session` judges the presses from `RegisterGallery` on;
  `verdict` holds the passing set while its merge runs.
  """

  employee_id: int
  touched_at: float
  finger: Finger
  added: Employee | None = None
  change: FingerChange | None = None
  approval: Approval | None = None
  admin_id: int | None = None
  session: Session[PressData] | None = None
  kept: int = 0
  replaced: int = 0
  advice: str | None = None
  verdict: Done | None = None
  captured: int = 0

  @property
  def results_out(self) -> bool:
    """Some press made isn't judged yet."""
    return self.captured > self.kept + self.replaced


@dataclass(frozen=True)
class TooSimilarReview:
  """Case C with an admin present: the finger resembles `name`'s print, and the admin allows it or rejects it.

  The kept presses merge while the admin decides: `template` arrives with `Merged`, and an Allow before then (`allowed`)
  saves on its arrival, with `approval` recorded.
  """

  registering: Registering
  verdict: TooSimilar
  name: str  # the resembled print's owner
  approval: Approval
  touched_at: float
  template: bytes | None = field(default=None, repr=False)  # R15
  allowed: bool = False


@dataclass(frozen=True)
class TooSimilarBlocked:
  """Case C with the employee alone: another finger, or an admin's check. Never names whose print it resembles."""

  registering: Registering
  verdict: TooSimilar
  touched_at: float


@dataclass(frozen=True)
class SimilarReview:
  """An admin's check of a too-similar finger, asked for by the employee registering alone; an approval's purpose."""

  registering: Registering
  verdict: TooSimilar

  @property
  def resembled(self) -> frozenset[UUID]:
    """Every print the finger resembles, which the registrant's own finger may be identified as; none approves it."""
    v = self.verdict
    return frozenset(p.print_id for p in (v.other, *v.also_similar, *v.flagged))


@dataclass(frozen=True)
class ForceSave:
  """An admin's save of a registration's `chosen` best presses past every check; an approval's purpose, always asked.

  `resembled`: as `SimilarReview.resembled`, for every press made. The presses merge while the admin approves, so the
  approval saves at once; `template` arrives with `Merged`, left out of equality so its arrival doesn't redraw the page.
  """

  registering: Registering
  chosen: tuple[Press[PressData], ...]
  resembled: frozenset[UUID]
  template: bytes | None = field(default=None, repr=False, compare=False)  # R15


@dataclass(frozen=True)
class OverridePrompt:
  """Waiting for a manager's finger or PIN (R23.5)."""

  request: OverrideRequest
  touched_at: float
  message: str | None = None


@dataclass(frozen=True)
class AdminReconfirm:
  """The Admin button was tapped: waiting for that admin's own finger or PIN before the admin menu (§6.4)."""

  employee_id: int
  touched_at: float
  message: str | None = None


@dataclass(frozen=True)
class AdminMenu:
  """The admin menu; more items (per-clock settings) slot in beside "Add employee" later."""

  admin_id: int
  touched_at: float
  message: str | None = None


type DetailsField = Literal["first_name", "middle_name", "last_name", "phone", "email", "role", "group_id"]


@dataclass(frozen=True)
class AddEmployeeDetails:
  """The add-employee form (§6.4 step 1).

  The typed values and `touched_at` are left out of equality: the page edits them as the admin types, and the page redraws
  only when the screen compares unequal, so typing never redraws the form (which would drop the input's focus). Errors
  do redraw it, with the values kept here.
  """

  admin_id: int
  groups: tuple[tuple[int, str], ...]
  touched_at: float = field(compare=False)
  first_name: str = field(default="", compare=False)
  middle_name: str = field(default="", compare=False)
  last_name: str = field(default="", compare=False)
  phone: str = field(default="", compare=False)
  email: str = field(default="", compare=False)
  role: str = field(default=EmployeeRole.EMPLOYEE.value, compare=False)
  group_id: int = field(default=1, compare=False)
  errors: tuple[tuple[DetailsField, str], ...] = ()


@dataclass(frozen=True)
class NewPin:
  """The new employee's PIN, typed twice on the number pad (§6.4 step 2); nothing is saved until both match."""

  admin_id: int
  details: NewEmployee
  field: Literal["first", "second"]
  first: SecretStr
  pin: SecretStr
  touched_at: float
  error: str | None = None


@dataclass(frozen=True)
class NewFingerprint:
  """The new employee is saved; registering their print is optional and needs no override (§6.4 step 3)."""

  admin_id: int  # the admin adding them, who is present for the registration
  employee: Employee
  touched_at: float
  message: str | None = None


@dataclass(frozen=True)
class EmployeeAdded:
  """The add-employee flow's last screen: the name, the number and any re-register advice, until OK (§6.4 step 4)."""

  name: str
  number: int
  touched_at: float
  advice: str | None = None


@dataclass(frozen=True)
class GearMenu:
  """The gear's menu, from the idle screen or a punch menu; only Fingerprints for now."""

  touched_at: float


@dataclass(frozen=True)
class FingerprintActions:
  """The Fingerprints flow after its login: re-register, add or remove; `on_file` in `Finger` order."""

  employee_id: int
  name: str
  on_file: tuple[Finger, ...]
  touched_at: float
  message: str | None = None


@dataclass(frozen=True)
class FingerPick:
  """Choosing the finger: for a Fingerprints action, or (`action` None) a first registration; `added`, `admin_id` as in Registering.

  `approval` is the admin's for an add, which is approved before this screen; the pick then registers at once.
  """

  employee_id: int
  action: FingerAction | None
  choices: tuple[Finger, ...]
  touched_at: float
  added: Employee | None = None
  approval: Approval | None = None
  admin_id: int | None = None


@dataclass(frozen=True)
class ApprovalPrompt:
  """Waiting for an admin's finger or PIN to approve `change` (or a review, or a forced save), immediately before it runs."""

  change: FingerChange | SimilarReview | ForceSave
  touched_at: float
  message: str | None = None


type Screen = (
  Idle
  | Menu
  | Rescan
  | Confirmation
  | PinEntry
  | PinScan
  | RegisterPrompt
  | Registering
  | TooSimilarReview
  | TooSimilarBlocked
  | OverridePrompt
  | AdminReconfirm
  | AdminMenu
  | AddEmployeeDetails
  | NewPin
  | NewFingerprint
  | EmployeeAdded
  | GearMenu
  | FingerprintActions
  | FingerPick
  | ApprovalPrompt
)

# Where a finger does something: reader messages are raised and shown only here.
_FINGER_SCREENS = (Idle, Menu, Confirmation, PinScan, Rescan, OverridePrompt, AdminReconfirm, ApprovalPrompt, PinEntry, Registering)
# Arriving at a screen that asks for a finger clears a success or unrecognized message; others carry it.
_ASKING_SCREENS = (Idle, PinScan, Rescan, OverridePrompt, AdminReconfirm, ApprovalPrompt, Registering)


class ReaderPort(Protocol):
  """The part of the scanner the controller drives."""

  def set_mode(self, mode: ReaderMode) -> None:
    """Switch the reader's mode; never to REGISTER, which `register` enters."""

  def register(self, employee_id: int) -> None:
    """Enter REGISTER for `employee_id`; a new session unless already registering them."""

  def merge(self, presses: Sequence[bytes]) -> None:
    """Queue a merge of one-press templates; posts `Merged`, or `EnrollFailed` if it fails."""


class KioskController:
  """Owns the current screen and the reader's mode."""

  def __init__(
    self,
    clock: Clock,
    reader: ReaderPort,
    *,
    tz: ZoneInfo,
    monotonic: Callable[[], float] = time.monotonic,
    wall_now: Callable[[], datetime] = lambda: datetime.now(UTC),
    status_dir: Path | None = None,
  ) -> None:
    """Start on the idle screen and set the reader's first mode.

    Args:
      clock: The loaded domain service.
      reader: The scanner, driven through `set_mode`.
      tz: The business's zone, for business hours and displayed times.
      monotonic: Seconds for timeouts, injectable for tests.
      wall_now: The wall clock for business hours and the update files' age, injectable for tests.
      status_dir: Where the host leaves the update banner and the host update's download state; None shows none.
    """
    self._clock = clock
    self._reader = reader
    self._tz = tz
    self._mono = monotonic
    self._wall = wall_now
    self._screen: Screen = Idle()
    self._lock = asyncio.Lock()
    self._listeners: list[Callable[[], object]] = []
    self._wake_until = float("-inf")
    # The confirmation and time of its last tap, kept off the screen so the first tap of a double tap doesn't redraw it.
    self._confirmation_tap: tuple[Confirmation, float] | None = None
    # The reader's latest finger-status flags, as the scanner posted them.
    self._present = False
    self._waiting = False
    self._outcome: ReaderIndicator | None = None  # the press's READ or UNRECOGNIZED; cleared by a new press or the lift
    self._processing = False  # a login's image is taken and its result not in; registration shows its own (the title)
    self._failed_at: float | None = None  # the last failed read, until a new press or its red ends
    self._message: ReaderMessage | None = None
    self._open_scan: _OpenScan | None = None  # at most one; a new scan settles it first
    self._paused_until = float("-inf")
    self._mode: ReaderMode | None = None
    self._status_dir = status_dir
    self._app_updating = False
    self._host_update: HostUpdate | None = None
    self._sync_reader()
    # What the listeners last heard: a change only time makes (an expired message) is found against this.
    self._notified = self._snapshot()

  @property
  def screen(self) -> Screen:
    """What the page shows."""
    return self._screen

  @property
  def reader_awake(self) -> bool:
    """Whether the reader is open; the idle screen says "Tap to scan" when it isn't."""
    return self._mode is not ReaderMode.CLOSED

  @property
  def reader_indicator(self) -> ReaderIndicator:
    """What the reader line's icon and status show, in precedence order."""
    now = self._mono()
    if not self.reader_awake:
      return ReaderIndicator.ASLEEP
    if now < self._paused_until:
      return ReaderIndicator.PAUSED
    if self._failed_at is not None and (not self._waiting or now - self._failed_at < FAILED_MIN_SECS):
      return ReaderIndicator.FAILED
    if self._present:  # libfprint stops waiting once the image is taken, the finger still down
      return self._outcome or (ReaderIndicator.SCANNING if self._waiting else ReaderIndicator.LIFT)
    if self._processing:
      return ReaderIndicator.PROCESSING
    return ReaderIndicator.READY if self._waiting else ReaderIndicator.BUSY

  @property
  def reader_message(self) -> ReaderMessage | None:
    """The reader line's lingering message, if it shows on this screen now."""
    m, s, now = self._message, self._screen, self._mono()
    if m is None or not isinstance(s, _FINGER_SCREENS):
      return None
    if m.tone != "error":
      return m if now - m.at < MESSAGE_SECS else None
    if self.reader_indicator is ReaderIndicator.FAILED:
      return None  # the status says it until the red ends; then the text moves here
    return None if isinstance(s, Idle) and now - m.at >= IDLE_ERROR_SECS else m

  @property
  def app_updating(self) -> bool:
    """Whether the host's standby screen has its update banner up (a deploy is building), as of the last tick."""
    return self._app_updating

  @property
  def host_update(self) -> HostUpdate | None:
    """The host update's download for the toast, as of the last tick; None once a window-mode download's toast is done."""
    return self._host_update

  def add_listener(self, cb: Callable[[], object]) -> None:
    """Call `cb` after any entry point that changed what the page shows: the screen or the reader line (the update toasts poll on their own timer)."""
    self._listeners.append(cb)

  def _snapshot(self) -> tuple[object, ...]:
    return (self._screen, self.reader_awake, self.reader_indicator, self.reader_message)

  def _sync_reader(self) -> None:
    # `_mode` is what was last sent. After a press times out or the reader fails, the scanner returns to READY by itself,
    # but that always ends the registration, so the next screen's READY (a no-op there) brings the two back in step.
    now, s = self._mono(), self._screen
    if isinstance(s, Registering):
      # Not while a finger from before is down: it's the approving admin's, and registering would read it as the first
      # press. Once registering, the presses are the registration's own.
      mode = ReaderMode.REGISTER if self._mode is ReaderMode.REGISTER or not self._present else ReaderMode.READY
    elif (
      is_open(self._clock.business_hours(), self._wall(), self._tz)
      or now < self._wake_until
      or s != Idle()
      or self._present  # a scan in progress at closing finishes first (R40.2)
    ):
      mode = ReaderMode.READY
    else:
      mode = ReaderMode.CLOSED
    if mode is not self._mode:
      self._mode = mode
      if isinstance(s, Registering) and mode is ReaderMode.REGISTER:
        self._reader.register(s.employee_id)
      else:
        self._reader.set_mode(mode)

  @contextlib.asynccontextmanager
  async def _transition(self) -> AsyncGenerator[None]:
    """Run one entry point under the lock, then set the reader's mode and tell the listeners of any change."""
    async with self._lock:
      before = self._screen
      yield
      # A screen of another type than the open scan's means the person went elsewhere; Menu -> Rescan is the same visit.
      if (open_scan := self._open_scan) is not None and type(self._screen) is not open_scan.screen:
        if open_scan.screen is Menu and isinstance(self._screen, Rescan):
          self._open_scan = replace(open_scan, screen=Rescan)
        else:
          await self._settle_open(ScanOutcome.OTHER)
      self._sync_reader()
      # A screen change is a change of screen type: typing on a pad or in the form, or a new scan's menu, isn't one.
      m, changed = self._message, type(self._screen) is not type(before)
      if m is not None and changed and (m.tone == "error" or isinstance(self._screen, _ASKING_SCREENS)):
        self._message = None
      if self._failed_at is not None and self._waiting and self._mono() - self._failed_at >= FAILED_MIN_SECS:
        self._failed_at = None  # the red has ended; a later gap before the next scan mustn't bring it back
      after = self._snapshot()
      if after != self._notified:
        self._notified = after
        for cb in self._listeners:
          cb()

  # -- helpers for the transitions ------------------------------------------------------------------------------

  async def _settle_open(self, outcome: ScanOutcome, punch_id: UUID | None = None) -> None:
    """Settle the open scan, if any, and close it."""
    if (open_scan := self._open_scan) is not None:
      self._open_scan = None
      await self._clock.settle_scan(open_scan.scan_id, outcome, punch_id)

  async def _open_menu(self, employee_id: int, auth: OverrideGrant | None = None, notice: str | None = None) -> Screen:
    now = self._mono()
    try:
      info = await self._clock.menu_info(employee_id)
    except PunchRefused as refused:
      return Idle(refused.message, until=now + MESSAGE_SECS)
    return Menu(info, auth, opened_at=now, touched_at=now, notice=notice)

  async def _record(self, employee_id: int, kind: PunchKind, auth: OverrideGrant | None, *, pin_login: bool = False) -> Screen:
    """Record a punch and confirm it; a refusal reopens the menu with its message and the grant unspent."""
    try:
      outcome = await self._clock.record_punch(employee_id, kind, override=auth, pin_login=pin_login)
    except PunchRefused as refused:
      return await self._open_menu(employee_id, auth, notice=refused.message)
    if self._open_scan is not None and self._open_scan.employee_id == employee_id:
      await self._settle_open(ScanOutcome.PUNCHED, outcome.punch.id)  # a manager's scan authorizing another's punch isn't this
    return Confirmation(
      text.CONFIRMATIONS[kind].format(time=text.format_clock_time(outcome.punch.at, self._tz)),
      outcome.name,
      _STATE_AFTER[kind],
      outcome.hours,
      outcome.warnings,
      until=self._mono() + CONFIRM_SECS,
    )

  async def _granted(self, request: OverrideRequest, grant: OverrideGrant) -> Screen:
    """A manager authorized `request`: record its pending punch, or open the menu for exactly one punch (R45.3)."""
    if request.pending_kind is not None:
      return await self._record(request.employee_id, request.pending_kind, grant)
    return await self._open_menu(request.employee_id, grant)

  async def _fingerprint_actions(self, employee_id: int, name: str, message: str | None = None) -> FingerprintActions:
    on_file = await self._clock.prints_by_finger(employee_id)
    return FingerprintActions(employee_id, name, tuple(f for f in Finger if f in on_file), self._mono(), message)

  async def _approved(self, change: FingerChange | SimilarReview | ForceSave, approval: Approval) -> Screen:
    """Run an approved change: a removal at once, a registration through its touches; an add first asks the finger.

    A too-similar finger's review goes to the approving admin; a forced save is saved with them as approver.
    """
    now = self._mono()
    if isinstance(change, SimilarReview):
      return self._review(change.registering, change.verdict, approval)
    if isinstance(change, ForceSave):
      r, chosen = change.registering, tuple(p.press_id for p in change.chosen)
      LOGGER.info("Registration saved past its checks by an admin: presses %s of %d", chosen, r.kept + r.replaced)
      if change.template is not None:
        return await self._saved(r, change.template, approval, (), change.chosen)
      return replace(r, verdict=Done(chosen, ()), approval=approval, touched_at=now)  # an approval faster than the merge
    if change.finger is None:
      on_file = await self._clock.prints_by_finger(change.employee_id)
      return FingerPick(change.employee_id, "add", tuple(f for f in Finger if f not in on_file), now, approval=approval)
    if change.action != "remove":
      return Registering(change.employee_id, now, change.finger, change=change, approval=approval, admin_id=approval.admin_id)
    if change.fingerprint_id is not None:
      await self._clock.remove_fingerprint(change.employee_id, change.fingerprint_id, change.finger, approval)
    return Idle(text.FINGERPRINT_REMOVED, until=now + MESSAGE_SECS)

  async def _override_request(self, employee_id: int, pending_kind: PunchKind | None) -> OverrideRequest:
    has_print = await self._clock.has_fingerprint(employee_id)
    reason = BypassReason.OVERRIDE_FINGERPRINT_SKIPPED if has_print else BypassReason.OVERRIDE_NO_FINGERPRINT
    return OverrideRequest(employee_id, reason, pending_kind)

  # -- entry points ---------------------------------------------------------------------------------------------

  async def on_scanner_event(self, ev: ScannerEvent) -> None:  # noqa: C901, PLR0912  # one event, read top to bottom
    """Apply one event the scanner posted.

    The reader line reports the reader alone; each screen keeps its own error line for who scanned, roles and PINs.
    A late SourceAFIS answer only reaches the scan log, outside the transition: it changes nothing on screen.
    """
    if isinstance(ev, AfisAnswered):
      await self._clock.record_afis(ev.scan_id, ev.afis)
      return
    async with self._transition():
      now = self._mono()
      s = self._screen
      message: ReaderMessage | None = None
      scan_id = await self._log_scan(ev)
      if isinstance(ev, Matched | NoMatch | Retry):
        self._processing = False
      match ev:
        case FingerStatus():
          self._on_finger_status(s, ev)
        case ReaderPaused(seconds=seconds):
          self._paused_until = now + seconds
        case NoMatch(scan=scan):
          self._outcome = ReaderIndicator.UNRECOGNIZED
          # A margin rejection looks like a no-match everywhere else; only the wording differs, and never names the rival.
          too_close = scan is not None and scan.result is ScanResult.TOO_CLOSE
          message = ReaderMessage(text.MATCHES_MORE_THAN_ONE if too_close else text.NOT_RECOGNIZED, "unrecognized", now)
        case Retry():
          self._failed_at = now
          message = ReaderMessage(text.RETRY, "error", now)
        case Matched():
          self._outcome = ReaderIndicator.READ
          message = ReaderMessage(text.SCAN_SUCCESSFUL, "success", now)
          if scan_id is None:
            await self._on_match(s, ev)  # no scan recorded: no open scan to open, move or settle
          else:
            await self._on_scanned_match(s, ev, scan_id)
        case RegisterGallery() | Captured() | Pressed() | PressRetry() | Merged() | EnrollFailed() if isinstance(
          s, Registering | TooSimilarReview
        ):
          message = await self._on_register(s, ev)
        case Merged(template=template):
          self._on_forced_merge(s, template)
        case _:
          pass  # every (screen, event) pair the table doesn't list is ignored (R7f)
      if message is not None and isinstance(s, _FINGER_SCREENS):
        self._message = message  # a newer message replaces the old, so a success also clears an error

  async def _log_scan(self, ev: ScannerEvent) -> UUID | None:
    # Split out of on_scanner_event for C901. Only a new match ends the open scan's visit: the reader stays ready on the
    # menu, so an unrecognized re-press must not read as "rescanned". Events without a report log nothing.
    if not isinstance(ev, Matched | NoMatch | Retry) or ev.scan is None:
      return None
    if isinstance(ev, Matched):
      await self._settle_open(ScanOutcome.RESCANNED)
    return await self._clock.record_scan(ev.scan)

  def _on_forced_merge(self, s: Screen, template: bytes) -> None:
    # Split out of on_scanner_event for C901: a forced save's merge lands on its approval prompt or the admin's PIN pad.
    if isinstance(s, ApprovalPrompt) and isinstance(s.change, ForceSave):
      self._screen = replace(s, change=replace(s.change, template=template))
    elif isinstance(s, PinEntry) and isinstance(s.purpose, ForceSave):
      self._screen = replace(s, purpose=replace(s.purpose, template=template))

  async def _on_scanned_match(self, s: Screen, ev: Matched, scan_id: UUID) -> None:
    # Split out of on_scanner_event for C901. A match opens its scan before `_on_match`, so a punch made inside counts for it.
    self._open_scan = _OpenScan(scan_id, ev.employee_id, type(s))
    await self._on_match(s, ev)
    if self._open_scan is not None:  # pyright: ignore[reportUnnecessaryComparison]  # a punch inside `_on_match` may have settled it
      self._open_scan = replace(self._open_scan, screen=type(self._screen))
      # The match left its employee nothing to act on (`_on_match` ignored it, or it ended on Idle or on a confirmation of
      # someone else's punch): settle now, or the next match would read "rescanned" and a timeout "timed out".
      if self._screen is s or isinstance(self._screen, Idle | Confirmation):
        await self._settle_open(ScanOutcome.OTHER)

  def _on_finger_status(self, s: Screen, ev: FingerStatus) -> None:
    # Split out of on_scanner_event for C901.
    if ev.present != self._present:
      self._outcome = None  # a new press has none yet; the lift ends the last one's
    if ev.present and not self._present:
      self._failed_at = None  # a new finger ends the red at once
      if self._status_dir is not None:
        # The landing itself, so a hung or failed scan still starts a screen-recorder clip.
        write_scan(self._status_dir, self._wall())
      if not isinstance(s, Idle | Confirmation):
        self._screen = replace(s, touched_at=self._mono())
    if ev.waiting:
      self._processing = False  # re-armed: a cancelled call's result never comes
    elif ev.present and (self._waiting or not self._present) and self._mode is ReaderMode.READY:
      self._processing = True  # the image is taken: a login's result is due
    self._present, self._waiting = ev.present, ev.waiting

  async def _on_register(
    self, s: Registering | TooSimilarReview, ev: RegisterGallery | Captured | Pressed | PressRetry | Merged | EnrollFailed
  ) -> ReaderMessage | None:
    # Split out of on_scanner_event for C901. Returns a press's reader message; registration never shows unrecognized:
    # the indicator doesn't tell a new print from a known one, which is the screen's job.
    now = self._mono()
    match s, ev:
      case Registering(verdict=None), RegisterGallery(others=others, bars=bars):
        # The scanner's bars as the session began, which chose the prints each press carries, hold for the whole
        # registration: a settings change applies from the next one. A forced save's merge runs while the reader, back
        # from the admin's approval, starts a session nobody presses for.
        self._screen = replace(s, session=Session(others, bars), kept=0, replaced=0, captured=0, advice=None)
      case Registering(session=Session(), verdict=None), Captured():  # posted after the lift: the indicator said LIFT
        self._screen = replace(s, touched_at=now, captured=s.captured + 1)
        return ReaderMessage(text.SCAN_SUCCESSFUL, "success", now)
      case Registering(session=Session() as session, verdict=None), Pressed(press=press):
        self._screen = await self._judged(replace(s, touched_at=now), session, session.add(press))
      case Registering(), PressRetry():
        self._screen, self._failed_at = replace(s, touched_at=now), now
        return ReaderMessage(text.RETRY, "error", now)
      case Registering(verdict=Done(flagged=flagged)), Merged(template=template):
        self._screen = await self._saved(
          s,
          template,
          s.approval,
          flagged,
          s.session.pressed(s.verdict.chosen),  # pyright: ignore[reportOptionalMemberAccess]  # a verdict came from it
        )
      case TooSimilarReview(allowed=True), Merged(template=template):
        self._screen = await self._saved(
          s.registering,
          template,
          s.approval,
          s.verdict.flagged,
          s.registering.session.pressed(s.verdict.chosen),  # pyright: ignore[reportOptionalMemberAccess]  # a verdict came from it
        )
      case TooSimilarReview(), Merged(template=template):
        self._screen = replace(s, template=template)
      case _, EnrollFailed(reason=reason):
        # A press timed out or the reader failed (the scanner is back in READY by itself), or the merge failed.
        message = text.REGISTRATION_TIMED_OUT if reason == "timeout" else text.REGISTRATION_FAILED
        self._screen = await self._not_saved(s if isinstance(s, Registering) else s.registering, message)
      case _:
        pass  # e.g. a press after the verdict: the scanner captures until its mode changes, and a review takes no presses
    return None

  async def _judged(self, s: Registering, session: Session[PressData], verdict: Verdict) -> Screen:
    # Split out of _on_register for C901: what a press's verdict makes of the registration.
    s = replace(s, kept=len(session.kept), replaced=session.replaced, advice=None)
    match verdict:
      case NextPress(failure=failure):
        return s if failure is None else replace(s, advice=text.PRESS_ADVICE[failure])
      case Done():
        self._reader.merge([p.payload.probe for p in session.kept])
        return replace(s, verdict=verdict)
      case TooSimilar() if s.admin_id is not None:
        # The add-employee flow's admin proved who they are at the admin menu, by a finger or PIN that isn't kept: the
        # record claims the weaker.
        return self._review(s, verdict, s.approval or Approval(s.admin_id, pin_only=True))
      case TooSimilar():
        return TooSimilarBlocked(s, verdict, s.touched_at)  # nothing merges until an admin steps in

  def _review(self, r: Registering, verdict: TooSimilar, approval: Approval) -> TooSimilarReview:
    """The approving admin's review of a too-similar finger; its presses merge meanwhile, so an Allow saves at once."""
    kept = r.session.kept  # pyright: ignore[reportOptionalMemberAccess]  # a verdict came from it
    self._reader.merge([p.payload.probe for p in kept])
    owner = self._clock.employee(verdict.other.employee_id)
    name = str(verdict.other.employee_id) if owner is None else owner.display_name
    return TooSimilarReview(r, verdict, name, approval, self._mono())

  async def _saved(
    self,
    r: Registering,
    template: bytes,
    approval: Approval | None,
    flagged: tuple[OtherPrint, ...],
    merged: Sequence[Press[PressData]],
  ) -> Screen:
    """Save the registration's print, then alert each careless print it found (case B).

    `merged`: the presses `template` was merged from; their captures build the SourceAFIS print.

    Only an approved change or the add-employee flow shows the advice too. A first registration ends on the employee's
    punch menu, where it would name a coworker to them, even after an admin stepped in for a review.
    """
    replaces = None if r.change is None else r.change.fingerprint_id
    await self._clock.register_fingerprint(
      r.employee_id, template, r.finger, approval=approval, replaces=replaces, presses=[p.payload for p in merged]
    )
    lines: list[str] = []
    for p in flagged:
      owner = self._clock.employee(p.employee_id)
      name = str(p.employee_id) if owner is None else owner.display_name
      lines.append(text.REREGISTER_ADVICE.format(name=name, finger=text.FINGER_LABELS[p.finger].lower()))
      alert("Fingerprint print needs re-registering", f"{lines[-1]}\nPrint id: {p.print_id}", in_except_block=False, wait=False)
    advice = " ".join(lines) or None
    now = self._mono()
    if r.change is not None:
      return Idle(text.FINGERPRINT_SAVED, until=now + (MESSAGE_SECS if advice is None else ADVICE_SECS), advice=advice)
    if r.added is not None:
      return EmployeeAdded(r.added.display_name, r.added.id, now, advice)
    return await self._open_menu(r.employee_id)

  async def _not_saved(self, r: Registering, message: str) -> Screen:
    """End a registration with nothing saved; a re-registration's old print stays."""
    if r.change is not None:
      # Back to the actions, still logged in; the next choice needs a new approval.
      return await self._fingerprint_actions(r.employee_id, r.change.name, message)
    if r.added is None or r.admin_id is None:
      return Idle(message, until=self._mono() + IDLE_ERROR_SECS)
    # In the add-employee flow the employee is already saved: back to the optional step, to retry or skip.
    return NewFingerprint(r.admin_id, r.added, self._mono(), message)

  async def _on_pad_match(self, pad: PinEntry, ev: Matched) -> None:
    """A finger on a PIN pad does what it would have done on the screen before Use PIN; typed digits are discarded.

    The new employee's pad (NewPin) isn't a login, so a finger there stays ignored. Split out of `_on_match` for PLR0912.
    """
    now, p = self._mono(), pad.purpose
    match p:
      case None:
        before: Screen = Idle()
      case PinRecheck(employee_id=owner, kind=kind):
        before = AdminReconfirm(owner, now) if kind is None else Rescan(owner, kind, None, now, pin_ok=True)
      case OverrideRequest():
        before = OverridePrompt(p, now)
      case FingerChange() | SimilarReview() | ForceSave():
        before = ApprovalPrompt(p, now)
      case FingerprintLogin():
        if (employee := self._clock.employee(ev.employee_id)) is not None:
          self._screen = await self._fingerprint_actions(employee.id, employee.display_name)
        return
    await self._on_match(before, ev)

  async def _on_match(self, s: Screen, ev: Matched) -> None:
    # Split out of on_scanner_event for C901.
    employee_id = ev.employee_id
    if isinstance(s, PinEntry):
      await self._on_pad_match(s, ev)
    elif isinstance(s, Idle | Menu | Confirmation):
      self._screen = await self._open_menu(employee_id)  # a new scan switches the menu (R45.4)
    elif isinstance(s, AdminReconfirm):
      # The admin's own finger opens the admin menu; anyone else's opens their punch menu, as a rescan does. So does an
      # admin's switched off since the menu was drawn: they may finish their shift, never use the admin menu.
      e = self._clock.employee(employee_id)
      own = employee_id == s.employee_id and e is not None and e.active
      self._screen = AdminMenu(employee_id, self._mono()) if own else await self._open_menu(employee_id)
    elif isinstance(s, Rescan):
      same = employee_id == s.employee_id
      self._screen = await (self._record(employee_id, s.kind, None) if same else self._open_menu(employee_id))
    elif isinstance(s, PinScan):
      self._screen = await self._open_menu(employee_id) if employee_id == s.employee_id else replace(s, message=text.NOT_YOUR_FINGER)
    elif isinstance(s, OverridePrompt):
      manager = self._clock.employee(employee_id)
      if manager is not None and self._clock.override_manager(manager, s.request.employee_id):
        grant = OverrideGrant(manager.id, s.request.reason, pin_only=False)
        self._screen = await self._granted(s.request, grant)
      else:
        self._screen = replace(s, message=text.NOT_A_MANAGER)
    elif isinstance(s, ApprovalPrompt):
      admin = self._clock.employee(employee_id)
      # The registrant's own finger may be identified as any print it resembles: none approves a review of it, so its
      # owner uses another finger or their PIN.
      c = s.change
      resembled = isinstance(c, SimilarReview | ForceSave) and ev.print_id in c.resembled
      if admin is not None and self._clock.fingerprint_approver(admin) and not resembled:
        self._screen = await self._approved(s.change, Approval(admin.id, pin_only=False))
      else:
        self._screen = replace(s, message=text.NOT_AN_ADMIN)

  async def tap(self) -> None:
    """A tap on the idle screen wakes the reader for 30 s (R40.2); a double tap ends a confirmation early."""
    async with self._transition():
      s, now = self._screen, self._mono()
      if isinstance(s, Idle):
        self._wake_until = now + WAKE_SECS
      elif isinstance(s, Confirmation):
        last = self._confirmation_tap
        if last is not None and last[0] is s and now - last[1] <= DOUBLE_TAP_SECS:
          self._screen, self._confirmation_tap = Idle(), None
        else:
          self._confirmation_tap = (s, now)

  async def use_pin(self) -> None:
    """Open the number pad: a PIN login, a manager's override PIN, or an admin's or exempt employee's own PIN again."""
    async with self._transition():
      now = self._mono()
      s = self._screen
      if isinstance(s, Idle | Confirmation):
        self._screen = PinEntry("username", "", SecretStr(""), None, touched_at=now)
      elif isinstance(s, OverridePrompt):
        self._screen = PinEntry("username", "", SecretStr(""), s.request, touched_at=now)
      elif isinstance(s, AdminReconfirm):
        self._screen = PinEntry("username", "", SecretStr(""), PinRecheck(s.employee_id, None), touched_at=now)
      elif isinstance(s, Rescan) and s.pin_ok:
        self._screen = PinEntry("username", "", SecretStr(""), PinRecheck(s.employee_id, s.kind), touched_at=now)
      elif isinstance(s, ApprovalPrompt):
        self._screen = PinEntry("username", "", SecretStr(""), s.change, touched_at=now)

  async def digit(self, d: str) -> None:
    """Type one digit on the number pad; on the idle screen, open the pad with it typed (walk up and type)."""
    async with self._transition():
      s = self._screen
      if not (isinstance(s, Idle | PinEntry | NewPin) and len(d) == 1 and d.isdecimal() and d.isascii()):
        return
      now = self._mono()
      if isinstance(s, Idle):
        self._screen = PinEntry("username", d, SecretStr(""), None, touched_at=now)
        return
      if isinstance(s, PinEntry) and s.field == "username":
        if len(s.username) < _MAX_DIGITS:
          self._screen = replace(s, username=s.username + d, touched_at=now, error=None)
      elif len(s.pin.get_secret_value()) < _MAX_DIGITS:
        # Inline, never a named local: a crash record renders its frame's locals (the typed PIN).
        self._screen = replace(s, pin=SecretStr(s.pin.get_secret_value() + d), touched_at=now, error=None)

  async def backspace(self) -> None:
    """Delete the last digit."""
    async with self._transition():
      s = self._screen
      if isinstance(s, PinEntry) and s.field == "username":
        self._screen = replace(s, username=s.username[:-1], touched_at=self._mono(), error=None)
      elif isinstance(s, PinEntry | NewPin):
        self._screen = replace(s, pin=SecretStr(s.pin.get_secret_value()[:-1]), touched_at=self._mono(), error=None)

  async def enter(self) -> None:
    """Submit the username, then the password; or the new employee's PIN, then its confirmation."""
    async with self._transition():
      s = self._screen
      if isinstance(s, NewPin) and s.pin.get_secret_value():
        self._screen = await self._enter_new_pin(s)
        return
      if not isinstance(s, PinEntry) or not (s.username if s.field == "username" else s.pin.get_secret_value()):
        return
      now = self._mono()
      if s.field == "username":
        self._screen = PinEntry("password", s.username, SecretStr(""), s.purpose, touched_at=now)
        return
      employee = await self._clock.verify_pin(s.username, s.pin)
      if employee is None:
        self._screen = PinEntry("username", "", SecretStr(""), s.purpose, touched_at=now, error=text.WRONG_PIN)
      elif isinstance(s.purpose, PinRecheck):
        self._screen = await self._recheck(s.purpose, employee)
      elif s.purpose is not None:
        self._screen = await self._purpose_pin(s.purpose, employee)
      elif self._clock.pin_only_login(employee):
        # No fingerprint step, no register prompt, no override (§6.4); each such login is recorded.
        await self._clock.record_pin_login(employee)
        self._screen = await self._open_menu(employee.id)
      elif await self._clock.has_fingerprint(employee.id):
        self._screen = PinScan(employee.id, touched_at=now)
      elif not employee.active:
        # Finishing a shift, never registering a first print (owner, 2026-11-05): a manager authorizes instead.
        self._screen = OverridePrompt(OverrideRequest(employee.id, BypassReason.OVERRIDE_NO_FINGERPRINT, None), touched_at=now)
      else:
        self._screen = RegisterPrompt(employee.id, touched_at=now)

  async def _purpose_pin(
    self, purpose: OverrideRequest | FingerprintLogin | FingerChange | SimilarReview | ForceSave, employee: Employee
  ) -> Screen:
    """A manager's override PIN, the Fingerprints flow's login, or an admin's approval by PIN; split out of `enter` for C901."""
    if isinstance(purpose, OverrideRequest):
      if self._clock.override_manager(employee, purpose.employee_id):
        return await self._granted(purpose, OverrideGrant(employee.id, purpose.reason, pin_only=True))
      return OverridePrompt(purpose, touched_at=self._mono(), message=text.NOT_A_MANAGER)
    if isinstance(purpose, FingerprintLogin):
      return await self._fingerprint_actions(employee.id, employee.display_name)
    if self._clock.fingerprint_approver(employee):
      return await self._approved(purpose, Approval(employee.id, pin_only=True))
    return ApprovalPrompt(purpose, touched_at=self._mono(), message=text.NOT_AN_ADMIN)

  async def _recheck(self, purpose: PinRecheck, employee: Employee) -> Screen:
    """A PIN recheck by `employee`; split out of `enter` for C901. It must be the same person's PIN."""
    if employee.id != purpose.employee_id:
      return PinEntry("username", "", SecretStr(""), purpose, touched_at=self._mono(), error=text.NOT_YOUR_PIN)
    if purpose.kind is None:
      if not employee.active:  # switched off since the menu was drawn, as in _on_match
        return await self._open_menu(employee.id)
      await self._clock.record_pin_login(employee)
      return AdminMenu(employee.id, self._mono())
    return await self._record(employee.id, purpose.kind, None, pin_login=True)

  async def _enter_new_pin(self, s: NewPin) -> Screen:
    """The new employee's PIN, then its confirmation; saved once both match. Split out of `enter` for C901."""
    now = self._mono()
    if s.field == "first":
      if not check_new_pin(s.pin):
        return replace(s, pin=SecretStr(""), touched_at=now, error=text.PIN_LENGTH)
      return replace(s, field="second", first=s.pin, pin=SecretStr(""), touched_at=now, error=None)
    if s.pin.get_secret_value() != s.first.get_secret_value():
      return replace(s, field="first", first=SecretStr(""), pin=SecretStr(""), touched_at=now, error=text.PIN_MISMATCH)
    if not check_new_pin(s.pin):
      return replace(s, field="first", first=SecretStr(""), pin=SecretStr(""), touched_at=now, error=text.PIN_LENGTH)
    try:
      employee = await self._clock.add_employee(s.details, s.pin)
    except EmployeeBlockFull:
      return AdminMenu(s.admin_id, now, message=text.BLOCK_FULL)
    return NewFingerprint(s.admin_id, employee, now)

  async def punch(self, kind: PunchKind) -> None:
    """A punch button on the menu: recorded within 30 s of the scan, else it asks for a new scan (R45.2)."""
    async with self._transition():
      s = self._screen
      if not isinstance(s, Menu):
        return
      now = self._mono()
      if now - s.opened_at > RESCAN_AFTER_SECS:
        employee = self._clock.employee(s.info.employee_id)
        pin_ok = employee is not None and self._clock.pin_only_login(employee)
        self._screen = Rescan(s.info.employee_id, kind, s.auth, touched_at=now, pin_ok=pin_ok)
      else:
        screen = await self._record(s.info.employee_id, kind, s.auth)
        # A refusal reopens the menu; only a new scan restarts R45.2's 30 s window, so it keeps this menu's.
        self._screen = replace(screen, opened_at=s.opened_at) if isinstance(screen, Menu) else screen

  async def register(self) -> None:
    """Register the employee's first print (R23.4), or the new employee's (§6.4 step 3): which finger first."""
    async with self._transition():
      s = self._screen
      if isinstance(s, RegisterPrompt):
        self._screen = FingerPick(s.employee_id, None, tuple(Finger), touched_at=self._mono())
      elif isinstance(s, NewFingerprint):
        self._screen = FingerPick(s.employee.id, None, tuple(Finger), touched_at=self._mono(), added=s.employee, admin_id=s.admin_id)

  async def pick_finger(self, finger: Finger) -> None:
    """Pick the finger: a first registration or an approved add starts at once; other changes wait for an approval."""
    async with self._transition():
      s, now = self._screen, self._mono()
      if not isinstance(s, FingerPick) or finger not in s.choices:
        return
      if s.action is None:
        self._screen = Registering(s.employee_id, now, finger, added=s.added, admin_id=s.admin_id)
        return
      employee = self._clock.employee(s.employee_id)
      name = str(s.employee_id) if employee is None else employee.display_name
      fingerprint_id = (await self._clock.prints_by_finger(s.employee_id)).get(finger)
      if (fingerprint_id is None) != (s.action == "add"):
        # Another clock changed this finger since the list was drawn.
        self._screen = await self._fingerprint_actions(s.employee_id, name)
      else:
        change = FingerChange(s.employee_id, name, s.action, finger, fingerprint_id)
        self._screen = ApprovalPrompt(change, touched_at=now) if s.approval is None else await self._approved(change, s.approval)

  async def allow(self) -> None:
    """The admin allows a too-similar finger: saved with them as its approver, once its merge has landed."""
    async with self._transition():
      s = self._screen
      if isinstance(s, TooSimilarReview):
        if s.template is None:
          self._screen = replace(s, allowed=True, touched_at=self._mono())
        else:
          self._screen = await self._saved(
            s.registering,
            s.template,
            s.approval,
            s.verdict.flagged,
            s.registering.session.pressed(s.verdict.chosen),  # pyright: ignore[reportOptionalMemberAccess]  # a verdict came from it
          )

  async def reject(self) -> None:
    """The admin rejects a too-similar finger: nothing is saved, as when a registration fails, and another finger is asked for."""
    async with self._transition():
      s = self._screen
      if isinstance(s, TooSimilarReview):
        self._screen = await self._not_saved(s.registering, text.TOO_SIMILAR_REJECTED)

  async def try_another_finger(self) -> None:
    """The employee alone, blocked on a too-similar finger, picks another."""
    async with self._transition():
      s = self._screen
      if isinstance(s, TooSimilarBlocked):
        r = s.registering
        self._screen = FingerPick(r.employee_id, None, tuple(f for f in Finger if f is not r.finger), touched_at=self._mono())

  async def ask_admin(self) -> None:
    """The employee alone has an admin check a too-similar finger: the admin approves by finger or PIN, then reviews it."""
    async with self._transition():
      s = self._screen
      if isinstance(s, TooSimilarBlocked):
        self._screen = ApprovalPrompt(SimilarReview(s.registering, s.verdict), touched_at=self._mono())

  async def force_save(self) -> None:
    """Once `PRESSES` presses are judged, an admin may save the registration's best ones past its checks; asked every time.

    Not while a press's results are out: the best presses and the prints they resemble must count every press made.
    """
    async with self._transition():
      s = self._screen
      if (
        isinstance(s, Registering)
        and s.session is not None
        and s.verdict is None
        and s.kept + s.replaced >= PRESSES
        and not s.results_out
      ):
        force = ForceSave(s, s.session.best(), s.session.resembled)
        self._reader.merge([p.payload.probe for p in force.chosen])
        self._screen = ApprovalPrompt(force, touched_at=self._mono())

  async def gear(self) -> None:
    """The gear, on the idle screen or a punch menu (which it leaves, as Cancel would): its menu."""
    async with self._transition():
      if isinstance(self._screen, Idle | Menu):
        self._screen = GearMenu(touched_at=self._mono())

  async def open_fingerprints(self) -> None:
    """The gear menu's Fingerprints: a PIN login first, so the clock knows whose prints these are."""
    async with self._transition():
      if isinstance(self._screen, GearMenu):
        self._screen = PinEntry("username", "", SecretStr(""), FingerprintLogin(), touched_at=self._mono())

  async def choose_action(self, action: FingerAction) -> None:
    """Choose a Fingerprints action, then a finger on file; an add is approved first, then picks a finger that isn't."""
    async with self._transition():
      s = self._screen
      if not isinstance(s, FingerprintActions):
        return
      choices = tuple(f for f in Finger if (f in s.on_file) != (action == "add"))
      if not choices:
        return
      if action == "add":
        self._screen = ApprovalPrompt(FingerChange(s.employee_id, s.name, "add", None, None), touched_at=self._mono())
      else:
        self._screen = FingerPick(s.employee_id, action, choices, touched_at=self._mono())

  async def admin(self) -> None:
    """The Admin button on an admin's menu: reconfirm by their own finger or PIN first (§6.4)."""
    async with self._transition():
      s = self._screen
      if isinstance(s, Menu) and s.info.is_admin:
        self._screen = AdminReconfirm(s.info.employee_id, touched_at=self._mono())

  async def add_employee(self) -> None:
    """Open the add-employee form from the admin menu."""
    async with self._transition():
      s = self._screen
      if isinstance(s, AdminMenu):
        groups = tuple((g.id, g.name) for g in self._clock.groups())
        self._screen = AddEmployeeDetails(s.admin_id, groups, touched_at=self._mono(), group_id=groups[0][0] if groups else 1)

  async def edit_details(self, name: DetailsField, value: str) -> None:
    """One field of the add-employee form changed; kept on the screen, which doesn't redraw (see `AddEmployeeDetails`)."""
    async with self._transition():
      s = self._screen
      if isinstance(s, AddEmployeeDetails):
        typed: str | int = int(value) if name == "group_id" else value
        self._screen = replace(s, touched_at=self._mono(), **{name: typed})

  async def submit_details(self) -> None:
    """Check the form: errors beside their fields, or on to the PIN."""
    async with self._transition():
      s = self._screen
      if not isinstance(s, AddEmployeeDetails):
        return
      errors: list[tuple[DetailsField, str]] = []
      first, middle, last = s.first_name.strip(), s.middle_name.strip(), s.last_name.strip()
      phone, email = s.phone.strip(), s.email.strip()
      if not first:
        errors.append(("first_name", text.FIRST_NAME_REQUIRED))
      if not last:
        errors.append(("last_name", text.LAST_NAME_REQUIRED))
      try:
        stored_phone = normalize_phone(phone) if phone else None
      except ValueError:
        stored_phone = None
        errors.append(("phone", text.PHONE_INVALID))
      if email and re.fullmatch(EMAIL_PATTERN, email) is None:
        errors.append(("email", text.EMAIL_INVALID))
      role = next((r for r in _ADDABLE_ROLES if r.value == s.role), None)
      if role is None:
        errors.append(("role", text.ROLE_INVALID))
      if s.group_id not in {gid for gid, _ in s.groups}:
        errors.append(("group_id", text.GROUP_INVALID))
      now = self._mono()
      if errors or role is None:
        self._screen = replace(s, touched_at=now, errors=tuple(errors))
      else:
        details = NewEmployee(first, middle or None, last, stored_phone, email or None, role, s.group_id)
        self._screen = NewPin(s.admin_id, details, "first", SecretStr(""), SecretStr(""), touched_at=now)

  async def skip_fingerprint(self) -> None:
    """Skip the new employee's optional fingerprint; they enrol later through the normal flow."""
    async with self._transition():
      s = self._screen
      if isinstance(s, NewFingerprint):
        self._screen = EmployeeAdded(s.employee.display_name, s.employee.id, touched_at=self._mono())

  async def request_override(self) -> None:
    """Ask a manager to authorize instead of a fingerprint (R23.5)."""
    async with self._transition():
      s = self._screen
      now = self._mono()
      if isinstance(s, Rescan):
        self._screen = OverridePrompt(await self._override_request(s.employee_id, s.kind), touched_at=now)
      elif isinstance(s, PinScan):
        self._screen = OverridePrompt(await self._override_request(s.employee_id, None), touched_at=now)
      elif isinstance(s, RegisterPrompt):
        self._screen = OverridePrompt(OverrideRequest(s.employee_id, BypassReason.OVERRIDE_NO_FINGERPRINT, None), touched_at=now)

  async def cancel(self) -> None:
    """Back to idle from any screen; in the add-employee flow's optional fingerprint step it counts as a skip (§6.4).

    Abandoning a fingerprint change, at its approval or its touches, changes nothing.
    """
    async with self._transition():
      await self._settle_open(ScanOutcome.CANCELLED)
      if self._mode is ReaderMode.REGISTER:
        self._mode = ReaderMode.READY
        self._reader.set_mode(ReaderMode.READY)
      s = self._screen
      if isinstance(s, NewFingerprint):
        self._screen = EmployeeAdded(s.employee.display_name, s.employee.id, touched_at=self._mono())
      elif isinstance(s, Registering | FingerPick) and s.added is not None:
        self._screen = EmployeeAdded(s.added.display_name, s.added.id, touched_at=self._mono())
      else:
        self._screen = Idle()

  async def tick(self) -> None:
    """Expire timed screens and messages, follow business hours, and read the update files; every 0.5 s (R5)."""
    async with self._transition():
      if self._status_dir is not None:
        wall = self._wall().timestamp()
        self._app_updating = read_banner(self._status_dir, wall)
        update = read_host_update(self._status_dir, wall)
        # A scheduled install's toast has nothing more to say a moment after the download, so the page only renders what
        # it's given. An immediate one stays until the updater removes the file at the restart.
        if (
          update is not None
          and update.downloaded
          and update.window_start is not None
          and wall - update.at >= HOST_DOWNLOADED_SHOW_SECS
        ):
          update = None
        self._host_update = update
      now = self._mono()
      s = self._screen
      if isinstance(s, Idle | Confirmation):
        if s.until is not None and now >= s.until:
          self._screen = Idle()
      elif now - s.touched_at >= IDLE_CLOSE_SECS:
        await self._settle_open(ScanOutcome.TIMED_OUT)
        if isinstance(s, TooSimilarReview | TooSimilarBlocked):
          s = s.registering  # left undecided: nothing is saved
        # The new employee is already saved, so a timeout on their optional fingerprint step still shows their number.
        if isinstance(s, NewFingerprint):
          self._screen = EmployeeAdded(s.employee.display_name, s.employee.id, touched_at=now)
        elif isinstance(s, Registering | FingerPick) and s.added is not None:
          self._screen = EmployeeAdded(s.added.display_name, s.added.id, touched_at=now)
        else:
          self._screen = Idle()
