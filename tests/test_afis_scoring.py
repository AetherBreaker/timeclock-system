"""Tests for registration's SourceAFIS scoring, on timeclock-afis's invented ridge fixtures at the reader's 512 dpi.

The fixtures' scores, the higher direction: each with itself about 23 (2a: 42), 0a with 0b about 22, 0b with 2a about 4,
every other pair 0. `BAR` sits between, so 0a and 0b resemble each other and nothing else does.
"""

# Standard library imports
import gzip
import logging
import math
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

# Third party imports
import pytest
from timeclock_afis import Cancel, Cancelled, Matcher, Template
from timeclock_schema.enums import Finger
from timeclock_schema.print_rules import Bars, OtherPrint, Press, off_centre

# First party imports
from timeclock_system import afis_scoring
from timeclock_system.afis import AFIS_CALL_LIMIT_SECS, SCAN_DPI, AfisGalleryPrint, AfisScan, ScanImage
from timeclock_system.afis_scoring import AFIS_THREADS, AfisScoringSession
from timeclock_system.matching import FAILURE_LIMIT, JOB_DEADLINE_SECS, PressData

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Callable, Generator, Iterator, Sequence

FIXTURES = Path(__file__).parent / "fixtures" / "afis"
WIDTH, HEIGHT = 384, 290
WAIT = 5.0  # seconds a test waits for the pool before failing
TICK = 0.02  # a wait on Windows can return up to a timer tick (~16 ms) early by time.monotonic()
BAR = 20.0
BARS = Bars(centre_tolerance=80, min_detail_points=1, max_detail_points=80, agreement_bar=BAR, agreement_needed=1, resemblance_bar=BAR)
TIMING = "Registration press %d scored in %d ms against %d print templates and %d scans"
LIMIT = 0.1  # a deadline or read limit the fixtures' real calls, a few ms each, stay well inside
STOPPED = "Registration SourceAFIS scoring: a %s job ran past %g s and was stopped"
FAILED = "Registration SourceAFIS scoring failed (%s, %s job), retrying"


def image(name: str) -> ScanImage:
  return ScanImage(gzip.decompress((FIXTURES / f"ridges-{name}.raw.gz").read_bytes()), WIDTH, HEIGHT)


def template(name: str) -> Template:
  return Template.from_image(image(name).data, WIDTH, HEIGHT, SCAN_DPI)


def finger(employee_id: int, *names: str) -> AfisGalleryPrint:
  """Another person's finger, its SourceAFIS print made of these fixtures."""
  return AfisGalleryPrint(uuid4(), employee_id, Finger.RIGHT_THUMB, tuple(template(n) for n in names))


def scan(of: AfisGalleryPrint, name: str) -> AfisScan:
  return AfisScan(uuid4(), of.print_id, of.employee_id, template(name))


def measures(of: AfisGalleryPrint) -> tuple[tuple[int, float], ...]:
  return tuple((len(t.minutiae), off_centre(t.minutiae, t.width, t.height)) for t in of.templates)


class Boom(BaseException):
  """Stands in for pyo3's PanicException, a BaseException."""


class Recorder:
  def __init__(self) -> None:
    self.delivered: list[Press[PressData]] = []
    self.failed = 0
    self.cond = threading.Condition()

  def deliver(self, press: Press[PressData]) -> None:
    with self.cond:
      self.delivered.append(press)
      self.cond.notify_all()

  def fail(self) -> None:
    with self.cond:
      self.failed += 1
      self.cond.notify_all()

  def wait(self, predicate: Callable[[], bool]) -> None:
    with self.cond:
      assert self.cond.wait_for(predicate, timeout=WAIT), "the pool didn't get there in time"


def eventually(predicate: Callable[[], bool]) -> None:
  deadline = time.monotonic() + WAIT
  while not predicate():
    assert time.monotonic() < deadline, "never happened"
    time.sleep(0.01)


def no_pool_threads() -> bool:
  return not any(t.name.startswith("matcher-afis") for t in threading.enumerate())


def stall(cancel: Cancel | None) -> bool:
  """Block until `cancel` is set, as a stuck call would until its stop; False if it never is within WAIT."""
  assert cancel is not None, "the call wasn't given its stop"
  deadline = time.monotonic() + WAIT
  while not cancel.cancelled:
    if time.monotonic() > deadline:
      return False
    time.sleep(0.005)
  return True


