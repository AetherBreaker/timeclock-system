"""Tests for the scanner thread, driven by a scripted FakeReader."""

# Standard library imports
import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

# Third party imports
import pytest
from timeclock_afis import Cancelled
from timeclock_schema.enums import Finger, FingerprintMatcher, MatcherName, ScanResult
from timeclock_schema.models import Settings
from timeclock_schema.print_rules import Bars, OtherPrint, OtherRef, Press, off_centre

# First party imports
from timeclock_system import scanner as scanner_module
from timeclock_system.afis import AfisAnswer, AfisGalleryPrint, AfisScan, ScanImage
from timeclock_system.afis_scoring import AfisScoringSession
from timeclock_system.matching import WINDOW, CancelToken, GalleryPrint, PressData, ScoringSession
from timeclock_system.scanner import (
  AfisAnswered,
  Capture,
  Captured,
  EnrollFailed,
  FingerStatus,
  Matched,
  MatchRules,
  Merged,
  NoMatch,
  Pressed,
  PressRetry,
  ReaderFailure,
  ReaderGone,
  ReaderMode,
  ReaderPaused,
  ReaderTooHot,
  RegisterGallery,
  Retry,
  RetryScan,
  ScanCancelled,
  Scanner,
  ScannerEvent,
  ScannerTimings,
  ScoredPrint,
)

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Callable, Iterator, Mapping, Sequence

  # Third party imports
  from timeclock_afis import Cancel, Template

  # First party imports
  from timeclock_system.matching import Minutiae

WAIT = 2.0
TICK = 0.02  # a wait on Windows can return up to a timer tick (~16 ms) early by time.monotonic()
BLOCK = object()  # identify/capture outcome: block until the token is cancelled, then raise ScanCancelled
ONE_PRESS: tuple[Minutiae, ...] = (((1, 2, 3),),)  # what the fake decodes a template it wasn't given into


@dataclass(frozen=True)
class Status:
  """Identify script entry: call on_status with these flags, then take the next entry."""

  present: bool
  waiting: bool


@dataclass(frozen=True)
class Early:
  """Identify script entry: report this capture through on_result (libfprint's match callback), then take the next entry."""

  capture: Capture


@dataclass(frozen=True)
class Do:
  """Identify script entry: call this, then take the next entry."""

  action: Callable[[], None]


type Outcome = Capture | Exception | object


class FakeToken:
  def __init__(self) -> None:
    self.event = threading.Event()

  def cancel(self) -> None:
    self.event.set()


class FakeReader:
  """Scripted reader; every call is recorded in `calls` as (name, monotonic time, detail), and in `history` as (name, detail)."""

  def __init__(
    self,
    script: Sequence[Outcome] = (),
    *,
    default: Outcome = BLOCK,
    captures: Sequence[Outcome] = (),
    merge_error: Exception | None = None,
  ) -> None:
    """`script` drives identify and `captures` drives capture, each falling back to `default`.

    `merge` joins its presses with b"+" unless `merge_error` is set.
    """
    self.script: deque[Outcome] = deque(script)
    self.default = default
    self.captures: deque[Outcome] = deque(captures)
    self.merge_error = merge_error
    self.calls: queue.Queue[tuple[str, float, object]] = queue.Queue()
    self.history: list[tuple[str, object]] = []

  def _record(self, name: str, detail: object = None) -> None:
    self.history.append((name, detail))
    self.calls.put((name, time.monotonic(), detail))

  def _play(
    self,
    script: deque[Outcome],
    cancel: CancelToken,
    on_status: Callable[[FingerStatus], None],
    on_result: Callable[[Capture], None] | None = None,
  ) -> object:
    """Run `script`'s entries up to its next outcome; return it, or raise it (BLOCK: once cancelled)."""
    assert isinstance(cancel, FakeToken)
    while True:
      outcome = script.popleft() if script else self.default
      if isinstance(outcome, Status):
        on_status(FingerStatus(outcome.present, outcome.waiting))
      elif isinstance(outcome, Do):
        outcome.action()
      elif isinstance(outcome, Early):
        assert on_result is not None, "Early is an identify entry"
        on_result(outcome.capture)
      else:
        break
    if outcome is BLOCK:
      cancel.event.wait()
      raise ScanCancelled
    if isinstance(outcome, Exception):
      raise outcome
    return outcome

  def new_cancel(self) -> FakeToken:
    return FakeToken()

  def open(self) -> None:
    self._record("open")

  def close(self) -> None:
    self._record("close")

  def identify(
    self,
    gallery: Sequence[GalleryPrint],
    cancel: CancelToken,
    on_status: Callable[[FingerStatus], None],
    on_result: Callable[[Capture], None],
  ) -> Capture:
    self._record("identify", tuple(gallery))
    try:
      outcome = self._play(self.script, cancel, on_status, on_result)
      assert isinstance(outcome, Capture)
      return outcome
    finally:
      self._record("identify_end")

  def capture(self, cancel: CancelToken, on_status: Callable[[FingerStatus], None]) -> tuple[bytes, ScanImage | None]:
    self._record("capture")
    try:
      outcome = self._play(self.captures, cancel, on_status)
      assert isinstance(outcome, bytes)
      return outcome, ScanImage(b"image-" + outcome, 2, 3)
    finally:
      self._record("capture_end")

  def merge(self, presses: Sequence[bytes]) -> bytes:
    self._record("merge", tuple(presses))
    if self.merge_error is not None:
      raise self.merge_error
    return b"+".join(presses)

  def next_call(self, name: str, timeout: float = WAIT) -> tuple[float, object]:
    """Wait for the next call named `name`, skipping others."""
    deadline = time.monotonic() + timeout
    while True:
      got, at, detail = self.calls.get(timeout=max(0.0, deadline - time.monotonic()))
      if got == name:
        return at, detail

  def drain(self) -> list[str]:
    names: list[str] = []
    while True:
      try:
        names.append(self.calls.get_nowait()[0])
      except queue.Empty:
        return names


class FakeMatching:
  """Registration's matcher, called from the matcher threads, with a gate to hold its scores back.

  `presses` decodes from `decoded` (else `ONE_PRESS`); `score` returns from `scores` per (press, index, other) (else a 0
  per press of `other`). While `gate` is clear, `score` waits for it, or for its cancel (then raises ScanCancelled, counted in `cancelled`).
  `error`, when set, is raised by every call.
  """

  def __init__(
    self,
    *,
    decoded: Mapping[bytes, tuple[Minutiae, ...]] | None = None,
    scores: Mapping[tuple[bytes, int, bytes], tuple[int, ...]] | None = None,
  ) -> None:
    self.decoded = dict(decoded or {})
    self.scores = dict(scores or {})
    self.gate = threading.Event()
    self.gate.set()
    self.error: Exception | None = None
    self.calls: list[tuple[str, object]] = []
    self.cancelled = 0
    self._lock = threading.Lock()

  def new_cancel(self) -> FakeToken:
    return FakeToken()

  def presses(self, template: bytes) -> tuple[Minutiae, ...]:
    with self._lock:
      self.calls.append(("presses", template))
    if self.error is not None:
      raise self.error
    return self.decoded.get(template, ONE_PRESS)

  def score(self, press: bytes, index: int, other: bytes, cancel: CancelToken) -> tuple[int, ...]:
    assert isinstance(cancel, FakeToken)
    with self._lock:
      self.calls.append(("score", (press, index, other)))
    while not self.gate.wait(0.01):
      if cancel.event.is_set():
        with self._lock:
          self.cancelled += 1
        raise ScanCancelled
    if self.error is not None:
      raise self.error
    return self.scores.get((press, index, other), (0,) * len(self.decoded.get(other, ONE_PRESS)))


class FakeAfisScorer:
  """SourceAFIS's scoring, scripted: every gallery print gets its score in `scores` (else 0.0); None scores nothing.

  Each call's image is recorded in `images`. While `gate` is clear a call blocks on it (the fixture sets it at teardown),
  or until its stop, then raises `Cancelled` as SourceAFIS does.
  """

  def __init__(self, scores: Mapping[UUID, float] | None = None) -> None:
    self.scores = scores if scores is not None else {}
    self.fail = False
    self.error: BaseException | None = None  # raised by every call
    self.images: list[ScanImage] = []
    self.gate = threading.Event()
    self.gate.set()

  def score(self, image: ScanImage, gallery: Sequence[AfisGalleryPrint], cancel: Cancel) -> dict[UUID, float] | None:
    self.images.append(image)
    while not self.gate.wait(0.01):
      if cancel.cancelled:
        raise Cancelled
    if self.error is not None:
      raise self.error
    return None if self.fail else {p.print_id: self.scores.get(p.print_id, 0.0) for p in gallery}


