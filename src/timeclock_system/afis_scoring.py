"""Registration's scoring under the SourceAFIS rules (spec §4.2, §8): `ScoringSession`'s counterpart.

Each press's template is extracted on the caller's thread, then scored on a thread pool against the session's earlier
presses, every template of the other covered fingers and those fingers' recent confirmed scans. Every score is the
higher of the two directions (C4). A `Matcher` grows with the square of its probe's minutiae, so only the presses' own
are held; a candidate's is built inside its job for its one match and dropped.
"""

# Standard library imports
import logging
import math
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal, cast

# Third party imports
from timeclock_afis import Matcher, Template
from timeclock_schema.print_rules import OtherPrint, Press, off_centre

# First party imports
from timeclock_system.afis import SCAN_DPI
from timeclock_system.matching import FAILURE_LIMIT, PressData

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Callable, Sequence
  from uuid import UUID

  # Third party imports
  from timeclock_schema.print_rules import Bars

  # First party imports
  from timeclock_system.afis import AfisGalleryPrint, AfisScan, ScanImage

LOGGER = logging.getLogger(__name__)

AFIS_THREADS: Final = 4  # the production clocks' cores, and what D17's measure used


@dataclass(frozen=True, eq=False)
class _Job:
  """One unit of a press's scoring. R15: all but `kind` and `press_id` is biometric."""

  kind: Literal["session", "prints", "scans", "agreement"]
  press_id: int  # an agreement's is the press that first resembled its finger
  template: Template | None = field(default=None, repr=False)  # the press's; an agreement has none
  matcher: Matcher | None = field(default=None, repr=False)  # the press's
  prints: tuple[AfisGalleryPrint, ...] = field(default=(), repr=False)  # a chunk of the others, or the one an agreement is for
  scans: tuple[AfisScan, ...] = field(default=(), repr=False)  # a chunk of the scans
  earlier: tuple[tuple[int, Template, Matcher], ...] = field(default=(), repr=False)  # a session job's earlier presses


@dataclass(eq=False)
class _Pending:
  """A press not yet delivered."""

  data: PressData
  start: float  # the start of its `add`, by time.monotonic: the D17 measure runs from there
  detail_points: int
  off_centre: float
  jobs_left: int = 0
  scans_scored: int = 0
  vs_session: dict[int, float] = field(default_factory=dict)
  vs_prints: dict[UUID, tuple[float, ...]] = field(default_factory=dict)
  vs_scans: dict[UUID, float] = field(default_factory=dict)
  resembled: dict[UUID, OtherPrint] = field(default_factory=dict, repr=False)  # R15
  awaiting: set[UUID] = field(default_factory=set)  # resembled fingers whose agreement is still being worked out