def records(caplog: pytest.LogCaptureFixture, msg: str) -> list[logging.LogRecord]:
  return [r for r in caplog.records if r.msg == msg]


type Start = Callable[..., tuple[AfisScoringSession, Recorder]]


@pytest.fixture
def start() -> Iterator[Start]:
  """Build a session with a recording `deliver` and `fail`; on teardown close it and check its threads end."""
  made: list[AfisScoringSession] = []

  def build(
    others: Sequence[AfisGalleryPrint] = (),
    scans: Sequence[AfisScan] = (),
    *,
    threads: int = AFIS_THREADS,
    failure_limit: int = FAILURE_LIMIT,
    deadline: float = JOB_DEADLINE_SECS,
    read_limit: float = AFIS_CALL_LIMIT_SECS,
  ) -> tuple[AfisScoringSession, Recorder]:
    rec = Recorder()
    session = AfisScoringSession(
      others,
      scans,
      BARS,
      rec.deliver,
      rec.fail,
      threads=threads,
      failure_limit=failure_limit,
      deadline=deadline,
      read_limit=read_limit,
    )
    made.append(session)
    return session, rec

  yield build
  for session in made:
    session.close()
  eventually(no_pool_threads)


def test_presses_arrive_in_capture_order(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
  slow_probe, slow_candidate = template("0a").to_bytes(), template("1a").to_bytes()

  class Slow:
    """Press 0's match against the gallery's template takes 0.3 s; every other is at once."""

    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      self.inner, self.slow = Matcher(probe, cancel=cancel), probe.to_bytes() == slow_probe

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      if self.slow and candidate.to_bytes() == slow_candidate:
        time.sleep(0.3)
      return self.inner.match(candidate, cancel=cancel)

  monkeypatch.setattr(afis_scoring, "Matcher", Slow)
  session, rec = start([finger(2, "1a")])
  session.add(0, b"p0", image("0a"))
  session.add(1, b"p1", image("2a"))
  rec.wait(lambda: len(rec.delivered) == 2)  # noqa: PLR2004
  assert [p.press_id for p in rec.delivered] == [0, 1]
  assert session.outstanding == 0


def test_measures_come_from_the_template(start: Start) -> None:
  session, rec = start()
  session.add(0, b"p0", image("2a"))
  rec.wait(lambda: len(rec.delivered) == 1)
  [press] = rec.delivered
  t = template("2a")
  assert press.detail_points == len(t.minutiae) == 5  # noqa: PLR2004
  assert press.off_centre == pytest.approx(off_centre(t.minutiae, t.width, t.height))
  assert (press.payload.probe, press.payload.image) == (b"p0", image("2a"))
  assert press.payload.template is not None  # the SourceAFIS print reuses it
  assert press.payload.template.to_bytes() == t.to_bytes()


@pytest.mark.parametrize("unreadable", ["no image", "extraction panics"])
def test_an_unreadable_press_is_delivered_with_no_detail_points(
  start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, unreadable: str
) -> None:
  # Review Focus 2: a press with no template is delivered in its turn with empty scores, and the session goes on.
  bad = image("1a")

  class Panicky:
    @staticmethod
    def from_image(pixels: bytes, width: int, height: int, dpi: float, *, cancel: Cancel | None = None) -> Template:
      if pixels == bad.data:
        raise Boom
      return Template.from_image(pixels, width, height, dpi, cancel=cancel)

  monkeypatch.setattr(afis_scoring, "Template", Panicky)
  x = finger(2, "0b")
  session, rec = start([x])
  session.add(0, b"p0", None if unreadable == "no image" else bad)
  session.add(1, b"p1", image("0a"))
  session.add(2, b"p2", image("0b"))
  rec.wait(lambda: len(rec.delivered) == 3)  # noqa: PLR2004
  first, second, third = rec.delivered
  assert first.detail_points == 0
  assert math.isnan(first.off_centre)
  assert (first.vs_session, first.vs_prints, first.vs_scans, first.resembled, first.payload.template) == ({}, {}, {}, {}, None)
  assert second.vs_session == {}  # press 0 has nothing to be scored against
  assert set(third.vs_session) == {1}
  assert third.vs_session[1] >= BAR
  assert second.vs_prints[x.print_id][0] >= BAR
  assert ("Boom" in caplog.text) is (unreadable == "extraction panics")


def test_session_scores_are_the_higher_direction(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
  """A stub scores by direction, so a one-way score fails: the session's, the prints', the scans' and an agreement's."""
  rank = {template(name).to_bytes(): r for name, r in (("0a", 5), ("2a", 1), ("0b", 2), ("1a", 7))}

  class Directional:
    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      self.probe = rank[probe.to_bytes()]

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      return self.probe * 10.0 + rank[candidate.to_bytes()]

  monkeypatch.setattr(afis_scoring, "Matcher", Directional)
  x = finger(2, "0b", "1a")
  session, rec = start([x], [scan(x, "0b"), scan(x, "1a")])
  session.add(0, b"p0", image("0a"))
  session.add(1, b"p1", image("2a"))
  rec.wait(lambda: len(rec.delivered) == 2)  # noqa: PLR2004
  first, second = rec.delivered
  # 0a against 0b: 52 its way, 25 the other; against 1a: 57 its way, 75 the other.
  assert (first.vs_prints, first.vs_scans) == ({x.print_id: (52.0, 75.0)}, {x.print_id: 75.0})
  # 2a against 0a: 15 its way, 51 the earlier press's way.
  assert (second.vs_session, second.vs_prints, second.vs_scans) == ({0: 51.0}, {x.print_id: (21.0, 71.0)}, {x.print_id: 71.0})
  # 0b against 1a: 27 one way, 72 the other.
  assert first.resembled == {x.print_id: OtherPrint(x.print_id, 2, x.finger, measures(x), ((0.0, 72.0), (72.0, 0.0)))}


def test_prints_scored_per_template(start: Start) -> None:
  x, y = finger(2, "0b", "1a"), finger(3, "2a")
  session, rec = start([x, y], threads=2, failure_limit=2)
  session.add(0, b"p0", image("0a"))
  session.add(1, b"p1", image("0b"))
  rec.wait(lambda: len(rec.delivered) == 2)  # noqa: PLR2004
  first, second = rec.delivered
  near, far = first.vs_prints[x.print_id]
  assert near >= BAR > far
  [score] = first.vs_prints[y.print_id]
  assert score < BAR
  assert first.vs_scans == {}
  assert set(first.resembled) == set(second.resembled) == {x.print_id}
  assert first.resembled[x.print_id].measures == measures(x)
  assert second.resembled[x.print_id] is first.resembled[x.print_id]  # worked out once, for both presses


def test_scans_scored_best_per_finger(start: Start) -> None:
  x, y, z = finger(2, "1a"), finger(3, "1a"), finger(4, "1a")
  # Two threads: x's scans fall in different chunks, so its best is taken across them.
  session, rec = start([x, y, z], [scan(x, "1a"), scan(x, "0b"), scan(y, "2a")], threads=2, failure_limit=2)
  session.add(0, b"p0", image("0a"))
  rec.wait(lambda: len(rec.delivered) == 1)
  [press] = rec.delivered
  assert set(press.vs_scans) == {x.print_id, y.print_id}  # z has no scans
  assert press.vs_scans[x.print_id] >= BAR > press.vs_scans[y.print_id]


def test_a_finger_resembled_by_its_scans_alone_arrives_with_its_measures(start: Start) -> None:
  # Review Focus 3: the rules never flag a finger on its scans, but the shared Session judges its pairs by its print.
  x = finger(2, "1a", "2a")
  session, rec = start([x], [scan(x, "0b")])
  session.add(0, b"p0", image("0a"))
  rec.wait(lambda: len(rec.delivered) == 1)
  [press] = rec.delivered
  assert all(score < BAR for score in press.vs_prints[x.print_id])
  assert press.vs_scans[x.print_id] >= BAR
  other = press.resembled[x.print_id]
  assert (other.print_id, other.employee_id, other.finger, other.measures) == (x.print_id, 2, x.finger, measures(x))
  [[_, ab], [ba, _]] = other.agreement
  assert ab == ba < BAR


def test_a_failing_job_is_retried_then_fails_the_session_once(
  start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  lock, to_fail, attempts = threading.Lock(), [1], [0]

  class Flaky:
    """Each match raises while `to_fail` lasts."""

    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      self.inner = Matcher(probe, cancel=cancel)

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      with lock:
        attempts[0] += 1
        if to_fail[0] > 0:
          to_fail[0] -= 1
          raise Boom
      return self.inner.match(candidate, cancel=cancel)

  monkeypatch.setattr(afis_scoring, "Matcher", Flaky)
  # One gallery print and no earlier press or scans: the prints job is the only one that matches.
  session, rec = start([finger(2, "0b")])
  session.add(0, b"p0", image("0a"))
  rec.wait(lambda: len(rec.delivered) == 1)
  assert rec.failed == 0
  assert "Boom, prints job" in caplog.text  # its type and kind only

  to_fail[0], attempts[0] = 1000, 0
  session, rec = start([finger(2, "0b")])
  session.add(0, b"p0", image("0a"))
  rec.wait(lambda: rec.failed == 1)
  session.add(1, b"p1", image("0b"))  # a no-op once it failed
  time.sleep(0.2)
  assert (rec.failed, rec.delivered, attempts[0]) == (1, [], FAILURE_LIMIT)


def test_an_error_past_the_scoring_reaches_threading_excepthook_and_ends_the_registration(
  start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Not a scoring failure, which is retried: a bug the pool's future would bury, here in the delivery.
  hooked: list[BaseException | None] = []
  bug = RuntimeError("a bug")

  def deliver(_rec: Recorder, _press: Press[PressData]) -> None:
    raise bug

  monkeypatch.setattr(threading, "excepthook", lambda args: hooked.append(args.exc_value))
  monkeypatch.setattr(Recorder, "deliver", deliver)
  session, rec = start([finger(2, "0b")])
  session.add(0, b"p0", image("0a"))
  rec.wait(lambda: rec.failed == 1)
  session.add(1, b"p1", image("0b"))  # a no-op once it failed
  time.sleep(0.2)
  assert (hooked, rec.failed) == ([bug], 1)


def test_fewer_threads_than_the_failure_limit_are_refused() -> None:
  rec = Recorder()
  with pytest.raises(ValueError, match="a queued retry may never start"):
    AfisScoringSession((), (), BARS, rec.deliver, rec.fail, threads=FAILURE_LIMIT - 1)


def first_run_ended(monkeypatch: pytest.MonkeyPatch, kind: str) -> threading.Event:
  """Set once the first run of a `kind` job has ended, its outcome handled.

  A retry that waits on it starts after that end, as it would on one thread, so the test sees what the end does; a limit
  of 2 needs two threads.
  """
  ended, real = threading.Event(), AfisScoringSession.__dict__["_run"]

  def run(self: AfisScoringSession, job: Any) -> None:
    real(self, job)
    if job.kind == kind:
      ended.set()

  monkeypatch.setattr(AfisScoringSession, "_run", run)
  return ended


def test_a_job_past_its_deadline_is_stopped_and_retried(
  start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  ended, calls = first_run_ended(monkeypatch, "prints"), [0]

  class Stuck:
    """The first match is stuck until its stop, then raises as SourceAFIS does; a retry's are real, after that run's end."""

    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      self.inner = Matcher(probe, cancel=cancel)

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      calls[0] += 1
      if calls[0] == 1 and stall(cancel):
        raise Cancelled
      assert ended.wait(WAIT)
      return self.inner.match(candidate, cancel=cancel)

  monkeypatch.setattr(afis_scoring, "Matcher", Stuck)
  x = finger(2, "0b")
  # A limit of 2: a second failure counted for the one stop would end the registration.
  session, rec = start([x], threads=2, failure_limit=2, deadline=LIMIT)
  session.add(0, b"p0", image("0a"))
  rec.wait(lambda: len(rec.delivered) == 1)
  assert rec.delivered[0].vs_prints[x.print_id][0] >= BAR  # the retry's real score
  assert rec.failed == 0
  assert [r.args for r in records(caplog, STOPPED)] == [("prints", LIMIT)]
  assert records(caplog, FAILED) == []  # the stopped run's Cancelled is no second failure


def test_a_job_past_its_deadline_is_stopped_after_close(
  start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  # Closing stops nothing, so a hung call's own deadline must still free its thread; uncounted, as the session is over.
  running, returned, stopped = threading.Event(), threading.Event(), []

  class Stuck:
    """Every match is stuck until its stop, then raises as SourceAFIS does."""

    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      self.inner = Matcher(probe, cancel=cancel)

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      running.set()
      stopped.append(stall(cancel))
      returned.set()
      raise Cancelled

  monkeypatch.setattr(afis_scoring, "Matcher", Stuck)
  session, rec = start([finger(2, "0b")], deadline=LIMIT)
  session.add(0, b"p0", image("0a"))
  assert running.wait(WAIT)
  session.close()
  assert returned.wait(2 * WAIT)
  assert stopped == [True]
  assert (rec.delivered, rec.failed, records(caplog, STOPPED)) == ([], 0, [])


def test_a_job_ignoring_its_stop_still_ends_the_registration(
  start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  # Call 18: each stuck call keeps its pool thread, but its deadline still counts.
  release = threading.Event()

  class Deaf:
    """Every match is stuck until the test ends, whatever its stop says."""

    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      self.inner = Matcher(probe, cancel=cancel)

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      release.wait(WAIT)
      return 0.0

  monkeypatch.setattr(afis_scoring, "Matcher", Deaf)
  session, rec = start([finger(2, "0b")], failure_limit=3, deadline=LIMIT)  # 4 threads: each retry finds a free one
  try:
    session.add(0, b"p0", image("0a"))
    rec.wait(lambda: rec.failed == 1)
    time.sleep(3 * LIMIT)  # a further deadline would have fired by now
    assert (rec.failed, rec.delivered) == (1, [])
    assert len(records(caplog, STOPPED)) == 3  # noqa: PLR2004
  finally:
    release.set()  # so the stuck pool threads end


def test_a_stopped_runs_late_answer_is_ignored(
  start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  ended, calls = first_run_ended(monkeypatch, "prints"), [0]

  class Late:
    """The first match is stuck until its stop, then answers anyway; no call takes the stop, so its run ends with an answer.

    The rest of that run's are real at once (its stop is set); a retry's are real after that run's end.
    """

    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      self.inner = Matcher(probe)

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      calls[0] += 1
      if calls[0] == 1 and stall(cancel):
        return 99.0
      if cancel is not None and not cancel.cancelled:
        assert ended.wait(WAIT)
      return self.inner.match(candidate)

  monkeypatch.setattr(afis_scoring, "Matcher", Late)
  x = finger(2, "0b")
  session, rec = start([x], threads=2, failure_limit=2, deadline=LIMIT)  # as the first deadline test's
  session.add(0, b"p0", image("0a"))
  rec.wait(lambda: len(rec.delivered) == 1)
  real = max(Matcher(template("0a")).match(template("0b")), Matcher(template("0b")).match(template("0a")))
  assert rec.delivered[0].vs_prints == {x.print_id: (real,)}  # the retry's, never the stopped run's 99
  assert rec.failed == 0
  assert len(records(caplog, STOPPED)) == 1
  assert records(caplog, FAILED) == []


def test_a_press_whose_reading_runs_out_of_time_has_no_template(
  start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  stuck = image("1a")

  class StuckReading:
    """Reading `stuck` is stuck until its stop, then raises as SourceAFIS does; every other is the real one."""

    @staticmethod
    def from_image(pixels: bytes, width: int, height: int, dpi: float, *, cancel: Cancel | None = None) -> Template:
      if pixels == stuck.data and stall(cancel):
        raise Cancelled
      return Template.from_image(pixels, width, height, dpi, cancel=cancel)

  monkeypatch.setattr(afis_scoring, "Template", StuckReading)
  x = finger(2, "0b")
  session, rec = start([x], read_limit=0.3)  # a real reading takes ~35 ms
  session.add(0, b"p0", stuck)
  session.add(1, b"p1", image("0a"))
  rec.wait(lambda: len(rec.delivered) == 2)  # noqa: PLR2004
  first, second = rec.delivered
  assert (first.detail_points, first.vs_prints, first.payload.template) == (0, {}, None)
  assert math.isnan(first.off_centre)
  assert second.vs_prints[x.print_id][0] >= BAR  # the session goes on
  [warning] = [r for r in caplog.records if r.getMessage() == "Registration press 0 has no SourceAFIS template (Cancelled)"]
  assert (warning.levelno, warning.exc_info) == (logging.WARNING, None)


def test_every_matcher_call_takes_its_time_limits_stop(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
  # Each job's calls take the stop its run's deadline sets, and a press's Matcher the one its read limit sets: a call
  # without it could hang past either. Every job kind runs: an earlier press, and a print and a scan that 0a resembles.
  local = threading.local()
  given: list[tuple[str, str, bool]] = []  # where, which call, whether it got the stop
  real_score, real_limit = AfisScoringSession.__dict__["_score"], afis_scoring.time_limit

  def score(job: Any, cancel: Cancel) -> object:
    local.where, local.stop = job.kind, cancel
    return real_score(job, cancel)

  @contextmanager
  def limit(seconds: float) -> Generator[Cancel]:
    with real_limit(seconds) as cancel:
      local.where, local.stop = "reading", cancel
      yield cancel

  class Spy:
    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      given.append((local.where, "Matcher", cancel is local.stop))
      self.inner = Matcher(probe)

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      given.append((local.where, "match", cancel is local.stop))
      return self.inner.match(candidate)

  monkeypatch.setattr(AfisScoringSession, "_score", staticmethod(score))
  monkeypatch.setattr(afis_scoring, "time_limit", limit)
  monkeypatch.setattr(afis_scoring, "Matcher", Spy)
  x = finger(2, "0b", "1a")
  session, rec = start([x], [scan(x, "0b")])
  session.add(0, b"p0", image("0a"))
  session.add(1, b"p1", image("2a"))
  rec.wait(lambda: len(rec.delivered) == 2)  # noqa: PLR2004
  assert {(where, call) for where, call, _ in given} == {
    ("reading", "Matcher"),
    ("session", "match"),
    *((kind, call) for kind in ("prints", "scans", "agreement") for call in ("Matcher", "match")),
  }
  assert all(got for *_, got in given)


def test_close_stops_delivery(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
  running, release = threading.Event(), threading.Event()

  class Held:
    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      self.inner = Matcher(probe, cancel=cancel)

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      running.set()
      release.wait(WAIT)
      return self.inner.match(candidate, cancel=cancel)

  monkeypatch.setattr(afis_scoring, "Matcher", Held)
  session, rec = start([finger(2, "0b")])
  session.add(0, b"p0", image("0a"))
  assert running.wait(WAIT)
  t0 = time.monotonic()
  session.close()
  assert time.monotonic() - t0 < 0.5  # never waits on a running call  # noqa: PLR2004
  session.add(1, b"p1", image("0b"))  # a no-op once closed
  release.set()
  eventually(no_pool_threads)
  assert (rec.delivered, rec.failed) == ([], 0)


def test_logs_each_press_timing(start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
  # The D17 measure runs from the start of `add`, extraction included; its counts are of scores, never of data.
  class SlowExtraction:
    @staticmethod
    def from_image(pixels: bytes, width: int, height: int, dpi: float, *, cancel: Cancel | None = None) -> Template:
      time.sleep(0.2)
      return Template.from_image(pixels, width, height, dpi, cancel=cancel)

  monkeypatch.setattr(afis_scoring, "Template", SlowExtraction)
  caplog.set_level(logging.INFO, logger=afis_scoring.__name__)
  x, y = finger(2, "0b", "1a"), finger(3, "2a")
  session, rec = start([x, y], [scan(x, "0b"), scan(y, "2a"), scan(y, "1a")])
  session.add(0, b"p0", image("0a"))
  session.add(1, b"p1", None)
  rec.wait(lambda: len(rec.delivered) == 2)  # noqa: PLR2004
  args: list[tuple[object, ...]] = []
  for record in caplog.records:
    if record.msg == TIMING:
      assert isinstance(record.args, tuple)
      args.append(record.args)
  assert all(type(arg) is int for row in args for arg in row)  # no image, template, score or name
  [(first, first_ms, *first_counts), (second, _, *second_counts)] = args
  assert (first, first_counts, second, second_counts) == (0, [3, 3], 1, [0, 0])
  assert isinstance(first_ms, int)
  assert first_ms >= (0.2 - TICK) * 1000
