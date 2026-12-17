# Standard library imports
import asyncio
import importlib
import inspect
import sys
import types
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, override
from uuid import uuid4
from zoneinfo import ZoneInfo

# Third party imports
import pytest
import uvicorn
from pydantic import SecretBytes, SecretStr
from timeclock_schema.enums import AfisPrintSource, EmployeeRole, Finger, FingerprintMatcher, ScanResult
from timeclock_schema.models import AfisPrint, AfisScanTemplate, Employee, Fingerprint, Settings
from timeclock_schema.print_rules import SCAN_DAYS, Bars

# First party imports
from timeclock_system.clock import Clock
from timeclock_system.scanner import MatchRules, ScanReport
from timeclock_system.store import LocalStore

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Callable, Iterator
  from pathlib import Path

NY = ZoneInfo("America/New_York")
NEW_MARGIN = 7
NEW_MIN_SCORE = 50
NEW_BAR = 33
NEW_AFIS_BAR = 30.5
NEW_DAYS = 14
NEW_AFIS_MIN = 35.5
NEW_AFIS_MARGIN = 4.0


class FakeReader:
  """Stands in for libfprint, which doesn't exist on Windows."""


class FailingClock(Clock):
  @override
  async def load(self) -> None:
    raise RuntimeError("stored data failed validation")


class FakeScanner:
  """Records the galleries, match rules, registration bars and days the app hands over; every other call does nothing."""

  def __init__(self, *_args: object, **_kwargs: object) -> None:
    self.galleries: list[tuple[object, object, MatchRules, Bars, int]] = []

  def set_gallery(self, prints: object, afis: object, rules: MatchRules, bars: Bars, resemblance_days: int) -> None:
    self.galleries.append((prints, afis, rules, bars, resemblance_days))

  def rules_and_bar(self) -> tuple[int, int, FingerprintMatcher, float, float, float]:
    _, _, r, bars, _ = self.galleries[-1]
    return r.margin, r.min_score, r.matcher, r.afis_min_score, r.afis_margin, bars.resemblance_bar

  def __getattr__(self, _name: str) -> Callable[..., None]:
    return lambda *_a, **_k: None


class FakeSync:
  """Counts wake-ups; never connects."""

  def __init__(self, *_args: object, **_kwargs: object) -> None:
    self.wakes = 0

  def wake(self) -> None:
    self.wakes += 1

  def add_status_listener(self, _cb: object) -> None:
    pass

  async def run(self) -> None:
    await asyncio.Event().wait()


class RecordingClock(Clock):
  instances: ClassVar[list[RecordingClock]] = []

  def __init__(self, *args: Any, **kwargs: Any) -> None:
    super().__init__(*args, **kwargs)
    self.instances.append(self)


@pytest.fixture
def wired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
  """Run serve() with fakes for the hardware and NiceGUI, and capture what it hands to them."""
  yield from serve_with(tmp_path, monkeypatch, {"Clock": FailingClock})


def serve_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patches: dict[str, Any]) -> Iterator[dict[str, Any]]:
  fake_reader_module = types.ModuleType("timeclock_system.fprint_reader")
  fake_reader_module.FprintReader = FakeReader  # pyright: ignore[reportAttributeAccessIssue]
  fake_reader_module.FprintMatching = object  # pyright: ignore[reportAttributeAccessIssue]  # never called: no registration runs
  monkeypatch.setitem(sys.modules, "timeclock_system.fprint_reader", fake_reader_module)
  monkeypatch.delitem(sys.modules, "timeclock_system.app", raising=False)
  app_module = importlib.import_module("timeclock_system.app")
  monkeypatch.setattr(uvicorn.Server, "capture_signals", uvicorn.Server.capture_signals)  # restored after serve() patches it

  settings = types.SimpleNamespace(
    store_path=tmp_path / "clock.sqlite3",
    instance_id="1",
    clock_number=1,
    tz=NY,
    conninfo=lambda: "host=127.0.0.1",
    crash_alerts_dir=tmp_path / "crash",
    heartbeat_path=tmp_path / "heartbeat.txt",
    status_dir=tmp_path / "status",
    branding_dir=tmp_path,
  )
  captured: dict[str, Any] = {"contexts": [], "calls": [], "startup": [], "run": {}}
  monkeypatch.setattr(app_module.ClockSettings, "get_settings", lambda: settings)
  for name, fake in patches.items():
    monkeypatch.setattr(app_module, name, fake)
  monkeypatch.setattr(app_module, "register_crash_alert_writer", lambda _w: captured["calls"].append("writer"))
  monkeypatch.setattr(app_module, "register_for_shutdown", lambda *_a, **_k: None)
  monkeypatch.setattr(app_module, "install_loop_exception_handler", lambda: None)
  monkeypatch.setattr(app_module.app, "on_startup", captured["startup"].append)
  monkeypatch.setattr(app_module.ui, "run", lambda **kwargs: captured["run"].update(kwargs))
  stores: list[LocalStore] = []

  def tracked_store(path: Path) -> LocalStore:
    captured["calls"].append("store")
    stores.append(LocalStore(path))
    return stores[-1]

  monkeypatch.setattr(app_module, "LocalStore", tracked_store)
  app_module.serve("timeclock-system")
  yield captured
  for store in stores:
    store.close()