class AfisScoringSession:
  """One registration's SourceAFIS scoring on a pool of `threads` threads, created with the first press that has jobs.

  `others` are every covered print but the registrant's; `scans` are confirmed scans of those fingers only. Like
  `ScoringSession`'s, `deliver` gets each scored `Press` in capture order and `fail` is called once at `failure_limit`
  failures, both under the session's lock: from a pool thread, or from `add`'s caller for a press with no template.
  After `close`, or after `fail`, neither is called again. A failed job is retried; SourceAFIS can't be cancelled, so a
  job has no deadline.
  """

  def __init__(
    self,
    others: Sequence[AfisGalleryPrint],
    scans: Sequence[AfisScan],
    bars: Bars,
    deliver: Callable[[Press[PressData]], None],
    fail: Callable[[], None],
    *,
    threads: int = AFIS_THREADS,
    failure_limit: int = FAILURE_LIMIT,
  ) -> None:
    """Prepare the session; no thread starts until a press has jobs."""
    self._others = tuple(others)
    self._by_id = {p.print_id: p for p in self._others}
    self._scans = tuple(scans)
    self._bar = bars.resemblance_bar
    self._deliver = deliver
    self._fail = fail
    self._threads = max(1, threads)
    self._limit = failure_limit
    self._lock = threading.Lock()
    # Guarded by _lock:
    self._pool: ThreadPoolExecutor | None = None
    self._presses: dict[int, tuple[Template, Matcher]] = {}  # every press with a template, for the later presses' session jobs
    self._pending: dict[int, _Pending] = {}
    self._order: deque[int] = deque()  # press_ids not yet delivered, in capture order
    self._agreements: dict[UUID, OtherPrint] = {}
    self._agreeing: set[UUID] = set()  # fingers whose agreement job is queued or running
    self._failures = 0
    self._closed = False

  @property
  def outstanding(self) -> int:
    """Presses added and not yet delivered."""
    with self._lock:
      return len(self._order)

  def add(self, press_id: int, probe: bytes, image: ScanImage | None) -> None:
    """Extract the press's template and queue its jobs; a no-op once closed. Without a template it has none, and no scores."""
    start = time.monotonic()
    template = matcher = None
    if image is not None:
      try:
        template = Template.from_image(image.data, image.width, image.height, SCAN_DPI)
        matcher = Matcher(template)
      except KeyboardInterrupt, SystemExit:
        raise
      except BaseException as e:  # noqa: BLE001  # a ValueError for a bad size; pyo3's PanicException is a BaseException
        LOGGER.warning("Registration press %d has no SourceAFIS template (%s)", press_id, type(e).__name__)
        template = matcher = None
    points = [] if template is None else template.minutiae
    offset = math.nan if template is None else off_centre(points, template.width, template.height)
    with self._lock:
      if self._closed:
        return
      pending = _Pending(PressData(probe, image, template), start, len(points), offset)
      self._pending[press_id] = pending
      self._order.append(press_id)
      if template is not None and matcher is not None:
        earlier = tuple((i, t, m) for i, (t, m) in self._presses.items())
        self._presses[press_id] = template, matcher
        n = self._threads
        jobs = [
          _Job("session", press_id, template, matcher, earlier=earlier),
          *(_Job("prints", press_id, template, matcher, prints=self._others[k::n]) for k in range(min(n, len(self._others)))),
          *(_Job("scans", press_id, template, matcher, scans=self._scans[k::n]) for k in range(min(n, len(self._scans)))),
        ]
        pending.jobs_left = len(jobs)
        for job in jobs:
          self._submit(job)
      self._deliver_ready()

  def close(self) -> None:
    """Drop every queued job and stop delivering; returns at once, while a running call finishes on its own."""
    with self._lock:
      self._close_locked()

  def _close_locked(self) -> None:
    if self._closed:
      return
    self._closed = True
    # Frees the presses' Matchers and images now, not when the scanner's callbacks' reference cycle is collected.
    self._presses.clear()
    self._pending.clear()
    self._order.clear()
    if self._pool is not None:
      self._pool.shutdown(wait=False, cancel_futures=True)

  def _submit(self, job: _Job) -> None:
    # Under _lock, never once closed: a shut-down pool refuses work.
    if self._pool is None:
      self._pool = ThreadPoolExecutor(self._threads, thread_name_prefix="matcher-afis")
    self._pool.submit(self._run, job)

  def _run(self, job: _Job) -> None:
    # A pool thread: scored outside _lock, recorded and delivered under it. A scoring failure is handled here: in the
    # pool's future no one would see it.
    try:
      result = self._score(job)
    except KeyboardInterrupt, SystemExit:
      raise
    except BaseException as e:  # noqa: BLE001  # every failure counts toward the limit; pyo3's PanicException is a BaseException
      with self._lock:
        if self._closed:
          return
        # R15: the error's type only, never its message's arguments.
        LOGGER.warning("Registration SourceAFIS scoring failed (%s, %s job), retrying", type(e).__name__, job.kind)
        self._failures += 1
        if self._failures < self._limit:
          self._submit(job)
          return
        LOGGER.warning("Registration SourceAFIS scoring failed %d times; the registration ends", self._failures)
        self._close_locked()
        self._fail()
      return
    with self._lock:
      if not self._closed:
        self._record(job, result)
        self._deliver_ready()

  @staticmethod
  def _score(job: _Job) -> object:
    if job.kind == "agreement":
      [p] = job.prints
      ts, n = p.templates, range(len(p.templates))
      # Each template's Matcher in turn, never all of them at once, scores the others; the diagonal is ignored.
      one_way = [[0.0 if i == j else m.match(ts[j]) for j in n] for i, m in enumerate(map(Matcher, ts))]
      agreement = tuple(tuple(max(one_way[i][j], one_way[j][i]) for j in n) for i in n)
      measures = tuple((len(t.minutiae), off_centre(t.minutiae, t.width, t.height)) for t in ts)
      return OtherPrint(p.print_id, p.employee_id, p.finger, measures, agreement)
    press, matcher = job.template, job.matcher
    assert press is not None and matcher is not None  # every press job has them
    match job.kind:
      case "session":
        return {i: max(matcher.match(t), m.match(press)) for i, t, m in job.earlier}
      case "prints":
        return {p.print_id: tuple(max(matcher.match(t), Matcher(t).match(press)) for t in p.templates) for p in job.prints}
      case "scans":
        best: dict[UUID, float] = {}
        for s in job.scans:
          score = max(matcher.match(s.template), Matcher(s.template).match(press))
          best[s.fingerprint_id] = max(score, best.get(s.fingerprint_id, score))
        return best

  def _record(self, job: _Job, result: object) -> None:  # noqa: C901  # one result's bookkeeping, read top to bottom
    if job.kind == "agreement":
      other = cast("OtherPrint", result)
      self._agreements[other.print_id] = other
      self._agreeing.discard(other.print_id)
      for pending in self._pending.values():
        if other.print_id in pending.awaiting:
          pending.awaiting.discard(other.print_id)
          pending.resembled[other.print_id] = other
      return
    pending = self._pending[job.press_id]
    pending.jobs_left -= 1
    hits: list[UUID] = []
    match job.kind:
      case "session":
        pending.vs_session = cast("dict[int, float]", result)
      case "prints":
        rows = cast("dict[UUID, tuple[float, ...]]", result)
        pending.vs_prints.update(rows)
        hits = [pid for pid, row in rows.items() if max(row, default=-math.inf) >= self._bar]
      case "scans":
        best = cast("dict[UUID, float]", result)
        for pid, score in best.items():
          pending.vs_scans[pid] = max(score, pending.vs_scans.get(pid, score))
        pending.scans_scored += len(job.scans)
        hits = [pid for pid, score in best.items() if score >= self._bar]
    # A finger reaching the bar by a print or a scan alone: the shared Session judges either by its print (Review Focus 3).
    for pid in hits:
      if (known := self._agreements.get(pid)) is not None:
        pending.resembled[pid] = known
        continue
      pending.awaiting.add(pid)
      if pid not in self._agreeing:
        self._agreeing.add(pid)
        self._submit(_Job("agreement", job.press_id, prints=(self._by_id[pid],)))

  def _deliver_ready(self) -> None:
    while self._order and (p := self._pending[self._order[0]]).jobs_left == 0 and not p.awaiting:
      press_id = self._order.popleft()
      del self._pending[press_id]
      LOGGER.info(
        "Registration press %d scored in %d ms against %d print templates and %d scans",
        press_id,
        round((time.monotonic() - p.start) * 1000),
        sum(map(len, p.vs_prints.values())),
        p.scans_scored,
      )
      self._deliver(Press(press_id, p.detail_points, p.off_centre, p.vs_session, p.vs_prints, p.vs_scans, p.resembled, p.data))
