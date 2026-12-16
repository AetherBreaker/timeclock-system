# Standard library imports
import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from importlib.metadata import version
from typing import TYPE_CHECKING, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

# Third party imports
import bcrypt
import pytest
from nicegui import ui
from nicegui.events import GenericEventArguments
from nicegui.testing import user_simulation
from pydantic import SecretBytes, SecretStr
from timeclock_schema.enums import EmployeeRole, Finger, PunchKind
from timeclock_schema.models import BusinessHours, Employee, Fingerprint, Group, Punch, Settings
from timeclock_schema.print_rules import PRESSES, Bars, OtherPrint, OtherRef, Press, off_centre

# First party imports
from timeclock_system.clock import Clock
from timeclock_system.matching import WINDOW, PressData
from timeclock_system.scanner import (
  Captured,
  FingerStatus,
  Matched,
  Merged,
  Pressed,
  ReaderMode,
  ReaderPaused,
  RegisterGallery,
)
from timeclock_system.store import LocalStore
from timeclock_system.sync import DbStatus
from timeclock_system.ui import controller as controller_module, page, text
from timeclock_system.ui.controller import KioskController
from timeclock_system.ui.page import build_root

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Iterator, Sequence
  from pathlib import Path

  # Third party imports
  from nicegui.testing import User


NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 27, 12, 2, tzinfo=UTC)
ANN_PRINT, ADA_PRINT = uuid4(), uuid4()
# The reader's finger signal as the scanner posts it.
WAITING = FingerStatus(present=False, waiting=True)
LANDED = FingerStatus(present=True, waiting=True)  # being read
DOWN = FingerStatus(present=True, waiting=False)  # the image taken
LIFTED = FingerStatus(present=False, waiting=False)


class RecordingReader:
  def __init__(self) -> None:
    self.modes: list[ReaderMode] = []

  def set_mode(self, mode: ReaderMode) -> None:
    self.modes.append(mode)

  def register(self, employee_id: int) -> None:
    self.modes.append(ReaderMode.REGISTER)

  def merge(self, presses: Sequence[bytes]) -> None:
    pass


@pytest.fixture
def store(tmp_path: Path) -> Iterator[LocalStore]:
  store = LocalStore(tmp_path / "clock.sqlite3")
  pin_hash = SecretStr(bcrypt.hashpw(b"1234", bcrypt.gensalt(rounds=4)).decode())
  store.replace_table(
    "employees",
    [
      Employee(id=1, first_name="Ann", last_name="Lee", pin_username="12", pin_hash=pin_hash, updated_at=NOW),
      Employee(id=2, first_name="Ada", last_name="Lee", pin_username="34", pin_hash=pin_hash, role=EmployeeRole.ADMIN, updated_at=NOW),
      Employee(id=3, first_name="Bob", last_name="Lee", pin_username="56", pin_hash=pin_hash, updated_at=NOW),
      Employee(id=4, first_name="Cal", last_name="Lee", pin_username="78", pin_hash=pin_hash, updated_at=NOW),
    ],
  )
  store.replace_table("groups", [Group(id=1, name="default")])
  store.replace_table("business_hours", [BusinessHours(id=d, weekday=d, opens=time(0, 0), closes=time(23, 59)) for d in range(1, 8)])
  prints = [(ANN_PRINT, 1, Finger.LEFT_INDEX), (ADA_PRINT, 2, Finger.LEFT_INDEX), *((uuid4(), 4, f) for f in Finger)]  # Cal: all ten
  for print_id, employee_id, finger in prints:
    store.insert_fingerprint(
      Fingerprint(id=print_id, employee_id=employee_id, finger=finger, template=SecretBytes(b"t"), registered_at=NOW, instance_id="1"),
      origin="db",
    )
  yield store
  store.close()


@pytest.fixture
async def clock(store: LocalStore) -> Clock:
  clock = Clock(store, instance_id="1", clock_number=1, tz=NY, alert=lambda _s, _b: None)
  await clock.load()
  return clock


@pytest.fixture
def controller(clock: Clock, tmp_path: Path) -> KioskController:
  return KioskController(clock, RecordingReader(), tz=NY, status_dir=tmp_path / "status")


def offline() -> DbStatus:
  return DbStatus(connected=False, last_contact=None)


def unexpected_error(e: Exception) -> None:
  raise AssertionError(e)