class Harness:
  def __init__(
    self,
    reader: FakeReader,
    matching: FakeMatching,
    timings: ScannerTimings,
    hooked: queue.Queue[BaseException | None],
    afis: FakeAfisScorer,
    *,
    scans: Callable[[int], Sequence[AfisScan]],
  ) -> None:
    self.reader = reader
    self.matching = matching
    self.afis = afis
    self.events: queue.Queue[ScannerEvent] = queue.Queue()
    self.answers: queue.Queue[AfisAnswered] = queue.Queue()  # kept apart, so the other tests read the events they did
    self.posted: list[ScannerEvent] = []  # every event in posting order
    self.held: list[ScannerEvent] = []  # events `of` passed over, for `event` and later `of` calls
    self.hooked = hooked  # what reached threading.excepthook
    self.scanner = Scanner(reader, self._post, matching=matching, timings=timings, afis=afis, scans=scans)

  def _post(self, ev: ScannerEvent) -> None:
    self.posted.append(ev)
    if isinstance(ev, AfisAnswered):
      self.answers.put(ev)
    else:
      self.events.put(ev)

  def answer(self) -> AfisAnswered:
    return self.answers.get(timeout=WAIT)

  def event(self) -> ScannerEvent:
    return self.held.pop(0) if self.held else self.events.get(timeout=WAIT)

  def of[E](self, kind: type[E]) -> E:
    """The next event of `kind`: a press's results arrive from the matcher threads, between the scanner thread's events."""
    for i, ev in enumerate(self.held):
      if isinstance(ev, kind):
        del self.held[i]
        return ev
    while not isinstance(ev := self.events.get(timeout=WAIT), kind):
      self.held.append(ev)
    return ev

  def no_event(self, within: float) -> None:
    assert self.held == []
    with pytest.raises(queue.Empty):
      self.events.get(timeout=within)


A, A2, B = uuid4(), uuid4(), uuid4()
DEFAULT_TIMINGS = ScannerTimings()
GALLERY = [
  GalleryPrint(A, 1, b"ta", Finger.RIGHT_THUMB),
  GalleryPrint(A2, 1, b"ta2", Finger.LEFT_INDEX),
  GalleryPrint(B, 2, b"tb", Finger.RIGHT_THUMB),
]
TEMPLATE_A, TEMPLATE_B = cast("Template", object()), cast("Template", object())  # the fake scorer never reads them
AFIS_GALLERY = (  # A2 is uncovered
  AfisGalleryPrint(A, 1, Finger.RIGHT_THUMB, (TEMPLATE_A,)),
  AfisGalleryPrint(B, 2, Finger.RIGHT_THUMB, (TEMPLATE_B,)),
)
MARGIN = 15
MIN_SCORE = 45
BAR = 40  # the resemblance bar
DAYS = Settings().afis_resemblance_days
PROBE = b"probe-bytes"
IMAGE = ScanImage(b"pixels", 2, 3)


def rules(margin: int, min_score: int, matcher: FingerprintMatcher = FingerprintMatcher.OLD) -> MatchRules:
  return MatchRules(margin, min_score, matcher, 40.0, 0.0)


def bars(resemblance_bar: int = BAR) -> Bars:
  """The bozorth3 bars, with this resemblance bar."""
  return Bars.bozorth3(Settings(registration_resemblance_bar=resemblance_bar))


def cap(match: UUID | None, *scores: tuple[UUID, int]) -> Capture:
  """A capture with a probe and image; scores in the order given."""
  return Capture(match, scores, PROBE, IMAGE)


HIT_A = cap(A, (A, 80), (B, 20))
HIT_B = cap(B, (B, 80), (A, 20))
MISS = cap(None, (A, 30), (B, 25))


def matched(event: ScannerEvent, print_id: UUID) -> Matched:
  assert isinstance(event, Matched)
  assert event.print_id == print_id
  return event


def no_match(event: ScannerEvent) -> NoMatch:
  assert isinstance(event, NoMatch)
  return event


@pytest.fixture
def make(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Harness]]:
  """Build and start a scanner in `mode` (REGISTER for `registrant` if given) with GALLERY; on teardown stop it and check no threads leak.

  The matcher threads count: stop must end a registration's scoring.
  """
  harnesses: list[Harness] = []
  hooked: queue.Queue[BaseException | None] = queue.Queue()
  monkeypatch.setattr(threading, "excepthook", lambda args: hooked.put(args.exc_value))

  def build(
    reader: FakeReader,
    timings: ScannerTimings = DEFAULT_TIMINGS,
    *,
    mode: ReaderMode = ReaderMode.READY,
    margin: int = MARGIN,
    registrant: int | None = None,
    min_score: int = MIN_SCORE,
    matching: FakeMatching | None = None,
    bar: int = BAR,
    matcher: FingerprintMatcher = FingerprintMatcher.OLD,
    afis: FakeAfisScorer | None = None,
    scans: Callable[[int], Sequence[AfisScan]] = lambda _days: (),
  ) -> Harness:
    harness = Harness(reader, matching or FakeMatching(), timings, hooked, afis or FakeAfisScorer(), scans=scans)
    harness.scanner.set_gallery(GALLERY, AFIS_GALLERY, rules(margin, min_score, matcher), bars(bar), DAYS)
    if registrant is None:
      harness.scanner.set_mode(mode)
    else:
      harness.scanner.register(registrant)
    harness.scanner.start()
    harnesses.append(harness)
    return harness

  yield build
  for harness in harnesses:
    harness.afis.gate.set()
    harness.scanner.stop()
  for thread in threading.enumerate():
    if thread.name in {"scanner", "afis"} or thread.name.startswith("matcher") or isinstance(thread, threading.Timer):
      thread.join(WAIT)
      assert not thread.is_alive(), thread


PAUSE = ScannerTimings(finger_off_pause=0.3)
SLOW = ScannerTimings(finger_off_pause=10.0)  # a pause no test waits out
HELD = Status(present=True, waiting=False)  # a finger down, its image taken: the call returns before its lift


def test_ready_rearms_at_once_after_a_scan(make: Callable[..., Harness]) -> None:
  # identify returns after the lift, so no pause before the next scan (owner, 2026-11-17: no delay for any scan).
  h = make(FakeReader([Status(present=True, waiting=False), Early(HIT_A), Status(present=False, waiting=False), HIT_A, HIT_B]), SLOW)
  first_end, _ = h.reader.next_call("identify_end")
  second_start, _ = h.reader.next_call("identify", timeout=1.0)
  assert second_start - first_end < 0.5  # noqa: PLR2004


def test_a_cancel_after_the_lift_rearms_at_once(make: Callable[..., Harness]) -> None:
  # The finger already lifted when the gallery change cut the call short: nothing rests to be read again.
  h = make(FakeReader([Status(present=True, waiting=False), Early(HIT_A), Status(present=False, waiting=False), BLOCK]), SLOW)
  h.reader.next_call("identify")
  matched(h.of(Matched), A)
  cancelled = time.monotonic()
  h.scanner.set_gallery(GALLERY[1:], AFIS_GALLERY, rules(MARGIN, MIN_SCORE), bars(), DAYS)
  started, _ = h.reader.next_call("identify", timeout=1.0)
  assert started - cancelled < 0.5  # noqa: PLR2004


def test_a_mode_change_ends_the_pause(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([HIT_A]), ScannerTimings(finger_off_pause=10.0))
  matched(h.event(), A)
  h.scanner.set_mode(ReaderMode.CLOSED)
  h.reader.next_call("close", timeout=1.0)


def test_no_match_posts_no_match(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([MISS]))
  no_match(h.event())


def test_retry_posts_retry_and_pauses(make: Callable[..., Harness]) -> None:
  timings = ScannerTimings(retry_pause=0.2)
  h = make(FakeReader([RetryScan("Center your finger")]), timings)
  first, _ = h.reader.next_call("identify")
  retry = h.event()
  assert isinstance(retry, Retry)
  assert retry.message == "Center your finger"
  second, _ = h.reader.next_call("identify")
  assert second - first >= timings.retry_pause - TICK


def test_failures_back_off_instead_of_spinning(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(default=ReaderFailure("usb error")), ScannerTimings(backoff_start=0.01, backoff_max=0.04))
  time.sleep(0.5)
  # 0.01 + 0.02 + 0.04 + 0.04 … fits about 14 attempts in 0.5 s; a spin would make thousands.
  assert 1 <= h.reader.drain().count("identify") < 20  # noqa: PLR2004
  h.no_event(0.0)


