# SourceAFIS port — design

Draft, 2026-12-04, awaiting the owner's approval. Points marked *(owner)* are the owner's decisions; "Claude's call" is
open to correction.

## Intent

The clocks match fingerprints with bozorth3 (the patched libfprint in timeclock-extras). An offline replay of saved
production scans (kept locally, not published) found SourceAFIS for Java 3.18.1 clearly more accurate, with no
wrong-person accepts at a usable threshold. The clocks run Python and have no JVM, so we need SourceAFIS's template
extraction and matching as a native library Python can call: a Rust re-implementation with Python bindings.

- *(owner)* **Exact parity** with Java SourceAFIS 3.18.1, down to the order of calculations. Optimisation is a separate
  review afterwards.
- *(owner)* **Methods, not code.** The port follows SourceAFIS's algorithm and its parameter values; it does not copy
  Java's code, coding patterns, control flow or project organisation. The Java source is the reference for what each
  stage computes and in which order. Arithmetic order is kept wherever it affects a result: floating-point sums,
  tie-breaks, rounding. Everything else is ours: module layout, types, names, comments and data structures.
- *(owner)* **No licence file.** The README credits SourceAFIS and its author. The repo is public only so Coolify can
  build without GitHub credentials; this is not a release. Packages go to SFTPyPI.