async def invoke_like_nicegui(handler: Callable[[], object]) -> None:
  # NiceGUI's App.safe_invoke: call it, and run an awaitable result as a background task whose exception it only logs.
  result = handler()
  if inspect.isawaitable(result):
    task = asyncio.ensure_future(result)
    await asyncio.wait([task])
  for _ in range(50):
    await asyncio.sleep(0.01)


async def test_a_failing_startup_shuts_the_clock_down(wired: dict[str, Any]) -> None:
  [startup] = wired["startup"]
  # The running loop's handler stands in for aeth_ext's, which logs, alerts and records a trail.
  asyncio.get_running_loop().set_exception_handler(lambda _loop, context: wired["contexts"].append(context))
  await invoke_like_nicegui(startup)
  [context] = wired["contexts"]
  assert context["message"] == "Startup stopped"
  assert str(context["exception"]) == "stored data failed validation"


@pytest.fixture
def wired_scanner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
  RecordingClock.instances.clear()
  scanner, sync = FakeScanner(), FakeSync()
  scanner_kwargs: dict[str, object] = {}
  patches = {
    "Clock": RecordingClock,
    "Scanner": lambda *_a, **kwargs: scanner_kwargs.update(kwargs) or scanner,
    "DatabaseSync": lambda *_a, **_k: sync,
    "heartbeat_loop": lambda *_a, **_k: asyncio.Event().wait(),
  }
  serving = serve_with(tmp_path, monkeypatch, patches)
  captured = next(serving)
  yield {**captured, "scanner": scanner, "scanner_kwargs": scanner_kwargs, "sync": sync, "clock": RecordingClock.instances[0]}
  next(serving, None)  # runs serve_with's teardown, which closes the store


async def test_a_settings_change_reaches_the_scanner_margin_minimum_and_bar(wired_scanner: dict[str, Any]) -> None:
  [startup] = wired_scanner["startup"]
  await invoke_like_nicegui(startup)
  scanner, clock = wired_scanner["scanner"], wired_scanner["clock"]
  d = Settings()
  assert scanner.rules_and_bar() == (
    d.fingerprint_match_margin,
    d.fingerprint_match_min_score,
    FingerprintMatcher.OLD,
    d.afis_match_min_score,
    d.afis_match_margin,
    d.registration_resemblance_bar,
  )
  assert scanner.galleries[-1][1] == []  # no SourceAFIS prints yet
  assert scanner.galleries[-1][3:] == (Bars.bozorth3(d), d.afis_resemblance_days)
  new = Settings(
    fingerprint_match_margin=NEW_MARGIN,
    fingerprint_match_min_score=NEW_MIN_SCORE,
    registration_resemblance_bar=NEW_BAR,  # not handed over: the SourceAFIS rules judge by the afis_* bars
    afis_resemblance_bar=NEW_AFIS_BAR,
    fingerprint_matcher=FingerprintMatcher.SOURCEAFIS,
    afis_match_min_score=NEW_AFIS_MIN,
    afis_match_margin=NEW_AFIS_MARGIN,
    afis_resemblance_days=NEW_DAYS,
  )
  clock._store.set_settings(new)
  clock.notify_changed({"settings"})
  await invoke_like_nicegui(lambda: None)  # the gallery refresh is a task
  assert scanner.rules_and_bar() == (
    NEW_MARGIN,
    NEW_MIN_SCORE,
    FingerprintMatcher.SOURCEAFIS,
    NEW_AFIS_MIN,
    NEW_AFIS_MARGIN,
    NEW_AFIS_BAR,
  )
  assert scanner.galleries[-1][3:] == (Bars.sourceafis(new), NEW_DAYS)


def test_the_scanner_loads_scans_from_the_clock(wired_scanner: dict[str, Any]) -> None:
  assert wired_scanner["scanner_kwargs"]["scans"] == wired_scanner["clock"].afis_scans