def test_a_failure_streak_is_logged_once(make: Callable[..., Harness], caplog: pytest.LogCaptureFixture) -> None:
  caplog.set_level(logging.WARNING, logger="timeclock_system.scanner")
  h = make(FakeReader(default=ReaderFailure("usb error")), ScannerTimings(backoff_start=0.01, backoff_max=0.04))
  time.sleep(0.3)
  h.scanner.stop()
  warnings = [r.getMessage() for r in caplog.records if r.name == "timeclock_system.scanner"]
  assert len(warnings) == 1
  assert "usb error" in warnings[0]


def test_a_reader_failing_past_the_limit_is_fatal(make: Callable[..., Harness]) -> None:
  # §2's anti-goal: a reader that silently stops working while the screen still looks ready.
  h = make(FakeReader(default=ReaderFailure("usb error")), ScannerTimings(backoff_start=0.01, backoff_max=0.04, failure_limit=0.2))
  assert "usb error" in str(h.hooked.get(timeout=WAIT))


def test_a_capture_ends_the_failure_streak(make: Callable[..., Harness]) -> None:
  failure = ReaderFailure("usb error")
  timings = ScannerTimings(backoff_start=0.05, backoff_max=0.05, failure_limit=0.25, finger_off_pause=0.01)
  h = make(FakeReader([failure] * 4 + [MISS] + [failure] * 4, default=BLOCK), timings)
  no_match(h.event())
  # Each streak spans about 0.15 s, under the limit; counted as one streak, the failures would span about 0.4 s.
  with pytest.raises(queue.Empty):
    h.hooked.get(timeout=0.5)


def test_too_hot_posts_paused_alerts_and_pauses_long(make: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch) -> None:
  alerts: list[str] = []
  monkeypatch.setattr(scanner_module, "alert", lambda reason, *_a, **_k: alerts.append(reason))
  timings = ScannerTimings(too_hot_pause=0.3, retry_pause=0.01)
  h = make(FakeReader([ReaderTooHot()]), timings)
  first, _ = h.reader.next_call("identify")
  assert h.event() == ReaderPaused(timings.too_hot_pause)
  assert alerts == ["Fingerprint reader paused itself (too hot)"]  # the patch should make this impossible (§7)
  second, _ = h.reader.next_call("identify")
  assert second - first >= timings.too_hot_pause - TICK


def test_reader_gone_reaches_threading_excepthook_and_stops(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([ReaderGone("reader unplugged")]))
  gone = h.hooked.get(timeout=WAIT)
  assert isinstance(gone, ReaderGone)
  assert str(gone) == "reader unplugged"
  scanner_threads = [t for t in threading.enumerate() if t.name == "scanner"]
  for thread in scanner_threads:
    thread.join(WAIT)
  assert not any(t.is_alive() for t in scanner_threads)
  assert h.reader.drain().count("identify") == 1


def test_a_code_bug_reaches_threading_excepthook(make: Callable[..., Harness]) -> None:
  # aeth_ext's threading.excepthook alerts with the traceback.
  h = make(FakeReader([RuntimeError("a bug")]))
  assert isinstance(h.hooked.get(timeout=WAIT), RuntimeError)


def test_closed_mode_closes_the_reader(make: Callable[..., Harness]) -> None:
  h = make(FakeReader())
  h.reader.next_call("identify")
  h.scanner.set_mode(ReaderMode.CLOSED)
  h.reader.next_call("close")
  time.sleep(0.2)
  assert "identify" not in h.reader.drain()
  assert h.scanner.mode is ReaderMode.CLOSED


def test_mode_change_cancels_a_waiting_identify(make: Callable[..., Harness]) -> None:
  h = make(FakeReader())
  h.reader.next_call("identify")
  changed = time.monotonic()
  h.scanner.set_mode(ReaderMode.CLOSED)
  ended, _ = h.reader.next_call("identify_end")
  assert ended - changed < 0.5  # noqa: PLR2004


def test_rearms_every_rearm_period(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(), ScannerTimings(rearm_every=0.1))
  time.sleep(0.5)
  assert h.reader.drain().count("identify") >= 3  # noqa: PLR2004
  h.no_event(0.0)


def test_busy_seconds_reports_a_running_call(make: Callable[..., Harness]) -> None:
  h = make(FakeReader())
  h.reader.next_call("identify")
  time.sleep(0.2)
  assert h.scanner.busy_seconds() > 0.15  # noqa: PLR2004
  h.scanner.set_mode(ReaderMode.CLOSED)
  h.reader.next_call("close")
  deadline = time.monotonic() + WAIT
  while h.scanner.busy_seconds() != 0.0 and time.monotonic() < deadline:
    time.sleep(0.01)
  assert h.scanner.busy_seconds() == 0.0


def test_set_gallery_restarts_identify_with_the_new_gallery(make: Callable[..., Harness]) -> None:
  h = make(FakeReader())
  _, gallery = h.reader.next_call("identify")
  assert gallery == tuple(GALLERY)
  h.scanner.set_gallery(GALLERY[1:], AFIS_GALLERY, rules(MARGIN, MIN_SCORE), bars(), DAYS)
  _, gallery = h.reader.next_call("identify")
  assert gallery == tuple(GALLERY[1:])
  h.no_event(0.0)


def test_set_gallery_with_an_equal_gallery_does_not_restart(make: Callable[..., Harness]) -> None:
  # Every echoed punch rebuilds the gallery; an unchanged one must not cut a capture in progress (R6).
  h = make(FakeReader())
  h.reader.next_call("identify")
  h.scanner.set_gallery(
    [GalleryPrint(p.print_id, p.employee_id, p.template, p.finger) for p in GALLERY],
    AFIS_GALLERY,
    rules(MARGIN, MIN_SCORE),
    bars(),
    DAYS,
  )
  with pytest.raises(queue.Empty):
    h.reader.next_call("identify_end", timeout=0.3)


def test_set_gallery_with_a_reordered_gallery_applies_from_the_next_identify(make: Callable[..., Harness]) -> None:
  # Every punch moves its employee first. A restart for that alone can land while libfprint is still starting the reader,
  # where the cancel is dropped and the call waits for the next press (main-warehouse, 2026-11-05).
  h = make(FakeReader(), ScannerTimings(rearm_every=0.5))
  h.reader.next_call("identify")
  h.scanner.set_gallery(GALLERY[::-1], AFIS_GALLERY, rules(MARGIN, MIN_SCORE), bars(), DAYS)
  with pytest.raises(queue.Empty):
    h.reader.next_call("identify_end", timeout=0.3)
  _, gallery = h.reader.next_call("identify")  # after the re-arm
  assert gallery == tuple(GALLERY[::-1])


def test_finger_status_is_posted_then_cleared_when_the_call_ends(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([Status(present=True, waiting=False), HIT_A]))
  assert h.event() == FingerStatus(present=True, waiting=False)
  assert h.event() == FingerStatus(present=False, waiting=False)
  matched(h.event(), A)


def test_a_call_that_reports_no_status_clears_nothing(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([HIT_A]))
  matched(h.event(), A)
  h.no_event(0.3)


def test_an_early_result_is_posted_once(make: Callable[..., Harness]) -> None:
  # The login result arrives while the finger is down; identify returns only after the lift.
  h = make(FakeReader([Status(present=True, waiting=False), Early(HIT_A), HIT_A]))
  assert h.event() == FingerStatus(present=True, waiting=False)
  matched(h.event(), A)
  assert h.event() == FingerStatus(present=False, waiting=False)
  h.no_event(0.3)


def test_an_early_no_match_is_posted_once(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([Early(MISS), MISS]))
  no_match(h.event())
  h.no_event(0.3)


def test_a_cancel_after_an_early_result_is_no_failure_and_still_pauses(make: Callable[..., Harness]) -> None:
  # Review Focus 1: a finger resting after a match until the call is cancelled isn't read again at once.
  h = make(FakeReader([HELD, Early(HIT_A), BLOCK]), ScannerTimings(finger_off_pause=0.3))
  h.reader.next_call("identify")
  matched(h.of(Matched), A)
  cancelled = time.monotonic()
  # Cancels the call still waiting for the lift.
  h.scanner.set_gallery(GALLERY[1:], AFIS_GALLERY, rules(MARGIN, MIN_SCORE), bars(), DAYS)
  started, _ = h.reader.next_call("identify")
  assert started - cancelled >= 0.3 - TICK
  # The finger down, then cleared: the cancelled call never reported its lift.
  assert [h.event(), h.event()] == [FingerStatus(present=True, waiting=False), FingerStatus(present=False, waiting=False)]
  h.no_event(0.0)