- *(owner)* **Saved scans must convert to templates**, so the switch-over can enrol people without re-registering them
  (see `template-rebuild-from-scans` in the owner's notes). The clock saves raw 8-bit grayscale pixels with width and
  height (`fingerprint_scans.image`, `image_width`, `image_height`), not image files. A raw-pixel input therefore covers
  this, and the port needs no image-file decoder.

## Goals, non-goals, anti-goals

Goals:

1. From raw 8-bit grayscale pixels, width, height and dpi, build a template identical to the one Java builds from the
   same pixels.
2. Convert templates to and from bytes in Java's CBOR layout: the port reads templates Java wrote, and Java reads the
   port's.
3. A matcher: prepare a probe once, then score candidates, with scores bit-identical to Java's (`double`).
4. A Python package exposing 1–3, with wheels on SFTPyPI.
5. A local parity harness that proves 1–3 on saved production scans, stage by stage.

Non-goals:

- Switching the clocks over: enrolment from saved scans, thresholds, the database column, rollout. That is a separate
  project built on this library.
- Image-file decoding (PNG, BMP, WSQ and the like), ISO/ANSI template import and export, Java's foreign-template
  import, its deprecated API, and its public debug-feed API ("transparency").
- Speed work *(owner)*, beyond what falls out naturally.
- Tests in CI *(owner)*: local for now; addressed if it's ever needed.
- Platforms other than the clocks and this workstation, such as aarch64 or the Android kiosk candidate. Rust makes them
  straightforward later.
- Following later SourceAFIS releases. 3.18.1 is the fixed reference.

Anti-goals:

- Any Java source, comment or structure copied into the repo; a licence file.
- Production scans, templates, scores or punch figures anywhere public: repo, commits, PRs, issues.
- A port that is "close". Until exact parity is proven, every mismatch is a bug. Afterwards, the only departures from
  Java are the deliberate swaps described under "After parity".

## Approaches *(owner picked 1)*

1. **Stage by stage against Java's own debug feed (picked).** Java SourceAFIS hands out every intermediate result
   through its debug feed. A Java recorder saves that feed for each sample scan, and each Rust stage is checked against
   Java's output for the same input as it is written. A mismatch shows up at the stage that causes it. The cost is that
   the harness must read Java's feed formats.
2. **End to end only.** Port everything, then compare final templates and scores. The harness is simpler, but a
   last-bit difference early in the pipeline surfaces as one wrong minutia at the end. Finding its source means
   instrumenting both sides anyway.
3. **Dropped: compiling Java SourceAFIS to a native library (GraalVM).** It would match by construction, but it ships
   their code (bringing their licence back), makes a binary of roughly 30 MB, and leaves nothing for us to optimise.

## The repo *(Claude's calls)*

- New public repo **`timeclock-afis`** (`AetherBreaker/timeclock-afis`), a sibling of the other timeclock repos in the
  workspace. The name avoids "SourceAFIS", their product name, so ours isn't mistaken for an official build.
- Set up with aeth_devkit's setup-project, like devkit-poe-complete, but as a PyO3 extension module
  (`bindings = "pyo3"`, Python package `timeclock_afis`). The Rust core has no Python dependency; a thin PyO3 layer sits
  on top.
- Wheels: CPython 3.14 for `x86_64-unknown-linux-gnu` (manylinux, for the clocks) and `x86_64-pc-windows-msvc` (this
  workstation and the harness). The release workflow is the workspace's usual one: a tag builds the wheels and sdist
  and publishes to SFTPyPI. Releases are run from the main session.
- README: what the package is, its API, and the credit: "Implements the fingerprint extraction and matching method of
  SourceAFIS (<https://sourceafis.machinezoo.com/>) by Robert Važan, version 3.18.1. Not affiliated with or endorsed by
  SourceAFIS."

## Python API *(Claude's call)*

```python
from timeclock_afis import Matcher, Template

template = Template.from_image(pixels, width, height, dpi=500.0)  # pixels: bytes, row-major, 1 byte per pixel
data = template.to_bytes()
template = Template.from_bytes(data)  # Java- or port-written; ValueError if invalid
score = Matcher(probe_template).match(candidate_template)  # float; caller applies its own threshold
```

- `pixels` is exactly what libfprint returns and `fingerprint_scans.image` stores. A length other than
  `width * height` raises `ValueError`, as does a dpi outside Java's accepted range (20 to 20,000). The U.are.U 4500 is
  512 dpi; the replay passed 512.
- An empty or blank image gives a template with no minutiae, which matches nothing (score 0), as in Java.
- Extraction and matching release the GIL. `Template` is immutable and safe to share across threads.
- Loading a template does what Java does on load: it re-sorts the minutiae and builds the edge table. A loaded template
  is ready to match.

## Parity target *(owner: exact)*

- **Reference:** SourceAFIS for Java 3.18.1 from Maven Central, run on `eclipse-temurin:21` (x86_64 HotSpot) in Docker.
  This is the setup the replay used.
- **Exact means:** for every image in the test set:
  - every debug-feed stage output is identical: doubles and floats bit for bit, plus integers, booleans, and the order
    of every list;
  - the template bytes are identical except for the version string;
  - every score is bit-identical.
- **Version string:** Java writes `"3.18.1-java"` into the template, and the port writes `"<its own version>-timeclock-afis"`.
  Java doesn't validate the field, so templates still cross-read.

### Exactness traps found in recon (2026-12-04)

These were measured on Temurin 21 with a probe comparing `Math` against `StrictMath` (fdlibm), with correct rounding
checked in mpmath at 300 bits.

1. **sin, cos, pow are HotSpot intrinsics, not fdlibm.** They differ from fdlibm in the last bit on about 3% of inputs,
   and are correctly rounded on all but about 0.1–0.15%.
   - **Fixed tables:** SourceAFIS uses them in two image-independent tables: the pixelwise-orientation sampling plan
     (1,000 samples, 1,805 draws) and the oriented-smoothing lines (43 angles). Every value in those tables is either
     correctly rounded or, in 5 offset cases, rounds to the same integer offset as the correctly rounded value.
   - **Image-dependent use:** only the inner-minutiae filter (direction vector × displacement, rounded to an integer).
     A difference there needs a product within one ulp of .5; the harness would catch it.
   - **Conclusion:** the port uses correctly rounded sin, cos and pow (CORE-MATH class), not fdlibm or the platform
     libm. fdlibm would change the plan's orientation vectors.
2. **atan2 is fdlibm.** `Math.atan2` matched `StrictMath.atan2` on all 2.36 million inputs tried. The port needs an
   fdlibm-exact atan2 (e.g. a musl-derived one), checked against Java by a sweep.
3. **sqrt** is IEEE-exact everywhere; nothing to do.
4. **`Math.round(double)`** rounds ties toward +∞ (exact `floor(x + 0.5)`), unlike Rust's `round` (ties away from zero).
5. **Java integer overflow wraps**, and two places rely on it:
   - the sampling plan's seed: `PRIME * PRIME * PRIME` is computed in 32 bits, then widened to 64;
   - the minutia ordering key: `((x * PRIME) + y) * PRIME` in 32 bits.

   The port uses wrapping arithmetic wherever Java can overflow, so debug and release builds agree.
6. **Casts:** `(int)` of a double truncates, saturates and maps NaN to 0, as Rust's `as` does; `(short)` wraps.
7. **`float` arithmetic** where Java uses `float` (matcher, edge shapes, minutia directions) stays f32. There is no FMA
   contraction: never `mul_add`.
8. **Matcher queue ties:** the queue is ordered by edge length only, so equal lengths come out in
   `java.util.PriorityQueue`'s binary-heap order (its sift-up/sift-down rules). The port needs a heap with the same
   rules; Rust's `BinaryHeap` differs. The gap-filter queue has a total order, so any heap works there.
9. **Sorts** are stable (TimSort), and Rust's stable sort matches. Comparators that use `Double.compare` order −0.0
   before 0.0.
10. **Hash maps:** Java's are used only for lookups or iterated after sorting their keys. No iteration-order dependence
    was found, but the builder confirms this per stage.

## Proving it: the parity harness *(approach 1)*

- **Java recorder** (harness only; it pulls SourceAFIS from Maven Central and runs on `eclipse-temurin:21`):
  - for each scan, it extracts the template with a debug-feed listener that keeps every key, then saves the feed and the
    template bytes;
  - for match pairs, it saves the score, and the matcher feed for a sample of pairs.
- **Extractor keys, in pipeline order:** decoded-image, scaled-image, blocks, histogram, smoothed-histogram, contrast,
  absolute-contrast-mask, relative-contrast-mask, combined-mask, filtered-mask, equalized-image, pixelwise-orientation,
  block-orientation, smoothed-orientation, parallel-smoothing, orthogonal-smoothing, binarized-image,
  filtered-binary-image, pixel-mask, inner-mask, removed-dots, removed-pores, removed-gaps, removed-tails,
  removed-fragments, traced-skeleton, skeleton-minutiae, inner-minutiae, removed-minutia-clouds, top-minutiae,
  shuffled-minutiae, edge-table.
- **Matcher keys:** edge-hash, roots, pairing, score, best-pairing, best-score, best-match.
- **Rust side:** each stage is callable on its own and is tested with *Java's recorded inputs* for that stage, so an
  earlier stage's error can't carry forward, and its output is compared with Java's recorded output. The harness also
  runs end to end from pixels. Stage access sits behind a cargo feature that published wheels don't enable, so the
  public API stays the three calls above.
- **Comparison:** the harness compares decoded values, not the feed's bytes. Template bytes are compared directly, with
  the version field masked.
- **Order of work:**
  1. The template format and the matcher, checked against Java-made templates: scores and the matcher keys.
  2. Extractor stages in pipeline order.
  3. End to end.
- **Test data** *(owner: local)*:
  - **Source:** saved scans from the production database's `fingerprint_scans` (pixels, width, height), exported by
    `psql` through `docker exec` on Coolify_Server. Scans are kept 28 days, so each run takes what exists then.
  - **Scope:** every saved scan with an image is extracted. For scores, every scan is matched against a pool of other
    scans, as in the replay; the full matcher feed is recorded for a sample of those pairs.
  - **Storage** *(owner)*: the export, the recordings and the outputs live in a gitignored folder in the repo for the
    length of the porting work, but never more than 28 days after export, which matches production's own limit for
    scan images. If the work runs longer, the main session re-exports and re-records. Everything is deleted when the
    port is done.
  - The main session runs each export and recording, since subagents may not have production access. Implementers
    compare against what is on disk.
- **Committed** *(Claude's call)*:
  - the harness code: the Java recorder and its Docker/Maven setup, and Rust comparison tests that skip when no
    recording is present;
  - a regression suite built from *non-production* inputs, which runs with no export and no Docker. It holds:
    - generated, non-biometric ridge images, with Java's templates, debug feeds and scores for them;
    - Java's two fixed tables (the sampling plan and the smoothing lines);
    - `PriorityQueue` tie-order sequences for the heap unit tests.

    This suite guards the "after parity" swaps and any later optimisation.
- **Never committed:** anything derived from production scans (pixels, recordings, templates, scores).

## After parity: swapping out Java's quirks *(owner)*

Once the whole port matches Java exactly, test each Java-specific rounding and math behaviour to see whether it
actually matters. Where it doesn't, replace it with a more standard version, provided that simplifies the code or the
dependency graph, or moves us to a more reliably maintained dependency.

- **Candidates** *(Claude's list)*:
  - correctly rounded sin, cos and pow, replaced by the `libm` crate (maintained by the Rust project), which would also
    supply atan2, leaving one maths dependency. Rust's built-in `sin` and the like are *not* candidates: they call the
    operating system's maths library, so Linux and Windows would build different templates.
  - Java's tie order in the matcher queue, replaced by Rust's `BinaryHeap`, dropping our own heap;
  - Java's round-half-up, replaced by Rust's `round`. This gains little.

  The 32-bit wrap-arounds and the f32 arithmetic aren't candidates: there is no simpler standard version, only a
  different one.
- **What counts as "doesn't matter"** *(owner)*:
  1. **First test: no match result changes.** Compare the exact version with the swapped one across the whole pool. A
     swap passes outright if no pair crosses the threshold in either direction and no scan's top candidate changes.
     Small score changes are allowed.
  2. **Second test, for a swap that changes some results: no loss of accuracy.** On the replay's labelled scans, the
     first-try accept rate is no lower and wrong-person accepts stay at zero. Labelling and the paired comparison
     reuse the replay harness, locally.
  - *(Claude's call)* The threshold is the one the switch-over project picks. Until there is one, use 40, which is
    SourceAFIS's own recommendation and what the replay used.
- *(Claude's calls)*:
  - The review runs before the clocks store any template from this library, so no saved template ever needs
    rebuilding.
  - The exact-parity version is tagged, so we can always return to it.
  - The results and the swaps that pass go to the owner before any is applied.

## Delivery *(Claude's call)*

Implementers work at **high** effort: like aeth_ext, this is a sensitive library others depend on. Each task is
"implement this stage from the reference and pass its recorded keys". The plan doesn't restate SourceAFIS stage by
stage, which would sit badly with "methods, not code".

## Done when

- On every saved scan in a fresh export, every extractor key matches Java's exactly, and the template bytes match apart
  from the version field.
- Every score in the replay-sized pool is bit-identical to Java's, and the matcher keys match on the sampled pairs.
- Java reads templates the port wrote, and the port reads templates Java wrote, with the same scores.
- The first release is on SFTPyPI with the Linux and Windows wheels, and the README carries the credit.

## Left to the builder

- **CBOR:** the library, and the exact byte layout Jackson writes (field order, integer widths, float32 encoding,
  definite or indefinite lengths), worked out from Java-written templates.
- **Correctly rounded math:** the crate (or own code) for sin, cos and pow, verified against the probe's values; and
  the fdlibm-exact atan2.
- **Reading Java's debug feeds:** most keys are CBOR; the skeleton, edge hash and pairing keys have their own shapes.
- **Pixel and dpi conventions:** follow Java's raw-pixel constructor, checked against the decoded-image and
  scaled-image keys.
- **Structure:** module layout, internal types, the matcher's per-thread scratch space, and error types beyond the
  `ValueError` cases above.
- **Harness scale:** how many scans go into the match pool and how many pairs get a full matcher feed, within a
  reasonable run time. Java scored the replay's full pool in a few minutes.