async def test_startup_drops_scan_templates_past_the_retention(wired_scanner: dict[str, Any]) -> None:
  store = wired_scanner["clock"]._store
  at = datetime.now(UTC) - timedelta(days=SCAN_DAYS + 1)
  store.upsert_afis_scan_template(AfisScanTemplate(id=uuid4(), fingerprint_id=uuid4(), employee_id=1, at=at, template=None))
  [startup] = wired_scanner["startup"]
  await invoke_like_nicegui(startup)
  assert store.afis_scan_templates(at - timedelta(days=1)) == []


async def test_a_slow_gallery_read_never_puts_older_settings_back(
  wired_scanner: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
  [startup] = wired_scanner["startup"]
  await invoke_like_nicegui(startup)
  scanner, clock = wired_scanner["scanner"], wired_scanner["clock"]
  release, real_gallery, calls = asyncio.Event(), clock.gallery, [0]

  async def gallery() -> object:
    calls[0] += 1
    if calls[0] == 1:  # the first refresh's read stalls until the settings change has been applied
      await release.wait()
    return await real_gallery()

  monkeypatch.setattr(clock, "gallery", gallery)
  clock.notify_changed({"fingerprints"})
  await invoke_like_nicegui(lambda: None)
  clock._store.set_settings(Settings(fingerprint_match_margin=NEW_MARGIN, fingerprint_match_min_score=NEW_MIN_SCORE))
  clock.notify_changed({"settings"})
  await invoke_like_nicegui(lambda: None)
  release.set()
  await invoke_like_nicegui(lambda: None)
  assert scanner.rules_and_bar()[:2] == (NEW_MARGIN, NEW_MIN_SCORE)


async def test_a_correction_refreshes_the_gallery(wired_scanner: dict[str, Any]) -> None:
  [startup] = wired_scanner["startup"]
  await invoke_like_nicegui(startup)
  scanner, clock = wired_scanner["scanner"], wired_scanner["clock"]
  before = len(scanner.galleries)
  clock.notify_changed({"punch_corrections"})
  await invoke_like_nicegui(lambda: None)  # the gallery refresh is a task
  assert len(scanner.galleries) == before + 1


async def test_a_settled_scan_wakes_the_sync(wired_scanner: dict[str, Any]) -> None:
  [startup] = wired_scanner["startup"]
  await invoke_like_nicegui(startup)
  sync = wired_scanner["sync"]
  before = sync.wakes
  await wired_scanner["clock"].record_scan(ScanReport(ScanResult.NO_MATCH, None, None, (), 15))
  assert sync.wakes == before + 1


async def test_a_screen_error_shuts_the_clock_down(wired: dict[str, Any]) -> None:
  # build_root's on_error; the page test checks that buttons reach it.
  asyncio.get_running_loop().set_exception_handler(lambda _loop, context: wired["contexts"].append(context))
  on_error = wired["run"]["root"].__self__._on_error  # the page object build_root returned the root of
  error = RuntimeError("store failed")
  on_error(error)
  [context] = wired["contexts"]
  assert context["message"] == "Screen action failed"
  assert context["exception"] is error


def test_the_crash_writer_is_registered_before_the_store_opens(wired: dict[str, Any]) -> None:
  assert wired["calls"] == ["writer", "store"]


async def test_an_unreadable_sourceafis_version_does_not_stop_startup(wired_scanner: dict[str, Any]) -> None:
  [startup] = wired_scanner["startup"]
  scanner, clock = wired_scanner["scanner"], wired_scanner["clock"]
  at = datetime(2026, 12, 1, tzinfo=UTC)
  clock._store.replace_table(
    "employees",
    [
      Employee(
        id=1,
        first_name="A",
        last_name="B",
        pin_username="11",
        pin_hash=SecretStr("x"),
        role=EmployeeRole.EMPLOYEE,
        active=True,
        updated_at=at,
      )
    ],
  )
  f = Fingerprint(id=uuid4(), employee_id=1, finger=Finger.LEFT_INDEX, template=SecretBytes(b"t"), registered_at=at, instance_id="1")
  clock._store.insert_fingerprint(f, origin="db")
  clock._store.upsert_db_afis_print(
    AfisPrint(
      id=uuid4(),
      fingerprint_id=f.id,
      templates=(SecretBytes(b"not a template"),),
      source=AfisPrintSource.REGISTRATION,
      active=True,
      built_at=at,
      instance_id="1",
    )
  )
  asyncio.get_running_loop().set_exception_handler(lambda _loop, context: wired_scanner["contexts"].append(context))
  await invoke_like_nicegui(startup)
  assert wired_scanner["contexts"] == []
  prints, afis, *_ = scanner.galleries[-1]
  assert [p.print_id for p in prints] == [f.id]
  assert afis == []  # the old matcher covers the finger