def test_a_mode_change_after_an_early_result_posts_nothing_more(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([Early(HIT_A), BLOCK], captures=[b"p0"]), PAUSE)
  matched(h.event(), A)
  h.scanner.register(1)
  gallery_of(h.event())
  assert h.event() == Captured(0)
  assert h.of(Pressed).press.payload.probe == b"p0"


def test_a_mode_change_after_an_early_result_waits_out_the_pause(make: Callable[..., Harness]) -> None:
  # An admin's approving finger may still be down: registering at once would read it as the new print's first press.
  h = make(FakeReader([HELD, Early(HIT_A), BLOCK]), PAUSE)
  matched(h.of(Matched), A)
  changed = time.monotonic()
  h.scanner.register(1)
  started, _ = h.reader.next_call("capture")
  assert started - changed >= PAUSE.finger_off_pause - TICK


def test_stop_ends_the_pause_after_an_early_result(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([HELD, Early(HIT_A), BLOCK]), SLOW)
  matched(h.of(Matched), A)
  h.scanner.set_mode(ReaderMode.CLOSED)  # cancels the call; the pause that follows ignores mode changes
  [thread] = [t for t in threading.enumerate() if t.name == "scanner"]
  h.scanner.stop()
  thread.join(1.0)
  assert not thread.is_alive()


FAST = ScannerTimings(finger_off_pause=0.01, retry_pause=0.01)
TB: tuple[Minutiae, ...] = (((1, 1, 1),), ((2, 2, 2),))  # B's print, two presses
B_OWN = {(b"tb", 0, b"tb"): (99, 30), (b"tb", 1, b"tb"): (45, 99)}  # B's presses against each other
B_REF = OtherRef(B, 2, Finger.RIGHT_THUMB)
# Each press measured as a registration's is; agreement: the higher direction, -1 on itself.
B_OTHER = OtherPrint(B, 2, Finger.RIGHT_THUMB, tuple((len(m), off_centre(m, *WINDOW)) for m in TB), ((-1, 45), (45, -1)))
M0, M1, M2 = ((10, 10, 0),), ((20, 20, 0),), ((30, 30, 0),)


def scored(
  press_id: int,
  minutiae: Minutiae,
  probe: bytes,
  vs_session: dict[int, int],
  vs_prints: dict[UUID, tuple[int, ...]],
  *,
  resembled: dict[UUID, OtherPrint] | None = None,
) -> Press[PressData]:
  """A press as the bozorth3 scoring delivers it: measured from `minutiae`, no scan scores, the fake reader's image for `probe`."""
  data = PressData(probe, ScanImage(b"image-" + probe, 2, 3))
  return Press(press_id, len(minutiae), off_centre(minutiae, *WINDOW), vs_session, vs_prints, {}, resembled or {}, data)


def gallery_of(event: ScannerEvent) -> RegisterGallery:
  assert isinstance(event, RegisterGallery)
  return event


def eventually(predicate: Callable[[], bool]) -> None:
  deadline = time.monotonic() + WAIT
  while not predicate():
    assert time.monotonic() < deadline, "never happened"
    time.sleep(0.01)


def no_matcher_threads() -> bool:
  return not any(t.name.startswith("matcher") for t in threading.enumerate())


def test_register_posts_refs_without_scoring(make: Callable[..., Harness]) -> None:
  # Employee 1's own prints (A, A2) are nobody else's; nothing is decoded or scored before a press is made.
  h = make(FakeReader(), FAST, registrant=1)
  assert h.event() == RegisterGallery((B_REF,), bars())
  h.reader.next_call("capture")
  assert h.matching.calls == []
  assert no_matcher_threads()


def test_set_gallery_carries_the_bars(make: Callable[..., Harness]) -> None:
  # A press scoring 50 against B resembles it at the default bar of 40, not at 55.
  matching = FakeMatching(decoded={b"tb": TB}, scores={**B_OWN, (b"p0", 0, b"tb"): (50, 0)})
  h = make(FakeReader(captures=[b"p0"]), FAST, registrant=1, matching=matching, bar=55)
  assert h.event() == RegisterGallery((B_REF,), bars(55))
  assert h.of(Pressed).press.resembled == {}


def test_press_carries_its_image(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(captures=[b"p0"]), FAST, registrant=1)
  gallery_of(h.event())
  assert h.of(Pressed).press.payload == PressData(b"p0", ScanImage(b"image-p0", 2, 3))


A_REF, A2_REF = OtherRef(A, 1, Finger.RIGHT_THUMB), OtherRef(A2, 1, Finger.LEFT_INDEX)
# Employee 2's others: A and A2 in the bozorth3 gallery, only A in SourceAFIS's (A2 is uncovered).
OLD_OTHERS, AFIS_OTHERS = (A_REF, A2_REF), (A_REF,)


def scoring_of(h: Harness) -> object:
  return h.scanner._scoring  # pyright: ignore[reportPrivateUsage]  # which scoring a session runs is what's under test


def test_sourceafis_registration_uses_afis_scoring(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(captures=[b"p0"]), FAST, registrant=2, matcher=FingerprintMatcher.SOURCEAFIS)
  assert gallery_of(h.event()).others == AFIS_OTHERS
  assert isinstance(scoring_of(h), AfisScoringSession)
  press = h.of(Pressed).press  # the fake reader's 2x3 image makes no template: no scores, nothing for bozorth3 (D12)
  assert (press.detail_points, press.vs_prints) == (0, {})
  assert h.matching.calls == []


def test_old_registration_uses_bozorth3_scoring(make: Callable[..., Harness]) -> None:
  loads: list[int] = []
  h = make(FakeReader(captures=[b"p0"]), FAST, registrant=2, scans=lambda days: loads.append(days) or [])
  assert gallery_of(h.event()).others == OLD_OTHERS
  assert isinstance(scoring_of(h), ScoringSession)
  assert h.of(Pressed).press.vs_prints == {A: (0,), A2: (0,)}
  assert loads == []  # bozorth3 scores no scans


