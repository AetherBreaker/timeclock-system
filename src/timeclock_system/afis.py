"""SourceAFIS as the clock uses it: the scanner's resolution and image, the gallery, scoring and its own result."""

# Standard library imports
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol

# Third party imports
from timeclock_afis import Cancel, Matcher, Template
from timeclock_schema.enums import ScanResult

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Generator, Mapping, Sequence
  from uuid import UUID

  # Third party imports
  from timeclock_schema.enums import Finger

SCAN_DPI: Final = 512.0
"""The reader's image resolution, given to every `Template.from_image` and so to what is stored."""

AFIS_CALL_LIMIT_SECS: Final = 5.0
"""A punch's or a press's SourceAFIS work normally takes well under a second; past this it is stopped (D20)."""


@contextmanager
def time_limit(seconds: float) -> Generator[Cancel]:
  """A fresh `Cancel` that a daemon timer sets after `seconds`; the timer is cancelled however the block ends."""
  cancel = Cancel()
  timer = threading.Timer(seconds, cancel.cancel)
  timer.daemon = True
  timer.start()
  try:
    yield cancel
  finally:
    timer.cancel()


@dataclass(frozen=True)
class ScanImage:
  """The raw image of one capture."""

  data: bytes = field(repr=False)  # R15: biometric, like a template
  width: int
  height: int


@dataclass(frozen=True, slots=True)
class AfisGalleryPrint:
  """One finger's active SourceAFIS version as the matcher consumes it; a scan scores the best of its templates."""

  print_id: UUID  # the fingerprint's id, as `GalleryPrint.print_id`
  employee_id: int
  finger: Finger
  templates: tuple[Template, ...]


@dataclass(frozen=True, slots=True)
class AfisScan:
  """One confirmed scan of the last `SCAN_DAYS` days, read as a SourceAFIS template: what a new press is screened against."""

  scan_id: UUID
  fingerprint_id: UUID
  employee_id: int
  template: Template


@dataclass(frozen=True, slots=True)
class AfisScored:
  """A covered print with its SourceAFIS score for one scan."""

  print_id: UUID
  employee_id: int
  finger: Finger
  score: float


@dataclass(frozen=True, slots=True)
class AfisAnswer:
  """SourceAFIS's answer for one scan: `result` None means no result (no image, or none SourceAFIS could read).

  `best` is the top score, `other` the top score of a different employee; `scores` are every covered print's, in gallery
  order; `ms` is how long extraction and scoring took.
  """

  result: ScanResult | None
  best: AfisScored | None
  other: AfisScored | None
  scores: tuple[tuple[UUID, float], ...]
  ms: int | None


class AfisScorer(Protocol):
  """Scores a scan's image against the SourceAFIS gallery."""

  def score(self, image: ScanImage, gallery: Sequence[AfisGalleryPrint], cancel: Cancel) -> dict[UUID, float] | None:
    """Return every print's score, or None when no template could be made from `image`; `Cancelled` once `cancel` is set."""
    ...


class SourceAfisScorer:
  """The real scorer: the scan is the probe, and a print scores the best of its templates (spec §4.1)."""

  def score(self, image: ScanImage, gallery: Sequence[AfisGalleryPrint], cancel: Cancel) -> dict[UUID, float] | None:
    """Return every print's score, or None when SourceAFIS can't extract a template from `image`.

    Raises:
      Cancelled: `cancel` was set: a time limit, not an unreadable image, so it isn't caught here.
    """
    try:
      matcher = Matcher(Template.from_image(image.data, image.width, image.height, SCAN_DPI, cancel=cancel), cancel=cancel)
    except ValueError:
      return None
    return {p.print_id: max((matcher.match(t, cancel=cancel) for t in p.templates), default=0.0) for p in gallery}


def decide_afis(
  scores: Mapping[UUID, float] | None, gallery: Sequence[AfisGalleryPrint], min_score: float, margin: float, ms: int | None
) -> AfisAnswer:
  """SourceAFIS's own result, by the old matcher's rules: no match at 0, too weak under `min_score`, too close by `margin`."""
  if scores is None:
    return AfisAnswer(None, None, None, (), ms)
  scored = [AfisScored(p.print_id, p.employee_id, p.finger, scores[p.print_id]) for p in gallery if p.print_id in scores]
  best = max(scored, key=lambda s: s.score, default=None)  # max keeps the first of equal scores: gallery order
  other = None if best is None else max((s for s in scored if s.employee_id != best.employee_id), key=lambda s: s.score, default=None)
  if best is None or best.score <= 0:
    result = ScanResult.NO_MATCH
  elif best.score < min_score:
    result = ScanResult.TOO_WEAK
  elif margin > 0 and best.score - (0 if other is None else other.score) < margin:
    result = ScanResult.TOO_CLOSE
  else:
    result = ScanResult.MATCHED
  return AfisAnswer(result, best, other, tuple((s.print_id, s.score) for s in scored), ms)