async def test_idle_shows_the_prompt_and_offline_status(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await user.should_see(text.IDLE_READY)
    await user.should_see("Database offline · last contact never")


async def test_pin_pad_types_digits(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    user.find(kind=ui.button, content=text.USE_PIN).click()
    await user.should_see(text.ENTER_USERNAME)
    user.find(kind=ui.button, content="1").click()
    user.find(kind=ui.button, content="2").click()
    await user.should_see("12")
    user.find(kind=ui.button, content="✓").click()
    await user.should_see(text.ENTER_PIN)


async def test_menu_shows_valid_punch_buttons(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see("Ann")
    await user.should_see("Clock in")
    await user.should_not_see("Clock out")


def ann_punched(store: LocalStore, *punches: tuple[PunchKind, timedelta]) -> None:
  """Store Ann's punches, each at that long before now (the page's own clock runs on real time)."""
  for kind, ago in punches:
    store.insert_punch(Punch(id=uuid4(), employee_id=1, kind=kind, at=datetime.now(UTC) - ago, instance_id="1"), origin="db")


def test_no_button_is_white() -> None:
  # Owner, 2026-11-16: white with black text looked harsh; plain buttons and PIN keys are yellow with black text.
  css = page._THEME_CSS  # pyright: ignore[reportPrivateUsage]
  assert "background: var(--sft-white)" not in css
  assert ".sft-punch, .sft-plain { background: var(--sft-yellow) !important;" in css
  assert ".sft-key { min-height: 72px; min-width: 96px; font-size: 2rem; background: var(--sft-yellow) !important;" in css


def test_punch_buttons_in_a_row_keep_their_full_tap_margin() -> None:
  # The row's gap (32 design px) leaves room for up to 12 px each side; the 16 px rows' split (-8 px) must not apply.
  css = page._THEME_CSS  # pyright: ignore[reportPrivateUsage]
  rule = ".nicegui-row > .sft-button.sft-kind::after { left: calc(-1 * min(12px, 16 * var(--sx))); right: calc(-1 * min(12px, 16 * var(--sx))); }"
  assert rule in css
  assert css.index(rule) > css.index(".nicegui-row > .sft-button:has(+ .sft-button)::after")  # same specificity: later wins


async def test_the_gear_scales_with_the_screen(controller: KioskController, tmp_path: Path) -> None:
  # A fixed-size gear overlapped the scaled bar on the 1366x768 clocks (owner, 2026-11-16).
  css = page._THEME_CSS  # pyright: ignore[reportPrivateUsage]
  assert ".sft-gear { position: fixed; top: calc(8 * var(--sy)); left: calc(16 * var(--sx)); font-size: calc(30 * var(--st)); }" in css
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    [gear] = user.find(marker="gear").elements
    assert "size" not in gear.props  # Quasar's size prop is an inline font-size the rule can't scale


def test_punch_screens_scale_with_the_screen() -> None:
  # Sized from 1920x1080 mockups, Clock out ran off the 1366x768 clocks' screens (owner, 2026-11-16): widths follow the
  # screen's width, heights its height, text the smaller of the two.
  css = page._THEME_CSS  # pyright: ignore[reportPrivateUsage]
  assert ":root { --sx: calc(100vw / 1920); --sy: calc(100vh / 1080); --st: min(var(--sx), var(--sy)); }" in css
  assert ".sft-button.sft-docked { position: fixed; right: calc(64 * var(--sx)); top: calc(720 * var(--sy)); }" in css


async def test_the_after_punch_screen_lines_up_with_the_menu(controller: KioskController, tmp_path: Path) -> None:
  # The menu's column sits in the page's 1rem padding; the fixed tap layer doesn't, so it pads 16 px more (pt-12 vs pt-8).
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await controller.punch(PunchKind.CLOCK_IN)
    await user.should_see("CLOCKED IN")
    [layer] = user.find(marker="confirm-tap").elements
    assert "pt-12" in layer.classes


def button(user: User, label: str) -> ui.button:
  [found] = user.find(kind=ui.button, content=label).elements
  return found


async def test_a_clocked_out_menu_shows_the_gray_bar_and_clock_in(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see("CLOCKED OUT")
    [bar] = user.find(marker="state-bar").elements
    assert {"sft-state", "sft-state-off"} <= set(bar.classes)
    await user.should_not_see(marker="state-since")
    [week] = user.find(marker="week-line").elements
    assert cast("ui.label", week).text == "40 hr left to 40 hours this week"
    assert "sft-over" not in week.classes
    clock_in = button(user, "Clock in")
    assert {"sft-kind", "sft-kind-in"} <= set(clock_in.classes)
    assert clock_in.props["icon"] == "login"


async def test_a_working_menu_docks_clock_out(controller: KioskController, store: LocalStore, tmp_path: Path) -> None:
  ann_punched(store, (PunchKind.CLOCK_IN, timedelta(hours=2)))
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see("CLOCKED IN")
    assert shown_text(user, "state-since").startswith("since ")
    assert "sft-kind-break" in button(user, "Start break").classes
    assert "sft-kind-lunch" in button(user, "Start lunch").classes
    assert {"sft-kind-out", "sft-docked"} <= set(button(user, "Clock out").classes)


async def test_with_breaks_and_lunches_off_clock_out_is_centred(
  controller: KioskController, clock: Clock, store: LocalStore, tmp_path: Path
) -> None:
  store.set_settings(Settings(breaks_enabled=False, lunches_enabled=False))
  clock.notify_changed({"settings"})
  ann_punched(store, (PunchKind.CLOCK_IN, timedelta(hours=2)))
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see("Clock out")
    classes = set(button(user, "Clock out").classes)
    assert "sft-kind-out" in classes
    assert "sft-docked" not in classes


async def test_a_long_break_shows_hours_and_no_clock_out(controller: KioskController, store: LocalStore, tmp_path: Path) -> None:
  ann_punched(store, (PunchKind.CLOCK_IN, timedelta(hours=3)), (PunchKind.BREAK_START, timedelta(minutes=65)))
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see("ON BREAK")
    assert shown_text(user, "state-since").endswith("· 1 hr 5 min")
    await user.should_see("End break")
    await user.should_not_see("Clock out")


async def test_missing_logo_still_renders(controller: KioskController, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
  async with user_simulation(
    build_root(controller, offline, tz=NY, branding_dir=tmp_path / "missing", on_error=unexpected_error)
  ) as user:
    await user.open("/")
    await user.should_see(text.IDLE_READY)
  assert any("logo" in r.getMessage() for r in caplog.records)


async def test_a_failing_button_reaches_on_error(controller: KioskController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  # The app wires on_error to a fatal shutdown; NiceGUI alone would only log the exception.
  async def broken() -> None:
    raise RuntimeError("store failed")

  monkeypatch.setattr(controller, "use_pin", broken)
  errors: list[Exception] = []
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=errors.append)) as user:
    await user.open("/")
    user.find(kind=ui.button, content=text.USE_PIN).click()
    for _ in range(50):  # the click's handler runs as a NiceGUI background task
      if errors:
        break
      await asyncio.sleep(0.02)
  assert [str(e) for e in errors] == ["store failed"]


async def test_the_whole_idle_screen_wakes_the_reader(
  controller: KioskController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  # R40.2: a tap anywhere, not only on the logo, prompt or button. The layer is fixed over the whole viewport.
  taps: list[None] = []

  async def tap() -> None:
    taps.append(None)

  monkeypatch.setattr(controller, "tap", tap)
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    [layer] = user.find(marker="idle-tap").elements
    assert {"fixed", "inset-0"} <= set(layer.classes)
    user.find(marker="idle-tap").click()
    for _ in range(50):  # the click's handler runs as a NiceGUI background task
      if taps:
        break
      await asyncio.sleep(0.02)
  assert taps == [None]


async def test_a_double_tap_anywhere_ends_the_confirmation(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await controller.punch(PunchKind.CLOCK_IN)
    await user.should_see("Clocked in at")
    [layer] = user.find(marker="confirm-tap").elements
    assert {"fixed", "inset-0"} <= set(layer.classes)
    user.find(marker="confirm-tap").click()
    user.find(marker="confirm-tap").click()
    await user.should_see(text.IDLE_READY)


async def test_the_after_punch_screen_shows_the_new_state(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await controller.punch(PunchKind.CLOCK_IN)
    await user.should_see("CLOCKED IN")
    [bar] = user.find(marker="state-bar").elements
    assert "sft-state-working" in bar.classes
    assert shown_text(user, "state-since").startswith("Clocked in at")
    await user.should_see("Ann Lee")
    assert shown_text(user, "week-line").endswith("left to 40 hours this week")


def shown_text(user: User, marker: str) -> str:
  [label] = user.find(marker=marker).elements
  return cast("ui.label", label).text


async def test_the_reader_line_shows_live_status_and_messages(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(WAITING)
    await user.should_see(marker="reader-ready")
    assert shown_text(user, "reader-status") == "Ready"
    await controller.on_scanner_event(LANDED)
    await user.should_see(marker="reader-scanning")
    assert shown_text(user, "reader-status") == "Keep your finger down"
    await controller.on_scanner_event(DOWN)
    await user.should_see(marker="reader-lift")
    assert shown_text(user, "reader-status") == "Lift your finger"
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see(marker="reader-read")
    assert shown_text(user, "reader-status") == "Lift your finger"
    assert shown_text(user, "reader-message-success") == "Scan successful"
    await controller.on_scanner_event(LIFTED)
    await user.should_see(marker="reader-busy")
    await user.should_not_see(marker="reader-status")
    assert shown_text(user, "reader-message") == "Scan successful", "the message lingers past the live status"


async def test_the_reader_line_says_processing_after_an_early_lift(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    for status in (WAITING, LANDED, DOWN, LIFTED):
      await controller.on_scanner_event(status)
    await user.should_see(marker="reader-processing")
    assert shown_text(user, "reader-status") == "Processing…"


async def test_the_reader_line_shows_on_every_screen(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.on_scanner_event(WAITING)
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see("Ann")
    await user.should_see(marker="reader-ready")
    await controller.cancel()
    await controller.use_pin()
    await user.should_see(text.ENTER_USERNAME)
    await controller.on_scanner_event(ReaderPaused(60.0))
    await user.should_see(marker="reader-paused")
    assert shown_text(user, "reader-status") == "Reader paused"


async def test_the_reader_indicator_says_how_to_wake_a_sleeping_reader(tmp_path: Path) -> None:
  store = LocalStore(tmp_path / "clock.sqlite3")
  clock = Clock(store, instance_id="1", clock_number=1, tz=NY, alert=lambda _s, _b: None)
  await clock.load()  # no business hours: the reader sleeps
  controller = KioskController(clock, RecordingReader(), tz=NY)
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await user.should_see(marker="reader-asleep")
    await user.should_see(text.READER_ASLEEP)
  store.close()


async def test_the_admin_button_is_only_on_an_admins_menu(controller: KioskController, tmp_path: Path) -> None:
  ctl = controller
  async with user_simulation(build_root(ctl, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await ctl.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see("Ann")
    await user.should_not_see(text.ADMIN)
    await ctl.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))
    await user.should_see("Ada")
    user.find(kind=ui.button, content=text.ADMIN).click()
    await user.should_see(text.ADMIN_RECONFIRM)
    await ctl.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))
    await user.should_see(text.ADMIN_MENU)
    user.find(kind=ui.button, content=text.ADD_EMPLOYEE).click()
    await user.should_see(marker="field-first_name")


async def test_typed_form_text_survives_a_finger_touch_and_errors(controller: KioskController, tmp_path: Path) -> None:
  ctl = controller
  async with user_simulation(build_root(ctl, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await ctl.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))
    await ctl.admin()
    await ctl.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))
    await ctl.add_employee()
    await user.should_see(marker="field-first_name")
    user.find(marker="field-phone").type("555-12")
    for _ in range(50):
      if getattr(ctl.screen, "phone", "") == "555-12":
        break
      await asyncio.sleep(0.02)
    phone = next(iter(user.find(marker="field-phone").elements))
    # Review Focus 5: the reader line changes; the form must not be redrawn.
    await ctl.on_scanner_event(LANDED)
    await user.should_see(marker="reader-scanning")
    assert next(iter(user.find(marker="field-phone").elements)) is phone
    user.find(kind=ui.button, content=text.NEXT).click()
    await user.should_see(text.FIRST_NAME_REQUIRED)
    await user.should_see(text.PHONE_INVALID)
    redrawn = next(iter(user.find(marker="field-phone").elements))
    assert cast("ui.input", redrawn).value == "555-12"  # the redraw keeps what was typed


async def test_the_phone_field_masks_its_digits(controller: KioskController, tmp_path: Path) -> None:
  # The browser applies the mask; the backspace sequence is checked by hand on the clock (no real-browser tests).
  ctl = controller
  async with user_simulation(build_root(ctl, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await ctl.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))
    await ctl.admin()
    await ctl.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))
    await ctl.add_employee()
    await user.should_see(marker="field-phone")
    [field] = user.find(marker="field-phone").elements
    assert field.props["mask"] == "(###) ###-####"
    assert field.props["unmasked-value"] is True
    [other] = user.find(marker="field-email").elements
    assert "mask" not in other.props


async def test_the_page_carries_the_cursor_script_and_no_blanket_rule(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    client = await user.open("/")
    head = client._head_html  # pyright: ignore[reportPrivateUsage]  # NiceGUI has no public reader
  assert page.KIOSK_CURSOR in head
  assert 'addStyle("* { cursor: none' not in head  # the old blanket ui.add_css rule


async def press(keyboard: ui.keyboard, code: str, name: str) -> None:
  # Through the element's own handler, as a browser's key event arrives: NiceGUI inspects the page's handler before
  # calling it, so the handler's annotations must resolve at runtime.
  args = {"action": "keydown", "repeat": False, "altKey": False, "ctrlKey": False, "metaKey": False, "shiftKey": False}
  event = GenericEventArguments(sender=keyboard, client=keyboard.client, args=args | {"key": name, "code": code, "location": 0})
  keyboard._handle_key(event)  # pyright: ignore[reportPrivateUsage]
  await asyncio.sleep(0.05)  # the handler runs as a task


async def test_number_row_and_numpad_keys_type_into_the_pin_pad(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    user.find(kind=ui.button, content=text.USE_PIN).click()
    await user.should_see(text.ENTER_USERNAME)
    keyboard = next(iter(user.find(kind=ui.keyboard).elements))
    await press(keyboard, "Digit1", "1")
    await press(keyboard, "Numpad2", "End")  # NumLock off: the key's name isn't a digit, its code still is
    await user.should_see("12")
    await press(keyboard, "NumpadEnter", "Enter")
    await user.should_see(text.ENTER_PIN)


async def test_the_page_keeps_focus_off_buttons(controller: KioskController, tmp_path: Path) -> None:
  # NiceGUI's ui.keyboard drops every key while a button has focus, and a tap focuses the button it lands on.
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    client = await user.open("/")
    head = client._head_html  # pyright: ignore[reportPrivateUsage]
  assert page.NO_BUTTON_FOCUS in head


async def press_held(keyboard: ui.keyboard, code: str, name: str, repeats: int) -> None:
  # A held key: one keydown, then the browser's auto-repeat keydowns.
  for repeat in [False] + [True] * repeats:
    args = {"action": "keydown", "repeat": repeat, "altKey": False, "ctrlKey": False, "metaKey": False, "shiftKey": False}
    event = GenericEventArguments(sender=keyboard, client=keyboard.client, args=args | {"key": name, "code": code, "location": 0})
    keyboard._handle_key(event)  # pyright: ignore[reportPrivateUsage]
    await asyncio.sleep(0.05)


async def test_a_held_backspace_keeps_deleting(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    user.find(kind=ui.button, content=text.USE_PIN).click()
    keyboard = next(iter(user.find(kind=ui.keyboard).elements))
    for d in "123":
      await press(keyboard, f"Digit{d}", d)
    shown = next(iter(user.find(marker="pin-shown").elements))
    assert shown.text == "123"  # pyright: ignore[reportAttributeAccessIssue]
    await press_held(keyboard, "Backspace", "Backspace", repeats=2)
    shown = next(iter(user.find(marker="pin-shown").elements))
    assert shown.text == ""  # pyright: ignore[reportAttributeAccessIssue]  # one delete would leave "12"


async def test_a_cleared_pin_error_keeps_its_line(controller: KioskController, tmp_path: Path) -> None:
  # The next key clears the error; if its line went with it, the keys would shift under the finger typing.
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.use_pin()
    for typed in ("99", "0000"):  # no such username
      for d in typed:
        await controller.digit(d)
      await controller.enter()
    await user.should_see(text.WRONG_PIN)
    await controller.digit("1")
    await user.should_not_see(text.WRONG_PIN)
    assert shown_text(user, "pin-error") == ""


async def test_screen_beat_flips_between_two_colours(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    [beat] = user.find(marker="screen-beat").elements
    for want in ("position: fixed", "left: 0", "top: 0", "width: 4px", "height: 4px", "z-index: 2147483647", "pointer-events: none"):
      prop, value = want.split(": ")
      assert beat.style[prop] == value
    assert beat.style["background"] == page.BEAT_COLOURS[0]
    seen = [beat.style["background"]]
    async with asyncio.timeout(5):
      while len(seen) < 4:  # noqa: PLR2004
        await asyncio.sleep(0.02)
        if beat.style["background"] != seen[-1]:
          seen.append(beat.style["background"])
    assert seen == [page.BEAT_COLOURS[0], page.BEAT_COLOURS[1]] * 2


async def test_the_version_shows_in_the_corner(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await user.should_see(f"v{version('timeclock-system')}")


@pytest.mark.parametrize(
  ("os_release", "suffix"),
  [
    ("ID=fedora\nIMAGE_ID=timeclock-host\nIMAGE_VERSION='0.1.0'\nBUILD_ID=2026-11-09\n", " · host 0.1.0 (Nov 9, 2026)"),
    ("ID=fedora\nIMAGE_ID=timeclock-host\nIMAGE_VERSION=dev\n", " · host dev"),
    ('ID=debian\nVERSION_ID="13"\n', ""),
    (None, ""),
  ],
  ids=["timeclock-host", "no-build-date", "another-host", "not-mounted"],
)
async def test_the_host_version_shows_beside_the_apps(
  controller: KioskController, tmp_path: Path, os_release: str | None, suffix: str
) -> None:
  path = tmp_path / "os-release"
  if os_release is not None:
    path.write_text(os_release, encoding="utf-8")
  root = build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error, host_os_release=path)
  async with user_simulation(root) as user:
    await user.open("/")
    [label] = user.find(marker="version").elements
    assert label.text == f"v{version('timeclock-system')}{suffix}"  # pyright: ignore[reportAttributeAccessIssue]


async def fingerprints_as(controller: KioskController, username: str) -> None:
  await controller.gear()
  await controller.open_fingerprints()
  for typed in (username, "1234"):
    for d in typed:
      await controller.digit(d)
    await controller.enter()


async def test_gear_shows_on_idle_and_menu_only(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await user.should_see(marker="gear")
    user.find(marker="gear").click()
    await user.should_see(text.FINGERPRINTS)
    await user.should_see(text.CANCEL)
    await user.should_not_see(marker="gear")
    await controller.cancel()
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_see("Clock in")
    await user.should_see(marker="gear")
    await controller.cancel()
    await controller.use_pin()
    await user.should_see(text.ENTER_USERNAME)
    await user.should_not_see(marker="gear")


async def test_the_keypad_and_gear_carry_their_touch_classes(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await user.should_see(marker="gear")
    assert all("sft-gear" in e.classes for e in user.find(marker="gear").elements)
    await controller.cancel()
    await controller.use_pin()
    await user.should_see(text.ENTER_USERNAME)
    grids = user.find(ui.grid).elements
    assert grids
    assert all("sft-pad" in e.classes for e in grids)


async def test_buttons_take_their_color_from_the_stylesheet(controller: KioskController, tmp_path: Path) -> None:
  # A Quasar `color` prop paints bg-primary over the `.sft-*` rules; only the flat gear keeps the theme's blue.
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    assert all(e.props.get("color") == "primary" for e in user.find(marker="gear").elements)
    [use_pin] = user.find(kind=ui.button, content=text.USE_PIN).elements
    assert "color" not in use_pin.props
    user.find(kind=ui.button, content=text.USE_PIN).click()
    await user.should_see(text.ENTER_USERNAME)
    [key] = user.find(kind=ui.button, content="1").elements
    assert "color" not in key.props


async def test_the_version_sits_below_the_reader_line(controller: KioskController, tmp_path: Path) -> None:
  # In the very bottom-left corner, the reader line about 12 px above it; both 16 px from the left edge.
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    [label] = user.find(marker="version").elements
    [row] = user.find(marker="reader-indicator").elements
    [icon] = user.find(marker="reader-icon").elements
    assert {"fixed", "bottom-2", "left-4", "text-sm", "opacity-50"} <= set(label.classes)
    assert {"fixed", "bottom-10", "left-4"} <= set(row.classes)
    assert "text-6xl" in icon.classes


@pytest.mark.parametrize(
  ("username", "offered", "absent"),
  [
    ("56", [text.ADD_FINGER], [text.REREGISTER_FINGER, text.REMOVE_FINGER]),
    ("12", [text.REREGISTER_FINGER, text.ADD_FINGER, text.REMOVE_FINGER], []),
    ("78", [text.REREGISTER_FINGER, text.REMOVE_FINGER], [text.ADD_FINGER]),
  ],
)
async def test_fingerprint_actions_offer_only_what_applies(
  controller: KioskController, tmp_path: Path, username: str, offered: list[str], absent: list[str]
) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await fingerprints_as(controller, username)
    await user.should_see(text.CANCEL)
    for label in offered:
      await user.should_see(kind=ui.button, content=label)
    for label in absent:
      await user.should_not_see(kind=ui.button, content=label)


async def test_finger_pick_shows_one_button_per_choice(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await fingerprints_as(controller, "12")
    await user.should_see(kind=ui.button, content=text.ADD_FINGER)
    user.find(kind=ui.button, content=text.ADD_FINGER).click()
    await user.should_see("Admin: approve adding a fingerprint for Ann Lee")  # before the finger is picked
    await user.should_not_see(text.PICK_FINGER["add"])
    await controller.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))
    await user.should_see(text.PICK_FINGER["add"])
    for finger in Finger:
      if finger is Finger.LEFT_INDEX:
        await user.should_not_see(kind=ui.button, content=text.FINGER_LABELS[finger])
      else:
        await user.should_see(kind=ui.button, content=text.FINGER_LABELS[finger])


async def test_approval_prompt_names_the_change(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await fingerprints_as(controller, "12")
    await user.should_see(kind=ui.button, content=text.REMOVE_FINGER)
    user.find(kind=ui.button, content=text.REMOVE_FINGER).click()
    await user.should_see(kind=ui.button, content="Left index")
    user.find(kind=ui.button, content="Left index").click()
    await user.should_see("Admin: approve removing Ann Lee's left index print")
    await user.should_see(text.APPROVE_HOW)
    await user.should_see(kind=ui.button, content=text.USE_PIN)


async def test_app_update_toast_shown_on_idle_and_menu(controller: KioskController, tmp_path: Path) -> None:
  # The host's standby screen puts the banner file up during a deploy's build (standby-screen spec §6.2); only that it's up
  # matters, the toast has the app's own words.
  banner = "A host-worded banner that must not appear."
  (tmp_path / "status").mkdir()
  (tmp_path / "status" / "banner.json").write_text(json.dumps({"text": banner}))
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await user.should_not_see(text.APP_UPDATE_TITLE)
    await controller.tick()
    await user.should_see(text.APP_UPDATE_TITLE)
    await user.should_see(text.APP_UPDATE_DETAIL)
    await user.should_not_see(banner)
    await controller.on_scanner_event(Matched(print_id=ANN_PRINT, employee_id=1))
    await user.should_not_see(text.IDLE_READY)
    await user.should_see(text.APP_UPDATE_TITLE)
    (tmp_path / "status" / "banner.json").unlink()
    await controller.tick()
    await asyncio.sleep(1.2)  # the toast slides away over 0.4 s, on the page's own 0.5 s timer
    await user.should_not_see(text.APP_UPDATE_TITLE)


async def test_host_toast_downloading_window(controller: KioskController, tmp_path: Path) -> None:
  (tmp_path / "status").mkdir()
  (tmp_path / "status" / "host-update.json").write_text(
    json.dumps(
      {"state": "downloading", "done": 312000000, "total": 740000000, "mode": "window", "window_start": "03:00", "at": 1762905600}
    )
  )
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await user.should_not_see(text.HOST_UPDATE_DOWNLOADING)
    await controller.tick()
    await user.should_see(text.HOST_UPDATE_DOWNLOADING)
    await user.should_see("42% · 312 of 740 MB")
    await user.should_see("Installs at the scheduled time, 3:00 AM tonight.")
    await user.should_see(text.IDLE_READY)


async def test_host_toast_downloaded_immediate(controller: KioskController, tmp_path: Path) -> None:
  (tmp_path / "status").mkdir()
  (tmp_path / "status" / "host-update.json").write_text(
    json.dumps(
      {"state": "downloaded", "done": 740000000, "total": 740000000, "mode": "immediate", "window_start": None, "at": 1762905600}
    )
  )
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await controller.tick()
    await user.should_see("System update downloaded")
    await user.should_see("The clock will restart to install it immediately.")
    await user.should_see("740 MB")


# -- registration's screens -----------------------------------------------------------------------------------------

CAL_PRINT = uuid4()  # one of Cal's prints, as a registration's gallery names it
BARS = Bars.bozorth3(Settings())


def scored_press(press_id: int, *, n: int = 40, like_cal: bool = False) -> Press[PressData]:
  """A clean press agreeing with every earlier one; `like_cal` resembles two presses of Cal's print."""
  points = tuple((WINDOW[0] // 2 + d, WINDOW[1] // 2, 0) for k in range(n // 2) for d in (-k - 1, k + 1))
  vs_cal = {CAL_PRINT: (0, 0, 40, 0, 40)} if like_cal else {}
  return Press(
    press_id, n, off_centre(points, *WINDOW), dict.fromkeys(range(press_id), 100), vs_cal, {}, {}, PressData(b"probe", None)
  )


def cals_print(*, careless: bool = False) -> OtherPrint:
  """Cal's left index; a careless one has 3 of its 5 presses agreeing with no other."""
  failing = {0, 1, 2} if careless else set()
  agreement = tuple(tuple(-1 if i == j else 0 if {i, j} & failing else 100 for j in range(PRESSES)) for i in range(PRESSES))
  clean = scored_press(0)
  return OtherPrint(CAL_PRINT, 4, Finger.LEFT_INDEX, ((clean.detail_points, clean.off_centre),) * PRESSES, agreement)


def gallery(*others: OtherPrint) -> RegisterGallery:
  """A register session's gallery as the scanner posts it: the other prints by identity, and the default bars."""
  return RegisterGallery(tuple(OtherRef(o.print_id, o.employee_id, o.finger) for o in others), BARS)


async def pressed(controller: KioskController, p: Press[PressData], *others: OtherPrint) -> None:
  """A press as the scanner posts it: captured, then scored, carrying the `others` it scores the bar against."""
  await controller.on_scanner_event(Captured(p.press_id))
  resembled = {o.print_id: o for o in others if max(p.vs_prints.get(o.print_id, ()), default=-1) >= BARS.resemblance_bar}
  await controller.on_scanner_event(Pressed(replace(p, resembled=resembled)))


async def give_presses(controller: KioskController, others: tuple[OtherPrint, ...] = (), *, like_cal: bool = False) -> None:
  await controller.on_scanner_event(gallery(*others))
  for i in range(PRESSES):
    await pressed(controller, scored_press(i, like_cal=like_cal and i < 2), *others)  # noqa: PLR2004


async def bob_registers(controller: KioskController) -> None:
  """Bob, with no print, logs in by PIN and registers his left index alone."""
  await controller.use_pin()
  for typed in ("56", "1234"):
    for d in typed:
      await controller.digit(d)
    await controller.enter()
  await controller.register()
  await controller.pick_finger(Finger.LEFT_INDEX)


async def ann_reregisters(controller: KioskController) -> None:
  """Ann re-registers her left index; Ada approves by finger."""
  await fingerprints_as(controller, "12")
  await controller.choose_action("replace")
  await controller.pick_finger(Finger.LEFT_INDEX)
  await controller.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))


async def test_registering_counts_replaced_presses_and_shows_advice(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await bob_registers(controller)
    await user.should_see("Press your left index on the reader (0 of 5)")
    await controller.on_scanner_event(gallery())
    for i in range(PRESSES - 1):
      await pressed(controller, scored_press(i))
    await user.should_see("Press your left index on the reader (4 of 5)")
    await user.should_not_see(kind=ui.button, content=text.FORCE_SAVE)
    await pressed(controller, scored_press(PRESSES - 1, n=10))
    await user.should_see("Press your left index on the reader (5 of 6)")
    assert shown_text(user, "register-advice") == "Press your finger flat on the reader"
    await pressed(controller, scored_press(PRESSES, n=10))
    await user.should_see("Press your left index on the reader (6 of 7)")
    await user.should_see(kind=ui.button, content=text.CANCEL)
    user.find(kind=ui.button, content=text.FORCE_SAVE).click()
    await user.should_see(text.APPROVE_FORCE)


async def test_captures_count_on_the_screen(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await bob_registers(controller)
    await controller.on_scanner_event(gallery())
    for i in range(3):
      await controller.on_scanner_event(Captured(i))
    await user.should_see("Press your left index on the reader (3 of 5)")


async def test_checking_after_the_fifth_capture_until_a_replacement(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await bob_registers(controller)
    await controller.on_scanner_event(gallery())
    for i in range(PRESSES - 1):
      await pressed(controller, scored_press(i))
    await controller.on_scanner_event(Captured(PRESSES - 1))
    await user.should_see(text.CHECKING_PRESSES)
    await user.should_not_see("Press your left index on the reader")
    await user.should_not_see(kind=ui.button, content=text.FORCE_SAVE)
    await user.should_see(kind=ui.button, content=text.CANCEL)
    await controller.on_scanner_event(Pressed(scored_press(PRESSES - 1, n=10)))  # replaced: the prompt comes back
    await user.should_see("Press your left index on the reader (5 of 6)")
    assert shown_text(user, "register-advice") == "Press your finger flat on the reader"
    await user.should_not_see(text.CHECKING_PRESSES)
    await user.should_see(kind=ui.button, content=text.FORCE_SAVE)


async def test_too_similar_review_names_the_print(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await ann_reregisters(controller)
    await give_presses(controller, (cals_print(),), like_cal=True)
    await user.should_see("This finger is too similar to Cal Lee's left index to be reliable.")
    await user.should_see(kind=ui.button, content="Allow it")
    await user.should_see(kind=ui.button, content="Reject")
    await user.should_not_see(kind=ui.button, content=text.CANCEL)
    user.find(kind=ui.button, content="Reject").click()
    await user.should_see("This finger wasn't saved. Use another finger.")
    await user.should_see(text.FINGERPRINT_ACTIONS.format(name="Ann Lee"))


async def test_too_similar_alone_names_no_one(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await bob_registers(controller)
    await give_presses(controller, (cals_print(),), like_cal=True)
    await user.should_see("This finger can't be used without an admin.")
    for label in ("Try another finger", "Have an admin check it", text.CANCEL):
      await user.should_see(kind=ui.button, content=label)
    await user.should_not_see("Cal")
    user.find(kind=ui.button, content="Have an admin check it").click()
    await user.should_see(text.APPROVE_SIMILAR)
    await user.should_see(text.APPROVE_HOW)
    await user.should_see(kind=ui.button, content=text.USE_PIN)
    await user.should_not_see("Cal")
    await user.should_not_see("Bob")
    await controller.on_scanner_event(Matched(print_id=ADA_PRINT, employee_id=2))  # the admin steps in and sees who
    await user.should_see("This finger is too similar to Cal Lee's left index to be reliable.")


async def test_try_another_finger_offers_the_others(controller: KioskController, tmp_path: Path) -> None:
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await bob_registers(controller)
    await give_presses(controller, (cals_print(),), like_cal=True)
    await user.should_see(kind=ui.button, content="Try another finger")
    user.find(kind=ui.button, content="Try another finger").click()
    await user.should_see(text.PICK_FINGER[None])
    await user.should_see(kind=ui.button, content="Right index")
    await user.should_not_see(kind=ui.button, content="Left index")


async def test_reregister_advice_shows_on_the_saved_screen(
  controller: KioskController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(controller_module, "alert", lambda *_a, **_kw: None)
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await ann_reregisters(controller)
    await give_presses(controller, (cals_print(careless=True),), like_cal=True)
    await controller.on_scanner_event(Merged(b"ann-new"))
    await user.should_see(text.FINGERPRINT_SAVED)
    assert shown_text(user, "reregister-advice") == "Cal Lee's left index print looks carelessly registered: have them re-register it."


async def test_no_reregister_advice_for_an_employee_alone(
  controller: KioskController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(controller_module, "alert", lambda *_a, **_kw: None)
  async with user_simulation(build_root(controller, offline, tz=NY, branding_dir=tmp_path, on_error=unexpected_error)) as user:
    await user.open("/")
    await bob_registers(controller)
    await give_presses(controller, (cals_print(careless=True),), like_cal=True)
    await controller.on_scanner_event(Merged(b"bob"))
    await user.should_see("Bob Lee")  # his punch menu
    await user.should_not_see("Cal")
    await user.should_not_see(marker="reregister-advice")
