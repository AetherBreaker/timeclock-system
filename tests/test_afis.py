"""Tests for SourceAFIS's scoring, its own result and the matcher setting's decision table (spec §4.2)."""

# Standard library imports
import gzip
import time
from pathlib import Path
from uuid import UUID, uuid4

# Third party imports
import pytest
from timeclock_afis import Cancel, Cancelled, Matcher, Template
from timeclock_schema.enums import Finger, FingerprintMatcher, MatcherName, ScanResult

# First party imports
from timeclock_system.afis import (
  SCAN_DPI,
  AfisAnswer,
  AfisGalleryPrint,
  AfisScored,
  ScanImage,
  SourceAfisScorer,
  decide_afis,
  time_limit,
)
from timeclock_system.scanner import ScanReport, ScoredPrint, choose

FIXTURES = Path(__file__).parent / "fixtures" / "afis"
WIDTH, HEIGHT = 384, 290
ACCEPT = 40.0  # afis_match_min_score's default

A, A2, B = uuid4(), uuid4(), uuid4()
GALLERY = (
  AfisGalleryPrint(A, 1, Finger.RIGHT_THUMB, ()),
  AfisGalleryPrint(A2, 1, Finger.LEFT_INDEX, ()),
  AfisGalleryPrint(B, 2, Finger.RIGHT_THUMB, ()),
)


def ridges(name: str) -> bytes:
  return gzip.decompress((FIXTURES / f"{name}.raw.gz").read_bytes())


# -- decide_afis ----------------------------------------------------------------------------------------------------


def test_no_scores_give_no_result() -> None:
  answer = decide_afis(None, GALLERY, ACCEPT, 0.0, 12)
  assert answer == AfisAnswer(None, None, None, (), 12)


def test_an_empty_gallery_is_no_match() -> None:
  assert decide_afis({}, (), ACCEPT, 0.0, 5).result is ScanResult.NO_MATCH


def test_a_best_of_zero_is_no_match() -> None:
  answer = decide_afis({A: 0.0, A2: 0.0, B: 0.0}, GALLERY, 0.0, 0.0, 5)
  assert answer.result is ScanResult.NO_MATCH


def test_under_the_minimum_is_too_weak() -> None:
  answer = decide_afis({A: 39.5, A2: 3.0, B: 10.0}, GALLERY, ACCEPT, 0.0, 5)
  assert answer.result is ScanResult.TOO_WEAK
  assert answer.best == AfisScored(A, 1, Finger.RIGHT_THUMB, 39.5)


def test_a_lead_under_the_margin_is_too_close() -> None:
  # The other is the best of a different employee: A2 (same employee) is passed over.
  answer = decide_afis({A: 60.0, A2: 58.0, B: 50.0}, GALLERY, ACCEPT, 15.0, 5)
  assert answer.result is ScanResult.TOO_CLOSE
  assert answer.other == AfisScored(B, 2, Finger.RIGHT_THUMB, 50.0)


def test_a_zero_margin_has_no_rule() -> None:
  answer = decide_afis({A: 60.0, A2: 58.0, B: 59.0}, GALLERY, ACCEPT, 0.0, 5)
  assert answer.result is ScanResult.MATCHED


def test_a_strong_lead_matches_with_every_score_in_gallery_order() -> None:
  answer = decide_afis({B: 10.0, A: 80.0, A2: 20.0}, GALLERY, ACCEPT, 15.0, 7)
  assert answer.result is ScanResult.MATCHED
  assert answer.best == AfisScored(A, 1, Finger.RIGHT_THUMB, 80.0)
  assert answer.other == AfisScored(B, 2, Finger.RIGHT_THUMB, 10.0)
  assert answer.scores == ((A, 80.0), (A2, 20.0), (B, 10.0))
  assert answer.ms == 7  # noqa: PLR2004