def test_scans_loaded_with_the_days_and_filtered_to_other_covered_fingers(
  make: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
  made: list[tuple[tuple[AfisGalleryPrint, ...], tuple[AfisScan, ...]]] = []
  real = scanner_module.AfisScoringSession

  def spy(others: Sequence[AfisGalleryPrint], scans: Sequence[AfisScan], *args: Any, **kwargs: Any) -> AfisScoringSession:
    made.append((tuple(others), tuple(scans)))
    return real(others, scans, *args, **kwargs)

  monkeypatch.setattr(scanner_module, "AfisScoringSession", spy)
  # Registrant 1's own covered and uncovered fingers, B (another employee's, covered) and a finger no gallery holds.
  own, own_uncovered, kept, stranger = (AfisScan(uuid4(), f, e, TEMPLATE_A) for f, e in ((A, 1), (A2, 1), (B, 2), (uuid4(), 3)))
  loads: list[int] = []

  def scans(days: int) -> list[AfisScan]:
    loads.append(days)
    return [own, own_uncovered, kept, stranger]

  h = make(FakeReader(), FAST, scans=scans)
  h.scanner.set_gallery(GALLERY, AFIS_GALLERY, rules(MARGIN, MIN_SCORE, FingerprintMatcher.SOURCEAFIS), bars(), 9)
  h.scanner.register(1)
  assert gallery_of(h.event()).others == (B_REF,)
  assert loads == [9]
  assert made == [(AFIS_GALLERY[1:], (kept,))]


def test_registration_session_gets_the_read_limit(make: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch) -> None:
  limits: list[object] = []
  real = scanner_module.AfisScoringSession

  def spy(*args: Any, **kwargs: Any) -> AfisScoringSession:
    limits.append(kwargs.get("read_limit"))
    return real(*args, **kwargs)

  monkeypatch.setattr(scanner_module, "AfisScoringSession", spy)
  h = make(FakeReader(), ScannerTimings(afis_limit=0.25), registrant=2, matcher=FingerprintMatcher.SOURCEAFIS)
  gallery_of(h.event())
  assert limits == [0.25]


def test_a_matcher_flip_mid_registration_applies_next_session(make: Callable[..., Harness]) -> None:
  # Review Focus 1: the switch's position as a registration begins decides its scoring and bars; a flip applies to the next.
  afis_bars, built = Bars.sourceafis(Settings()), threading.Event()
  holder: list[Harness] = []

  def flip() -> None:
    assert built.wait(WAIT)
    holder[0].scanner.set_gallery(GALLERY, AFIS_GALLERY, rules(MARGIN, MIN_SCORE, FingerprintMatcher.SOURCEAFIS), afis_bars, DAYS)

  h = make(FakeReader(captures=[Do(flip), b"p0"]), FAST, registrant=2)
  holder.append(h)
  built.set()
  assert h.event() == RegisterGallery(OLD_OTHERS, bars())
  # Captured after the flip, still scored by bozorth3; no new RegisterGallery, so the session's bars stand too.
  assert [h.event(), h.event()] == [Captured(0), Pressed(scored(0, ONE_PRESS[0], b"p0", {}, {A: (0,), A2: (0,)}))]
  assert isinstance(scoring_of(h), ScoringSession)
  h.scanner.set_mode(ReaderMode.READY)
  h.scanner.register(2)
  assert h.event() == RegisterGallery(AFIS_OTHERS, afis_bars)
  assert isinstance(scoring_of(h), AfisScoringSession)


def test_register_posts_pressed_with_scores(make: Callable[..., Harness]) -> None:
  scores = {
    **B_OWN,
    (b"p0", 0, b"tb"): (12, 34),
    (b"p1", 0, b"tb"): (5, 6),
    (b"p2", 0, b"tb"): (41, 0),  # resembles B: B's presses and agreement come with the press
    (b"p1", 0, b"p0"): (30,),
    (b"p0", 0, b"p1"): (45,),  # the earlier press's direction scores higher
    (b"p2", 0, b"p0"): (50,),  # the new press's direction scores higher
    (b"p0", 0, b"p2"): (20,),
  }
  matching = FakeMatching(decoded={b"tb": TB, b"p0": (M0,), b"p1": (M1,), b"p2": (M2,)}, scores=scores)
  h = make(FakeReader(captures=[b"p0", b"p1", b"p2"]), FAST, registrant=1, matching=matching)
  gallery_of(h.event())
  assert h.of(Pressed) == Pressed(scored(0, M0, b"p0", {}, {B: (12, 34)}))
  assert h.of(Pressed) == Pressed(scored(1, M1, b"p1", {0: 45}, {B: (5, 6)}))
  assert h.of(Pressed) == Pressed(scored(2, M2, b"p2", {0: 50, 1: 0}, {B: (41, 0)}, resembled={B: B_OTHER}))


def test_register_rearms_before_scores_return(make: Callable[..., Harness]) -> None:
  matching = FakeMatching()
  matching.gate.clear()
  h = make(FakeReader(captures=[b"p0", b"p1"]), FAST, registrant=1, matching=matching)
  gallery_of(h.event())
  assert [h.event(), h.event()] == [Captured(0), Captured(1)]  # both made while the first's scores are out
  h.no_event(0.1)
  matching.gate.set()
  assert [h.of(Pressed).press.press_id for _ in range(2)] == [0, 1]


def test_register_rearms_without_the_finger_off_pause(make: Callable[..., Harness]) -> None:
  # A press's capture returns only after the reader saw the lift, so the next press is armed at once (owner, 2026-11-17).
  h = make(FakeReader(captures=[b"p0", b"p1"]), ScannerTimings(finger_off_pause=10.0), registrant=1)
  gallery_of(h.event())
  first_end, _ = h.reader.next_call("capture_end")
  second_start, _ = h.reader.next_call("capture", timeout=1.0)
  assert second_start - first_end < 0.5  # noqa: PLR2004


def test_register_keeps_the_retry_pause(make: Callable[..., Harness]) -> None:
  # §6.2's never-spin rule: a failed read waits before the next.
  h = make(FakeReader(captures=[RetryScan("Remove finger")]), ScannerTimings(retry_pause=0.3), registrant=1)
  gallery_of(h.event())
  first_end, _ = h.reader.next_call("capture_end")
  assert h.of(PressRetry) == PressRetry()
  second_start, _ = h.reader.next_call("capture")
  assert second_start - first_end >= 0.3 - TICK


@pytest.mark.parametrize("held", [True, False], ids=["finger still down", "finger lifted"])
def test_a_failed_press_pauses_before_ready_only_for_a_resting_finger(make: Callable[..., Harness], *, held: bool) -> None:
  # A reader error ends the registration in READY: a finger still down mustn't be read at once as a login.
  captures = [*([HELD] if held else []), ReaderFailure("usb error")]
  h = make(FakeReader(captures=captures), ScannerTimings(finger_off_pause=0.3), registrant=1)
  gallery_of(h.event())
  first_end, _ = h.reader.next_call("capture_end")
  assert h.of(EnrollFailed) == EnrollFailed("error")
  second_start, _ = h.reader.next_call("identify")
  assert (second_start - first_end >= 0.3 - TICK) is held


def test_captured_then_pressed_in_order(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(captures=[b"p0", b"p1", b"p2"]), FAST, registrant=1)
  gallery_of(h.event())
  order: list[tuple[str, int]] = []
  while sum(kind == "pressed" for kind, _ in order) < 3:  # noqa: PLR2004
    ev = h.event()
    assert isinstance(ev, Captured | Pressed)
    order.append(("captured", ev.press_id) if isinstance(ev, Captured) else ("pressed", ev.press.press_id))
  assert [i for kind, i in order if kind == "pressed"] == [0, 1, 2]
  assert all(order.index(("captured", i)) < order.index(("pressed", i)) for i in range(3))


@pytest.mark.parametrize("end", ["set_mode", "merge"])
def test_ending_the_session_closes_the_scoring(make: Callable[..., Harness], end: str) -> None:
  # Review Focus 2: nothing from an ended registration arrives after it, its jobs are cancelled and its threads end.
  matching = FakeMatching()
  matching.gate.clear()
  h = make(FakeReader(captures=[b"p0"]), FAST, registrant=1, matching=matching)
  gallery_of(h.event())
  assert h.event() == Captured(0)
  eventually(lambda: bool(matching.calls))
  if end == "set_mode":
    h.scanner.set_mode(ReaderMode.READY)
  else:
    h.scanner.merge([b"p0"])
    assert h.event() == Merged(b"p0")
  eventually(lambda: matching.cancelled > 0)
  matching.gate.set()
  h.no_event(0.3)
  eventually(no_matcher_threads)


def test_the_idle_timeout_waits_for_outstanding_results(make: Callable[..., Harness]) -> None:
  # Scores out longer than the timeout don't end the registration; the timeout runs from the last result.
  matching = FakeMatching()
  matching.gate.clear()
  timings = ScannerTimings(enroll_idle_timeout=0.2, finger_off_pause=0.01)
  h = make(FakeReader(captures=[b"p0"]), timings, registrant=1, matching=matching)
  gallery_of(h.event())
  assert h.event() == Captured(0)
  h.no_event(0.5)
  released = time.monotonic()
  matching.gate.set()
  assert isinstance(h.event(), Pressed)
  assert h.event() == EnrollFailed("timeout")
  assert time.monotonic() - released >= timings.enroll_idle_timeout - TICK


def test_scoring_failures_end_register(make: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch) -> None:
  alerts: list[tuple[str, object]] = []
  monkeypatch.setattr(scanner_module, "alert", lambda reason, *_a, **k: alerts.append((reason, k.get("in_except_block"))))
  matching = FakeMatching()
  matching.error = ReaderFailure("matcher hiccup")
  h = make(FakeReader(captures=[b"p0"]), FAST, registrant=1, matching=matching)
  gallery_of(h.event())
  assert h.event() == Captured(0)
  assert h.event() == EnrollFailed("error")
  h.reader.next_call("identify")
  assert h.scanner.mode is ReaderMode.READY
  assert alerts == [("Fingerprint matching kept failing", False)]  # a condition, not an exception: no traceback
  h.no_event(0.2)


@pytest.mark.parametrize(
  ("decoded", "scores"),
  [
    ({b"p0": ()}, {}),
    ({}, {(b"p1", 0, b"p0"): ()}),
    ({b"tb": TB}, {**B_OWN, (b"tb", 0, b"tb"): (99,), (b"p0", 0, b"tb"): (45, 0)}),
  ],
  ids=["press decoding to no press", "press scoring nothing against an earlier one", "resembled print scoring short"],
)
def test_a_short_matcher_result_ends_register(
  make: Callable[..., Harness],
  monkeypatch: pytest.MonkeyPatch,
  decoded: dict[bytes, tuple[Minutiae, ...]],
  scores: dict[tuple[bytes, int, bytes], tuple[int, ...]],
) -> None:
  # Indexing any of them would raise IndexError: each is a failed job instead, retried until the registration fails.
  monkeypatch.setattr(scanner_module, "alert", lambda *_a, **_k: None)
  matching = FakeMatching(decoded=decoded, scores=scores)
  h = make(FakeReader(captures=[b"p0", b"p1"]), FAST, registrant=1, matching=matching)
  gallery_of(h.event())
  assert h.of(EnrollFailed) == EnrollFailed("error")
  h.reader.next_call("identify")
  assert h.scanner.mode is ReaderMode.READY


def test_register_retry_posts_press_retry_and_restarts_the_idle_timer(make: Callable[..., Harness]) -> None:
  # Each capture takes 0.15 s, under the 0.25 s idle timeout, though both together outlast it; the retry isn't counted.
  slow = Do(lambda: time.sleep(0.15))
  timings = ScannerTimings(enroll_idle_timeout=0.25, finger_off_pause=0.01, retry_pause=0.01)
  h = make(FakeReader(captures=[slow, RetryScan("Remove finger"), slow, b"p0"]), timings, registrant=1)
  gallery_of(h.event())
  assert h.event() == PressRetry()
  assert h.event() == Captured(0)
  assert h.of(Pressed).press.press_id == 0


def test_register_idle_timeout(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(), ScannerTimings(enroll_idle_timeout=0.1, finger_off_pause=0.01), registrant=1)
  gallery_of(h.event())
  assert h.event() == EnrollFailed("timeout")
  h.reader.next_call("identify")
  assert h.scanner.mode is ReaderMode.READY


@pytest.mark.parametrize("error", [ReaderFailure("usb error"), ReaderTooHot()])
def test_register_reader_error_posts_enroll_failed(make: Callable[..., Harness], error: Exception) -> None:
  h = make(FakeReader(captures=[error]), FAST, registrant=1)
  gallery_of(h.event())
  assert h.event() == EnrollFailed("error")
  h.reader.next_call("identify")
  assert h.scanner.mode is ReaderMode.READY


def test_set_mode_ends_register(make: Callable[..., Harness]) -> None:
  # The user's Cancel is not a failed registration (R16); coming back starts a new session, without the old presses.
  h = make(FakeReader(captures=[b"p0", Status(present=True, waiting=False), BLOCK, b"p1"]), FAST, registrant=1)
  gallery_of(h.event())
  assert h.event() == Captured(0)
  assert h.of(Pressed).press.press_id == 0
  assert h.of(FingerStatus) == FingerStatus(present=True, waiting=False)
  h.scanner.set_mode(ReaderMode.READY)
  assert h.of(FingerStatus) == FingerStatus(present=False, waiting=False)  # a cancelled capture may never report the lift
  h.reader.next_call("identify")
  h.no_event(0.2)
  h.scanner.register(1)
  gallery_of(h.event())
  assert h.event() == Captured(0)
  assert h.of(Pressed) == Pressed(scored(0, ONE_PRESS[0], b"p1", {}, {B: (0,)}))


def test_set_mode_rejects_register(make: Callable[..., Harness]) -> None:
  # Without a registrant, their own prints would count as other people's; and the running session must go on.
  h = make(FakeReader(), registrant=1)
  gallery_of(h.event())
  h.reader.next_call("capture")
  with pytest.raises(ValueError, match="register"):
    h.scanner.set_mode(ReaderMode.REGISTER)
  with pytest.raises(queue.Empty):
    h.reader.next_call("capture_end", timeout=0.3)
  assert h.scanner.mode is ReaderMode.REGISTER
  h.no_event(0.0)


def test_register_again_for_the_same_registrant_changes_nothing(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(), registrant=1)
  gallery_of(h.event())
  h.reader.next_call("capture")
  h.scanner.register(1)
  with pytest.raises(queue.Empty):
    h.reader.next_call("capture_end", timeout=0.3)
  h.no_event(0.0)  # no new session's gallery


def test_merge_posts_merged(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(), FAST, registrant=1)
  gallery_of(h.event())
  h.reader.next_call("capture")
  h.scanner.merge([b"p0", b"p1"])
  h.reader.next_call("capture_end")  # the waiting capture is cancelled, not waited out
  assert h.event() == Merged(b"p0+p1")
  # The session goes on until the mode changes: no new gallery.
  h.reader.next_call("capture")
  assert h.scanner.mode is ReaderMode.REGISTER
  h.no_event(0.2)


@pytest.mark.parametrize("mode", [ReaderMode.CLOSED, ReaderMode.READY])
def test_merge_runs_in_any_mode(make: Callable[..., Harness], mode: ReaderMode) -> None:
  h = make(FakeReader(), mode=mode)
  h.scanner.merge([b"p0"])
  assert h.event() == Merged(b"p0")
  assert h.scanner.mode is mode
  if mode is ReaderMode.CLOSED:
    assert "open" not in [name for name, _ in h.reader.history]  # merging needs no device


def test_a_failed_merge_posts_enroll_failed(make: Callable[..., Harness]) -> None:
  h = make(FakeReader(merge_error=ReaderFailure("bad press")), FAST, registrant=1)
  gallery_of(h.event())
  h.scanner.merge([b"p0"])
  assert h.event() == EnrollFailed("error")


def scan_of(event: ScannerEvent):
  assert isinstance(event, Matched | NoMatch | Retry)
  assert event.scan is not None
  return event.scan


def test_match_posts_its_scan_report(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([cap(A, (A, 80), (B, 20))]))
  event = matched(h.event(), A)
  assert event.employee_id == 1
  scan = scan_of(event)
  assert scan.result is ScanResult.MATCHED
  assert scan.best == ScoredPrint(A, 1, Finger.RIGHT_THUMB, 80)
  assert scan.other is not None
  assert (scan.other.print_id, scan.other.score) == (B, 20)
  assert scan.margin == MARGIN
  assert scan.scores == ((A, 80), (B, 20))
  assert (scan.probe, scan.image) == (PROBE, IMAGE)


def test_too_close_posts_no_match(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([cap(A, (A, 50), (B, 40))]))
  scan = scan_of(no_match(h.event()))
  assert scan.result is ScanResult.TOO_CLOSE
  assert scan.best is not None
  assert scan.other is not None
  assert (scan.best.print_id, scan.other.print_id) == (A, B)


def test_own_other_finger_never_counts(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([cap(A, (A, 60), (A2, 58), (B, 10))]))
  scan = scan_of(matched(h.event(), A))
  assert scan.other is not None
  assert scan.other.print_id == B


def test_tie_with_another_person_is_too_close(make: Callable[..., Harness]) -> None:
  tie = cap(A, (A, 45), (B, 45))
  assert scan_of(no_match(make(FakeReader([tie])).event())).result is ScanResult.TOO_CLOSE
  assert scan_of(matched(make(FakeReader([tie]), margin=0).event(), A)).result is ScanResult.MATCHED


def test_a_match_under_the_minimum_is_too_weak(make: Callable[..., Harness]) -> None:
  scan = scan_of(no_match(make(FakeReader([cap(A, (A, 44), (B, 10))])).event()))
  assert scan.result is ScanResult.TOO_WEAK
  assert scan.best == ScoredPrint(A, 1, Finger.RIGHT_THUMB, 44)


def test_a_match_at_the_minimum_counts(make: Callable[..., Harness]) -> None:
  assert scan_of(matched(make(FakeReader([cap(A, (A, 45), (B, 10))])).event(), A)).result is ScanResult.MATCHED


def test_too_weak_comes_before_too_close(make: Callable[..., Harness]) -> None:
  assert scan_of(no_match(make(FakeReader([cap(A, (A, 44), (B, 40))])).event())).result is ScanResult.TOO_WEAK


def test_a_minimum_of_zero_leaves_the_reader_in_charge(make: Callable[..., Harness]) -> None:
  assert scan_of(matched(make(FakeReader([cap(A, (A, 41), (B, 10))]), min_score=0).event(), A)).result is ScanResult.MATCHED


def not_restarted(h: Harness) -> None:
  """The running identify (scripted to end in BLOCK) wasn't cancelled: a restart would end it at once."""
  with pytest.raises(queue.Empty):
    h.reader.next_call("identify_end", timeout=0.3)


def test_new_minimum_applies_without_restarting(make: Callable[..., Harness]) -> None:
  holder: list[Harness] = []
  h = make(
    FakeReader(
      [
        Do(lambda: holder[0].scanner.set_gallery(GALLERY, AFIS_GALLERY, rules(MARGIN, 0), bars(), DAYS)),
        Early(cap(A, (A, 44), (B, 10))),
        BLOCK,
      ]
    )
  )
  holder.append(h)
  # The running call decides with the new minimum, and wasn't restarted for it.
  assert scan_of(matched(h.event(), A)).result is ScanResult.MATCHED
  not_restarted(h)


def test_no_match_reports_the_best_print(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([cap(None, (A, 30), (B, 25))]))
  scan = scan_of(no_match(h.event()))
  assert scan.result is ScanResult.NO_MATCH
  assert scan.best is not None
  assert scan.other is not None
  assert (scan.best.print_id, scan.best.score) == (A, 30)
  assert (scan.other.print_id, scan.other.score) == (B, 25)


def test_empty_gallery_reports_no_prints(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([cap(None)]))
  scan = scan_of(no_match(h.event()))
  assert (scan.result, scan.best, scan.other, scan.scores) == (ScanResult.NO_MATCH, None, None, ())


def test_an_unscored_print_stays_out_of_best_and_other(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([cap(None, (A, -1), (B, 25))]))
  scan = scan_of(no_match(h.event()))
  assert scan.best is not None
  assert scan.best.print_id == B
  assert scan.other is None
  assert scan.scores == ((A, -1), (B, 25))


def test_retry_posts_a_retry_report(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([RetryScan("Remove finger")]))
  event = h.event()
  assert isinstance(event, Retry)
  assert event.message == "Remove finger"
  scan = scan_of(event)
  assert scan.result is ScanResult.RETRY
  assert scan.retry_message == "Remove finger"
  assert scan.best is None
  assert scan.margin == MARGIN


def test_new_margin_applies_without_restarting(make: Callable[..., Harness]) -> None:
  holder: list[Harness] = []
  h = make(
    FakeReader(
      [Do(lambda: holder[0].scanner.set_gallery(GALLERY, AFIS_GALLERY, rules(0, MIN_SCORE), bars(), DAYS)), cap(A, (A, 50), (B, 49))]
    )
  )
  holder.append(h)
  # The call running when the margin changed decides with the new one.
  assert scan_of(matched(h.event(), A)).margin == 0


def test_an_early_report_is_the_one_the_return_would_have_made(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([Early(cap(A, (A, 50), (B, 40))), cap(A, (A, 50), (B, 40))]))
  assert scan_of(no_match(h.event())).result is ScanResult.TOO_CLOSE
  h.no_event(0.3)


# -- both matchers (spec §4.2) ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("script", [[HIT_A], [Early(HIT_A), HIT_A]], ids=["after the lift", "early"])
def test_old_position_posts_the_old_decision_then_the_afis_answer(make: Callable[..., Harness], script: list[Outcome]) -> None:
  h = make(FakeReader(script), afis=FakeAfisScorer({A: 55.0}))
  decided = matched(h.event(), A)
  answered = h.answer()
  assert h.posted.index(decided) < h.posted.index(answered)
  scan = scan_of(decided)
  assert answered.scan_id == scan.scan_id
  assert (scan.result, scan.old_result, scan.setting, scan.decided_by, scan.afis) == (
    ScanResult.MATCHED,
    ScanResult.MATCHED,
    FingerprintMatcher.OLD,
    MatcherName.OLD,
    None,
  )
  assert answered.afis.result is ScanResult.MATCHED
  assert answered.afis.best is not None
  assert answered.afis.best.print_id == A
  assert isinstance(answered.afis.ms, int)
  assert h.afis.images == [IMAGE]


def test_old_position_decides_nothing_when_the_old_matcher_refuses(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([MISS]), afis=FakeAfisScorer({A: 55.0}))
  scan = scan_of(no_match(h.event()))
  assert (scan.result, scan.decided_by) == (ScanResult.NO_MATCH, None)
  assert h.answer().afis.result is ScanResult.MATCHED  # recorded only


def test_sourceafis_decides_when_it_accepts(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([HIT_A]), matcher=FingerprintMatcher.SOURCEAFIS, afis=FakeAfisScorer({A: 10.0, B: 60.0}))
  event = matched(h.event(), B)
  assert event.employee_id == 2  # noqa: PLR2004
  scan = scan_of(event)
  assert (scan.result, scan.old_result, scan.setting, scan.decided_by) == (
    ScanResult.MATCHED,
    ScanResult.MATCHED,
    FingerprintMatcher.SOURCEAFIS,
    MatcherName.SOURCEAFIS,
  )
  assert scan.afis is not None
  assert scan.afis.result is ScanResult.MATCHED
  assert scan.best is not None
  assert scan.best.print_id == A  # `best` stays the old matcher's
  assert h.answers.empty()


def test_covered_finger_is_not_rescued_by_the_old_matcher(make: Callable[..., Harness]) -> None:
  # The wrong-person guard: the old matcher's pick of a print SourceAFIS covers never counts under `sourceafis`.
  h = make(FakeReader([HIT_A]), matcher=FingerprintMatcher.SOURCEAFIS, afis=FakeAfisScorer({A: 30.0, B: 5.0}))
  scan = scan_of(no_match(h.event()))
  assert (scan.result, scan.old_result, scan.decided_by) == (ScanResult.TOO_WEAK, ScanResult.MATCHED, None)


def test_uncovered_finger_is_rescued(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([cap(A2, (A2, 80), (B, 20))]), matcher=FingerprintMatcher.SOURCEAFIS, afis=FakeAfisScorer({A: 10.0}))
  scan = scan_of(matched(h.event(), A2))
  assert (scan.result, scan.decided_by) == (ScanResult.MATCHED, MatcherName.OLD)
  assert scan.afis is not None
  assert scan.afis.result is ScanResult.TOO_WEAK


def test_sourceafis_any_rescues_any_print(make: Callable[..., Harness]) -> None:
  h = make(FakeReader([HIT_A]), matcher=FingerprintMatcher.SOURCEAFIS_ANY, afis=FakeAfisScorer({A: 30.0}))
  assert scan_of(matched(h.event(), A)).decided_by is MatcherName.OLD


@pytest.mark.parametrize(
  ("matcher", "result", "decided_by"),
  [
    (FingerprintMatcher.OLD, ScanResult.MATCHED, MatcherName.OLD),
    (FingerprintMatcher.SOURCEAFIS, ScanResult.NO_MATCH, None),  # A is covered, and SourceAFIS can't accept
    (FingerprintMatcher.SOURCEAFIS_ANY, ScanResult.MATCHED, MatcherName.OLD),
  ],
)
def test_scan_without_an_image(
  make: Callable[..., Harness], matcher: FingerprintMatcher, result: ScanResult, decided_by: MatcherName | None
) -> None:
  # Review Focus 1: the best-effort image read failed. SourceAFIS has no answer, counts as not accepting, and nothing raises.
  h = make(FakeReader([Capture(A, ((A, 80), (B, 20)), PROBE, None)]), matcher=matcher)
  event = h.event()
  scan = scan_of(event)
  assert isinstance(event, Matched if result is ScanResult.MATCHED else NoMatch)
  assert (scan.result, scan.decided_by, scan.setting) == (result, decided_by, matcher)
  assert scan.afis == (None if matcher is FingerprintMatcher.OLD else AfisAnswer(None, None, None, (), None))
  assert h.afis.images == []
  with pytest.raises(queue.Empty):
    h.answers.get(timeout=0.3)  # nothing to answer, so nothing for the row to wait on
  assert h.hooked.empty()


def test_an_image_sourceafis_cant_read_has_no_result(make: Callable[..., Harness]) -> None:
  scorer = FakeAfisScorer()
  scorer.fail = True
  h = make(FakeReader([HIT_A]), matcher=FingerprintMatcher.SOURCEAFIS, afis=scorer)
  scan = scan_of(no_match(h.event()))
  assert scan.afis is not None
  assert (scan.result, scan.afis.result, scan.afis.best) == (ScanResult.NO_MATCH, None, None)


def test_changed_afis_gallery_restarts_identify(make: Callable[..., Harness]) -> None:
  h = make(FakeReader())
  h.reader.next_call("identify")
  h.scanner.set_gallery(GALLERY, AFIS_GALLERY[:1], rules(MARGIN, MIN_SCORE), bars(), DAYS)
  h.reader.next_call("identify_end", timeout=1.0)
  h.reader.next_call("identify", timeout=1.0)


def test_same_afis_gallery_does_not(make: Callable[..., Harness]) -> None:
  # Every gallery refresh builds new entries; the same prints with the same (cached) templates mustn't cut a capture.
  h = make(FakeReader())
  h.reader.next_call("identify")
  same = [AfisGalleryPrint(p.print_id, p.employee_id, p.finger, tuple(p.templates)) for p in AFIS_GALLERY]
  h.scanner.set_gallery(GALLERY, same, rules(MARGIN, MIN_SCORE), bars(), DAYS)
  with pytest.raises(queue.Empty):
    h.reader.next_call("identify_end", timeout=0.3)


def test_a_version_swap_restarts_identify(make: Callable[..., Harness]) -> None:
  # A refine or undo swaps a print's version: the same print id with newly deserialized templates must reach the reader.
  h = make(FakeReader())
  h.reader.next_call("identify")
  swapped = [AfisGalleryPrint(p.print_id, p.employee_id, p.finger, (cast("Template", object()),)) for p in AFIS_GALLERY]
  h.scanner.set_gallery(GALLERY, swapped, rules(MARGIN, MIN_SCORE), bars(), DAYS)
  h.reader.next_call("identify_end", timeout=1.0)
  h.reader.next_call("identify", timeout=1.0)


class FakePanic(BaseException):
  """Stands in for pyo3's PanicException, which derives from BaseException, not Exception."""


def test_afis_failure_under_old_still_records_and_keeps_scanning(
  make: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
  scorer = FakeAfisScorer()
  scorer.error = FakePanic("rust panicked")
  h = make(FakeReader([HIT_A, HIT_B]), ScannerTimings(finger_off_pause=0.01), afis=scorer)
  first = scan_of(matched(h.event(), A))
  second = scan_of(matched(h.event(), B))  # the scanner thread lives on
  answers = {a.scan_id: a.afis for a in (h.answer(), h.answer())}  # the second may be skipped, so first in either order
  assert answers[first.scan_id].result is None  # still posted, so the row isn't left pending until the grace
  assert isinstance(answers[first.scan_id].ms, int)
  assert answers[second.scan_id].result is None
  assert h.hooked.empty()
  assert any(str(first.scan_id) in r.getMessage() for r in caplog.records if r.name == "timeclock_system.scanner")


@pytest.mark.parametrize(
  ("capture", "print_id"),
  [(cap(A2, (A2, 80), (B, 20)), A2), (HIT_A, None)],
  ids=["uncovered rescued", "covered refused"],
)
def test_afis_failure_under_sourceafis_counts_as_not_accepting(
  make: Callable[..., Harness], capture: Capture, print_id: UUID | None
) -> None:
  scorer = FakeAfisScorer()
  scorer.error = RuntimeError("extraction failed")
  h = make(FakeReader([capture]), matcher=FingerprintMatcher.SOURCEAFIS, afis=scorer)
  event = h.event()
  scan = scan_of(event)
  assert scan.afis is not None
  assert scan.afis.result is None
  if print_id is None:
    assert (no_match(event).scan, scan.result, scan.decided_by) == (scan, ScanResult.NO_MATCH, None)
  else:
    assert (matched(event, print_id).scan, scan.decided_by) == (scan, MatcherName.OLD)
  assert h.hooked.empty()


def test_a_punch_past_the_afis_limit_has_no_answer(make: Callable[..., Harness], caplog: pytest.LogCaptureFixture) -> None:
  # D20: stopped at the limit, SourceAFIS has no answer, so A (covered) isn't rescued by the old matcher's match.
  scorer = FakeAfisScorer({A: 99.0})
  scorer.gate.clear()  # stuck until its stop
  h = make(FakeReader([HIT_A]), ScannerTimings(afis_limit=0.05), matcher=FingerprintMatcher.SOURCEAFIS, afis=scorer)
  scan = scan_of(no_match(h.event()))
  assert scan.afis is not None
  assert (scan.result, scan.decided_by, scan.afis.result, scan.afis.best, scan.afis.scores) == (
    ScanResult.NO_MATCH,
    None,
    None,
    None,
    (),
  )
  [warning] = [r for r in caplog.records if r.name == "timeclock_system.scanner" and r.levelno >= logging.WARNING]
  assert warning.getMessage() == f"SourceAFIS ran past 0.05 s on fingerprint scan {scan.scan_id} and was stopped; it has no answer"
  assert (warning.levelno, warning.exc_info) == (logging.WARNING, None)
  assert h.hooked.empty()


def test_matcher_flip_applies_to_the_next_scan(make: Callable[..., Harness]) -> None:
  # The owner flips back to `old` the moment there's trouble (spec §4.3): the scan in progress must not wait out the re-arm.
  holder: list[Harness] = []
  flip = Do(
    lambda: holder[0].scanner.set_gallery(GALLERY, AFIS_GALLERY, rules(MARGIN, MIN_SCORE, FingerprintMatcher.OLD), bars(), DAYS)
  )
  # Under `sourceafis` this scan is refused (A is covered, SourceAFIS too weak); under `old` it matches A.
  h = make(FakeReader([flip, Early(HIT_A), BLOCK]), matcher=FingerprintMatcher.SOURCEAFIS, afis=FakeAfisScorer({A: 30.0}))
  holder.append(h)
  scan = scan_of(matched(h.event(), A))
  assert (scan.result, scan.setting, scan.decided_by, scan.afis) == (ScanResult.MATCHED, FingerprintMatcher.OLD, MatcherName.OLD, None)
  assert h.answer().scan_id == scan.scan_id
  not_restarted(h)


NO_AFIS_ANSWER = AfisAnswer(None, None, None, (), None)


@pytest.mark.parametrize("script", [[HIT_A], [Early(HIT_A), "returned", HIT_A]], ids=["after the lift", "early"])
def test_old_rearms_before_the_afis_answer(make: Callable[..., Harness], script: list[Outcome]) -> None:
  # Under `old` SourceAFIS only records: its time must never hold the reader, so it runs on the afis worker.
  scorer, returned = FakeAfisScorer({A: 55.0}), threading.Event()
  scorer.gate.clear()
  h = make(FakeReader([Do(returned.set) if entry == "returned" else entry for entry in script]), afis=scorer)
  scan = scan_of(matched(h.event(), A))
  h.reader.next_call("identify")
  h.reader.next_call("identify")  # the next scan is armed while SourceAFIS is still scoring this one
  assert h.answers.empty()
  if len(script) > 1:
    assert returned.is_set()  # libfprint's callback came back before SourceAFIS finished
  scorer.gate.set()
  answered = h.answer()
  assert answered.scan_id == scan.scan_id
  assert answered.afis.result is ScanResult.MATCHED


def test_old_skips_afis_while_the_worker_is_busy(make: Callable[..., Harness]) -> None:
  scorer = FakeAfisScorer({A: 55.0})
  scorer.gate.clear()
  h = make(FakeReader([HIT_A, HIT_B]), afis=scorer)
  first = scan_of(matched(h.event(), A))
  second = scan_of(matched(h.event(), B))
  skipped = h.answer()  # at once: the row isn't held for the grace
  assert (skipped.scan_id, skipped.afis) == (second.scan_id, NO_AFIS_ANSWER)
  scorer.gate.set()
  answered = h.answer()
  assert answered.scan_id == first.scan_id
  assert answered.afis.result is ScanResult.MATCHED
  assert h.afis.images == [IMAGE]  # the skipped scan was never scored


def test_flip_to_old_escapes_a_hung_afis(make: Callable[..., Harness]) -> None:
  holder: list[Harness] = []
  flip = Do(
    lambda: holder[0].scanner.set_gallery(GALLERY, AFIS_GALLERY, rules(MARGIN, MIN_SCORE, FingerprintMatcher.OLD), bars(), DAYS)
  )
  scorer = FakeAfisScorer()
  scorer.gate.clear()  # never returns while the test runs
  h = make(FakeReader([flip, HIT_A, HIT_B, HIT_A]), matcher=FingerprintMatcher.SOURCEAFIS, afis=scorer)
  holder.append(h)
  scans = [scan_of(matched(h.event(), A)), scan_of(matched(h.event(), B)), scan_of(matched(h.event(), A))]
  assert all(s.decided_by is MatcherName.OLD for s in scans)
  assert [(a.scan_id, a.afis) for a in (h.answer(), h.answer())] == [(s.scan_id, NO_AFIS_ANSWER) for s in scans[1:]]