def test_ties_go_to_gallery_order() -> None:
  answer = decide_afis({A: 50.0, A2: 50.0, B: 50.0}, GALLERY, ACCEPT, 0.0, 5)
  assert answer.best is not None
  assert answer.best.print_id == A
  assert answer.other is not None
  assert answer.other.print_id == B


# -- choose ---------------------------------------------------------------------------------------------------------


def old_report(result: ScanResult, print_id: UUID | None = None, employee_id: int = 1) -> ScanReport:
  best = None if print_id is None else ScoredPrint(print_id, employee_id, Finger.RIGHT_THUMB, 80)
  return ScanReport(result, best, None, (), 20)


def afis_answer(result: ScanResult | None, print_id: UUID | None = None, employee_id: int = 1) -> AfisAnswer:
  best = None if print_id is None else AfisScored(print_id, employee_id, Finger.RIGHT_THUMB, 50.0)
  return AfisAnswer(result, best, None, (), 9)


OLD_A = old_report(ScanResult.MATCHED, A)
OLD_MISS = old_report(ScanResult.NO_MATCH, A)
AFIS_B = afis_answer(ScanResult.MATCHED, B, 2)
AFIS_WEAK = afis_answer(ScanResult.TOO_WEAK, A)
AFIS_NONE = AfisAnswer(None, None, None, (), None)
SA, ANY, OLD = FingerprintMatcher.SOURCEAFIS, FingerprintMatcher.SOURCEAFIS_ANY, FingerprintMatcher.OLD


@pytest.mark.parametrize(
  ("old", "afis", "setting", "covered", "expected"),
  [
    # OLD: the old matcher's result, whatever SourceAFIS said.
    (OLD_A, AFIS_B, OLD, {A, B}, (ScanResult.MATCHED, MatcherName.OLD, A, 1)),
    (OLD_MISS, AFIS_B, OLD, {A, B}, (ScanResult.NO_MATCH, None, None, None)),
    (old_report(ScanResult.TOO_CLOSE, A), AFIS_NONE, OLD, set(), (ScanResult.TOO_CLOSE, None, None, None)),
    # SOURCEAFIS: its acceptance decides, over an old match of someone else.
    (OLD_A, AFIS_B, SA, {A, B}, (ScanResult.MATCHED, MatcherName.SOURCEAFIS, B, 2)),
    (OLD_MISS, AFIS_B, SA, {B}, (ScanResult.MATCHED, MatcherName.SOURCEAFIS, B, 2)),
    # SOURCEAFIS: an old match counts only for an uncovered print.
    (OLD_A, AFIS_WEAK, SA, {A}, (ScanResult.TOO_WEAK, None, None, None)),
    (OLD_A, AFIS_WEAK, SA, {B}, (ScanResult.MATCHED, MatcherName.OLD, A, 1)),
    (OLD_MISS, AFIS_WEAK, SA, {B}, (ScanResult.TOO_WEAK, None, None, None)),
    # SOURCEAFIS with no answer: not accepting, and NO_MATCH when nothing else counts.
    (OLD_A, AFIS_NONE, SA, {A}, (ScanResult.NO_MATCH, None, None, None)),
    (OLD_A, AFIS_NONE, SA, set(), (ScanResult.MATCHED, MatcherName.OLD, A, 1)),
    (OLD_MISS, AFIS_NONE, SA, set(), (ScanResult.NO_MATCH, None, None, None)),
    # SOURCEAFIS_ANY: an old match counts for any print.
    (OLD_A, AFIS_WEAK, ANY, {A}, (ScanResult.MATCHED, MatcherName.OLD, A, 1)),
    (OLD_A, AFIS_NONE, ANY, {A}, (ScanResult.MATCHED, MatcherName.OLD, A, 1)),
    (OLD_A, AFIS_B, ANY, {A, B}, (ScanResult.MATCHED, MatcherName.SOURCEAFIS, B, 2)),
    (OLD_MISS, AFIS_WEAK, ANY, {A}, (ScanResult.TOO_WEAK, None, None, None)),
  ],
)
def test_choose_follows_the_decision_table(
  old: ScanReport,
  afis: AfisAnswer,
  setting: FingerprintMatcher,
  covered: set[UUID],
  expected: tuple[ScanResult, MatcherName | None, UUID | None, int | None],
) -> None:
  assert choose(old, afis, setting, covered) == expected


# -- SourceAfisScorer -----------------------------------------------------------------------------------------------


def test_a_print_scores_its_own_image() -> None:
  pixels = ridges("ridges-2a")
  templates = tuple(Template.from_image(p, WIDTH, HEIGHT, SCAN_DPI) for p in (ridges("ridges-0a"), pixels))
  own = AfisGalleryPrint(A, 1, Finger.LEFT_INDEX, templates)
  scores = SourceAfisScorer().score(ScanImage(pixels, WIDTH, HEIGHT), [own], Cancel())
  assert scores is not None
  assert scores[A] >= 40  # noqa: PLR2004  # the best of the print's templates: its own


def test_a_blank_image_scores_zero() -> None:
  gallery = [AfisGalleryPrint(A, 1, Finger.LEFT_INDEX, (Template.from_image(ridges("ridges-2a"), WIDTH, HEIGHT, SCAN_DPI),))]
  assert SourceAfisScorer().score(ScanImage(bytes(WIDTH * HEIGHT), WIDTH, HEIGHT), gallery, Cancel()) == {A: 0.0}


def test_a_wrong_pixel_count_gives_no_scores() -> None:
  assert SourceAfisScorer().score(ScanImage(b"pixels", 2, 2), GALLERY, Cancel()) is None


def test_source_afis_scorer_stops_on_a_set_cancel() -> None:
  # Not an unreadable image: the caller's time limit, so it propagates.
  cancel = Cancel()
  cancel.cancel()
  with pytest.raises(Cancelled):
    SourceAfisScorer().score(ScanImage(ridges("ridges-2a"), WIDTH, HEIGHT), GALLERY, cancel)


def test_source_afis_scorer_hands_its_cancel_to_the_matcher_and_every_match(monkeypatch: pytest.MonkeyPatch) -> None:
  # A set flag stops the reading first (above): this pins the punch's time limit reaching the calls after it.
  given: list[tuple[str, bool]] = []
  limit = Cancel()

  class Spy:
    def __init__(self, probe: Template, *, cancel: Cancel | None = None) -> None:
      given.append(("Matcher", cancel is limit))
      self.inner = Matcher(probe)

    def match(self, candidate: Template, *, cancel: Cancel | None = None) -> float:
      given.append(("match", cancel is limit))
      return self.inner.match(candidate)

  monkeypatch.setattr("timeclock_system.afis.Matcher", Spy)
  templates = tuple(Template.from_image(ridges(n), WIDTH, HEIGHT, SCAN_DPI) for n in ("ridges-0a", "ridges-2a"))
  gallery = [AfisGalleryPrint(A, 1, Finger.LEFT_INDEX, templates), AfisGalleryPrint(B, 2, Finger.RIGHT_THUMB, templates[:1])]
  assert SourceAfisScorer().score(ScanImage(ridges("ridges-2a"), WIDTH, HEIGHT), gallery, limit) is not None
  assert given == [("Matcher", True), ("match", True), ("match", True), ("match", True)]


# -- time_limit -----------------------------------------------------------------------------------------------------


def test_time_limit_sets_its_cancel_after_the_limit() -> None:
  with time_limit(0.05) as cancel:
    time.sleep(0.2)
    assert cancel.cancelled


def test_time_limit_clears_its_timer_on_exit() -> None:
  # However the block ends: by its end or by an exception.
  with time_limit(0.1) as left:
    pass
  with pytest.raises(ValueError, match="boom"), time_limit(0.1) as raised:
    raise ValueError("boom")
  time.sleep(0.2)
  assert not left.cancelled
  assert not raised.cancelled
