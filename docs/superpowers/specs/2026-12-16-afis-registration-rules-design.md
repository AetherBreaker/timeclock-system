# SourceAFIS registration rules

The owner's decisions are in `2026-12-15-afis-registration-rules-decisions.md`. Below, (D*n*) cites the owner's
decision *n* there and (C*n*) Claude's call *n*: Claude's calls are proposals the owner can overturn while reading.

## 1. Why

SourceAFIS has decided punches since clock v0.15.0, but registration still judges presses with bozorth3: centring and
detail points come from mindtct's minutiae, agreement and resemblance from bozorth3 scores. Its rules were always meant
to move to SourceAFIS (D1). Refinement builds prints from scans with no quality rules at all: it takes the scans that
agree most, whatever they look like (D2).

The aim (D3): on both paths, every press or scan that goes into a print is clean, is the right finger and is not like
anyone else's, while staying flexible enough for prints that vary from day to day.

A replay of production scans showed that different people's scans can resemble each other past the match bar while
scoring well under it against either person's print. So resemblance is judged against people's confirmed scans as
well as their prints (D13).

## 2. Goals, non-goals, anti-goals

**Goals:**

- Under `sourceafis` and `sourceafis_any`, registration judges presses by the same rules as today, scored by
  SourceAFIS, with the same screens and outcomes (D5, D12).
- Refinement selects only scans that pass the same rules (D8), and its screen stays on top (D9).
- Refinement becomes a targeted tool for problem cases: a run works only on the fingers it names (D19).
- One copy of the rules and one set of settings serve the clock and the backend (D10), in timeclock-schema (D16).

**Non-goals:**

- Existing prints. Nothing reviews, flags or replaces a print in use because of the new rules (D14).
- Turning off the old matcher on punches. That is the next piece of work (D4).
- Removing any bozorth3 code or setting (D7).

**Anti-goals:**

- Any change under `old`. Flipping the switch back must give exactly today's registration (D7, C1).
- Any bozorth3 number carried over (D11).
- Biometric data outliving the scan log's 28 days, or reaching a log line, a run's results or the repo.
- Refinement running on everyone, by default or on a schedule, or on any finger nobody pointed it at (D19).

## 3. Constraints

- **Offline-first clock.** A registration must work from the clock's local store, as it does today.
- **Hardware.** The production clocks have 4 cores and 8 GB; the dev clock has 6 cores.
- **Matcher memory.** A SourceAFIS `Matcher` grows with the square of its probe's minutiae (see the backend's
  `afis_refine.screen`). Build one per probe as it is needed; never hold every scan's at once.
- **Retention.** Scan biometrics are kept 28 days (schema migration 0012).
- **Releases.** Migrations reach the databases only through a backend release. Every deploy is a release-and-pin.
  Device-facing changes go to the dev clock (`timeclock_test`) before production.

## 4. Behaviour

### 4.1 The rules

Everything is measured on SourceAFIS templates, extracted at the reader's 512 DPI as today. Template positions are in
the template's own 500-DPI pixel space, so the reader's 384×290 window becomes 375×283.

- **Detail points:** the template's minutiae count.
- **Centring:** the distance from the centroid of the template's minutiae to the centre of the template's width ×
  height.
- **Scores:** a score between two templates is the higher of the two directions' scores (C4). The replay that set
  the bars scored this way, and the scan-as-probe direction is the one a real punch takes.

A press, or a scan refinement is considering, **passes its own checks** when all of these hold, checked in this order
(D15):

1. Its centring is at most `afis_centre_tolerance` (80). This comes first, as today: a press at the edge is both off
   centre and short of detail, and centring it fixes both.
2. It has at least `afis_min_detail_points` (15).
3. It has at most `afis_max_detail_points` (80).

An image SourceAFIS can't extract a template from fails as too few detail points, as an empty press does today.

**Agreement:** each kept press needs at least `afis_agreement_needed` (1) of the other kept presses to score
`afis_agreement_bar` (40) or more against it.

**Resemblance:** a press resembles another person's finger when it scores `afis_resemblance_bar` (35) or more against
either of these (D13):

- any template of that finger's active SourceAFIS version;
- any of that finger's confirmed scans.

*Another person's finger* means a fingerprint of a different employee that has an active SourceAFIS version (D6). A
finger without one is never checked, and SourceAFIS can't match it either. The person must also be one the clocks match
against (C13):

- **On the clock:** the fingers in its gallery, as today: active employees, and inactive ones on an open shift.
- **On the backend:** active employees' fingers.

An ex-employee's prints and scans never hold back anyone else's registration or refinement.

**A confirmed scan** is one that refinement trusts (D13). All of these hold:

- it still has its image;
- its decision matched and its outcome is `punched`;
- its punch exists, for the employee its deciding matcher picked;
- its punch has no `punch_corrections` row.

This is the refine job's `_SCANS` rule without the wait. Each confirmed scan counts for the fingerprint its deciding
matcher picked. Scans from the last `afis_resemblance_days` count (D18): 28 by default, everything the log keeps
(C3, C16). It is the knob for speed: fewer days, fewer scans to score.

### 4.2 Registration

**Which rules apply.** The switch's position when a registration starts decides; a flip during a registration applies
from the next one.

- **`sourceafis` or `sourceafis_any`:** the rules in §4.1, and nothing from bozorth3: no press is scored by bozorth3
  (D12). The bozorth3 print is still merged from the kept presses and saved. The SourceAFIS version is built from the
  same presses, reusing the templates the rules already made.
- **`old`:** today's bozorth3 rules and `registration_*` settings, unchanged (C1).

**The flow is unchanged** (D5):

- Each press is checked alone as it comes, and replaced at once if it fails.
- Once 5 are kept, they are judged together: agreement first, then resemblance, finger by finger, with cases A, B and C.
- The screens, their messages, the admin's review of a too-similar finger and the admin's forced save (the best
  presses by agreement) all stay as they are.

**Resemblance with scans.** For each other person's finger F, the registration finds three things:

- **print pairs:** a kept press and one of F's version templates scoring the resemblance bar or more;
- **scan pairs:** a kept press and one of F's confirmed scans scoring the resemblance bar or more;
- **F's failing templates:** F's version templates, judged as a registration judges its own presses (each one's own
  checks, then agreement among them), with the SourceAFIS bars.

Then, per finger F:

1. **Case B, flag F's print for re-registration.** This applies when there are print pairs and either most of F's
   templates fail, or every print pair is on a failing template. This is today's rule. It applies to F's active version
   however it was built, from registration presses or from scans (C10): a careless print is careless either way.
2. **The pairs that count** toward cases A and C are the print pairs on F's passing templates, plus every scan pair.
   When most of F's templates fail, no print pair counts.
3. Scan pairs never flag a print, since a scan isn't part of one. They always count, because they show that F's
   everyday punches resemble the registrant (C6). A scan pair also puts F among the fingers the registrant's finger
   resembles: the set an admin's forced save and approval already consult.
4. From the pairs that count, the cases work as today:
   - **Case A:** one kept press alone resembles F, so that press is replaced.
   - **Several kept presses resemble F:** any of them that agree with too few of the kept presses that don't resemble
     F are the registrant's own stray presses, and are replaced.
   - **Case C:** there are no stray presses, or every kept press resembles F, so the finger resembles F and an admin
     decides. The highest counting score ranks the resembled fingers.

Under `old` there are no scan pairs, so this reduces to today's logic exactly.

**Speed.** Each press is scored, both directions, against every template of every other covered finger and every
confirmed scan of those fingers. This runs on the matcher threads while the next press is captured.

- **Measured on the dev clock** with 4 threads, against as many confirmed scans as production holds now: about 1.6 s
  per press.
- **Where the time goes:** nearly all of it is building one `Matcher` per scan for the scan-as-probe direction. The
  press-as-probe direction alone took about 0.1 s.
- **The registrant's wait:** only the last press's verdict waits for its scoring. Under the SourceAFIS rules, no
  bozorth3 scoring of the gallery happens, which takes back part of that time.

**The measure goes to the owner before anything else** (D17). The builder times a press's scoring on the dev clock
with a production-sized scan set. As soon as they have that number, the work stops and the number goes to the owner,
whatever it is. Nothing after it in the release order goes ahead until the owner says so. If the speed needs bringing
down, `afis_resemblance_days` is the setting to turn. Dropping a score direction is not a fix, because it changes what
the bars were tuned on.

### 4.3 Refinement

**Targeted runs** (D19). Refinement is a tool for problem cases, so a run works only on the fingers it names (C14):

- A run request names one or more fingers, each by employee and finger. A finger without a SourceAFIS version can be
  named, which gives it one.
- A request that names no finger is refused. There is no run over everyone.
- A named finger on hold is still skipped until its hold is cleared, as today.
- The weekly run goes, because it is a run over everyone (C15):
  - The backend stops scheduling it.
  - The clocks stop reading `afis_refine_weekly`.
  - A later migration drops the column once no clock reads it.
- The operations SQL gets a one-liner to request a run for a named finger, and loses the weekly lines.

For each named finger, the candidates are the same as today: the week pool, plus the current scan-built version's
images (switchover design §4.6). Then:

1. **Each candidate is checked.** It must pass its own checks and must not resemble another person's finger, as §4.1
   defines both. Here *another person* means an employee other than the finger's own. A failing candidate is skipped
   (D8).
   - **Which pairs count** is decided as registration decides it (§4.2, steps 1 to 3), with the same shared code
     (C11). A pair on one of F's failing templates doesn't count, and when most of F's templates fail, none of F's
     print pairs count. Scan pairs always count.
   - Without this, one wrong-finger press in F's print could keep its real owner's candidates out of refinement for as
     long as that print stands.
   - Refinement flags nothing for re-registration, and cases A and C don't apply: it has no admin to ask and no press
     to ask for again.
2. **Too few.** With fewer passing candidates than `afis_refine_scans` (5), the finger is `too_few` and keeps its
   print.
3. **Picking.** The pick is today's greedy agreement sum. Then the agreement rule is checked on the chosen set: does
   any chosen scan agree with fewer than `afis_agreement_needed` of the others chosen, at `afis_agreement_bar`?
   - If so, the one agreeing least leaves the candidates and step 2 runs again. *Agreeing least* is judged by its
     scores against the others chosen, best first, compared in turn, with a tie going to the earlier scan.
   - This is the replay's rule.
4. **The rest is today's:** the unchanged check, the screen (`afis_refine_screen_bar`, 40, on top: D9) and the write.

The current version's images are judged like any other candidate. If one of them now fails, the run may choose a
different set and replace the named finger's print, as refinement already does today (C5).

**Results:** a run's results gain how many candidates were skipped for each reason (off centre, too few detail points,
too many, resembles someone) and how many picks agreement dropped. That shows the owner how often scans miss the
rules (C7).

### 4.4 Settings

One set of `config.settings` columns serves both the clock and the backend (D10, D15):

| Column | Type | Default |
| --- | --- | --- |
| `afis_centre_tolerance` | int | 80 |
| `afis_min_detail_points` | int | 15 |
| `afis_max_detail_points` | int | 80 |
| `afis_agreement_bar` | double precision | 40 |
| `afis_agreement_needed` | int | 1 |
| `afis_resemblance_bar` | double precision | 35 |
| `afis_resemblance_days` | int | 28 |

- `afis_resemblance_days` (D18, C16) is how far back the scan check looks. 0 turns the scan check off and leaves
  prints only. The log keeps 28 days, so a larger value counts as 28.
- `afis_max_detail_points` must be at least `afis_min_detail_points`.
- `afis_agreement_needed` must be 0 to 4, and less than `afis_refine_scans`.
- The `registration_*` columns stay, for `old` (D7).
- The defaults are the approved values, so nothing waits on the owner to set them.

## 5. Shared rules (timeclock-schema)

A new module in timeclock-schema holds the rules as pure code (D16). It does no matching and has no dependency on
timeclock-afis: callers measure and score, and the module decides. It holds:

- **The bars:** a value with the six bar numbers, built from `Settings` for either matcher: the `registration_*`
  columns for `old`, the `afis_*` columns for SourceAFIS. Scores are floats. `afis_resemblance_days` decides which scans
  the callers load, so it isn't among the bars.
- **Press checks:** a press's centring offset, from its points and frame size, and its failure, if any, from its
  detail-point count and offset.
- **Agreement:** the members of a set agreeing with too few of the others, given the set's agreement matrix.
- **Registration's judgement:** `Session`, its verdicts (`NextPress`, `Done`, `TooSimilar`) and `Failure`, moved from
  the clock's `registration.py`.
  - The session takes the bars instead of `Settings`.
  - It takes scan pairs alongside print pairs (§4.2).
  - Press data is measurements and scores. Each press also carries its capture payload (the bozorth3 probe, the image,
    the SourceAFIS template) as an opaque value the module never reads.
- **Refinement's selection:** the candidate check (press checks, then which pairs count). The backend keeps its week
  pool, greedy pick and the agreement-drop loop of §4.3, which uses the module's agreement check.

Everything the clock's `registration.py` decides moves into this module. The clock keeps capture, scoring and the
screens.

## 6. Database (timeclock-schema, migration 0034)

- **Settings:** the columns of §4.4. The clock's settings select gains them.
- **`afis_scan_templates`:** one row per confirmed scan, of any finger, covered or not, with these columns:
  - `id`, the scan's id: the primary key, referencing `fingerprint_scans` on delete cascade. It is named `id` because
    the change-notify trigger reads that column;
  - `fingerprint_id`, with no foreign key, as in `fingerprint_scans` (C12). A re-registered or removed finger's scans
    stay, so they keep screening other people's new versions as they do today. Resemblance only looks at fingers with
    an active version, so it ignores them;
  - `employee_id`;
  - `at`;
  - `template`, which is biometric. It is null when SourceAFIS can't read the scan's image, so the upkeep never tries
    that scan again.

  It has a change-notify trigger like `afis_prints`. The clock role may select from it; the backend writes it. The
  editor role gets nothing.
- **Prune:** 0012's prune function also deletes the rows of the scans whose biometrics it clears. A template never
  outlives its image's 28 days, whether or not the backend is running.
- **Refine runs** (C14): `backend.afis_refine_runs` gains the fingers a run is for (fingerprint ids). A new request
  without one is refused, by the database if the builder can do it without touching past rows, otherwise by the
  backend, which marks the run failed. `requested_by` keeps 'owner' only for new rows.
- **Weekly** (C15): `afis_refine_weekly` stays in this migration, unread. A later migration drops it once every clock
  runs a version that doesn't select it.

## 7. timeclock-afis (0.3.0)

`Template` gains read-only `width`, `height` and `minutiae` (each minutia's x, y and direction, as the template stores
them), documented in the stub. Extraction and matching don't change, so parity with Java holds. It ships as a minor
release on SFTPyPI.

**0.4.0 (D20):** a stop flag, `Cancel`, that `Template.from_image`, `Matcher(...)` and `Matcher.match` take as an
optional `cancel=`. Each checks it inside every loop whose end depends on its data, and raises `Cancelled` once it is
set. Templates and scores don't change. It exists only so the clock's time limits can stop a stuck call: Python can't
stop a thread inside Rust.

## 8. Clock (timeclock-system)

- **Dependencies:** timeclock-afis 0.3.0 or later, and the timeclock-schema release with §5 and §6.
- **Rules:** `registration.py`'s logic is imported from the schema module.
- **Store:** `afis_scan_templates` is mirrored into the local store (catch-up and per-row apply), then deserialized and
  cached like the SourceAFIS gallery. The clock also drops its own copies past 28 days by `at`, so a clock that stays
  offline doesn't keep them longer than the database does. A registration loads the scans within
  `afis_resemblance_days`.
- **Settings select:** gains the §4.4 columns and loses `afis_refine_weekly`.
- **Scoring under SourceAFIS:** each press's template is extracted from its image. Its jobs are:
  - agreement with the earlier presses;
  - the other covered fingers' versions;
  - their confirmed scans;
  - for a resembled finger, its templates' measurements and agreement.

  Every score is both directions, with one `Matcher` per probe at a time. Under `old`, the jobs are today's bozorth3
  ones.
- **Log:** each press's log line keeps today's shape, with SourceAFIS measures and the best print and scan scores
  against others. No biometric data goes in it.
- **Hang guard (D20):** a registration scoring job past 15 s is stopped, counts as a failure and is retried, as the old
  matcher's are; 3 failures end the registration. A punch's reading and scoring, a registration press's reading and the
  save's reading of presses each stop after 5 s: a punch then has no SourceAFIS answer, and a press has no template.

## 9. Backend (timeclock-backend)

- **The template table's upkeep** (C2, C9). A per-database job runs every 5 minutes:
  - it adds rows for confirmed scans that have images but no row, extracting their templates on threads, in batches as
    refinement does;
  - it deletes rows whose scans are no longer confirmed.

  The refine job and the upkeep share one copy of the confirmed-scan rule.
- **Refinement** follows §4.3, for the run's named fingers only. A run first brings the table up to date. Other
  people's confirmed scans then come from the table, already extracted: those within `afis_resemblance_days` for the
  resemblance check, and all of them for the screen, as today. Their prints come from the active versions.
- **Weekly:** the weekly job, its schedule and the listener's handling of `afis_refine_weekly` are removed (C15).
- **Results** gain §4.3's counts and the fingers the run was for.

## 10. Approaches considered

- **Where the rules live:**
  - timeclock-schema: chosen (D16).
  - timeclock-afis: rejected. It is a faithful port, and policy and settings types don't belong in it.
  - A new package: rejected. Another repo and release chain for little code.
- **How a registration sees other people's scans:**
  1. The clock queries the database when a registration starts. Rejected: it fails offline.
  2. The clock saves each scan's template with the scan. Rejected: only the database sees the corrections that take a
     scan out of the confirmed set, so the clocks would still need that set from somewhere.
  3. The backend keeps a table of confirmed scans' templates, mirrored to the clocks. Chosen (C2).
- **How resemblance is judged:**
  - A: against prints only, at 30.
  - B: the owner's rule, passing a hit when that finger's scans stay below its print's score.
  - C: against prints and confirmed scans, at 35. Chosen (D13): it alone catches the look-alike scans.

## 11. Testing on the dev clock

On `timeclock_test`:

- **The table:**
  - it fills from the confirmed scans, and the dev clock mirrors it;
  - a correction removes its scan's row within one upkeep run;
  - a pruned scan's row goes with its image.
- **Registration under `sourceafis`:**
  - an off-centre press and a light press are each replaced, with today's messages;
  - a clean registration saves both prints and the version.
- **Resemblance:**
  - register one of the tester's fingers for one test employee, then the same finger for a second: case C reaches
    admin review;
  - punch several times as the first employee before the second registration, so scan pairs count too.
- **The switch:** flip to `old`, and a registration behaves as today.
- **Speed:** time a press's scoring against a production-sized scan set, then stop and send the owner the measure
  (§4.2, D17).
- **Refinement** (wait days 0 on `timeclock_test`):
  - run it for one named finger, and only that finger changes;
  - read the new counts in its results;
  - a request naming no finger is refused.

## 12. Left to the builder

- Module, type and function names beyond those fixed here.
- The local store's table and the sync code.
- The thread layout of the SourceAFIS jobs.
- How the upkeep job is scheduled.
- The key names of the result counts.
- The SQL that keeps the table in step.

## 13. Claude's calls

1. Under `old`, registration runs today's bozorth3 rules and settings unchanged.
2. The backend keeps a table of confirmed scans' templates, which the clocks mirror (§10).
3. By default, resemblance looks at everything the scan log holds: 28 days.
4. Every score is the higher of the two directions.
5. Refinement still replaces a named finger's print when a run builds a different passing set. Put to the owner and
   not corrected.
6. Scan pairs never flag a print, but always count toward cases A and C.
7. Refinement's results count skipped candidates by reason.
8. Superseded by the owner's D17.
9. The template table is kept in step every 5 minutes.
10. Case B judges and flags any active version, whether it was built from presses or from scans.
11. Refinement decides which pairs count the way registration does, so a stray template in someone else's print
    can't block a person's refinement.
12. The template table's `fingerprint_id` has no foreign key, so a re-registered finger's scans keep screening as
    today.
13. Only people the clocks match against count as another person: the clock's gallery on the clock, and active
    employees on the backend.
14. A refine run names its fingers, each by employee and finger. It may name several, uncovered ones included. A
    request naming none is refused, and a held finger stays skipped even when named.
15. The weekly refine run is removed, since it is a run over everyone. Its column is dropped later, once no clock
    reads it.
16. The scan window is `afis_resemblance_days`, default 28. 0 turns the scan check off. It applies on the clock and in
    refinement alike.
17. The registration save's reading of presses gets D20's 5 s limit too; a press that runs out of time is dropped from
    the version.
18. A registration job that ignores its stop still counts as a failure at its time limit.

## 14. Release order

1. **timeclock-afis 0.3.0.**
2. **timeclock-schema**, with the module and migration 0034.
3. **Backend release** that bumps the schema and timeclock-afis and carries the upkeep and the refinement changes.
   This is what takes the migration to both databases. Check on `timeclock_test` that the table fills, and run
   refinement by hand for one named finger.
4. **Clock release** to the dev clock. Time a press's scoring first, then **stop and send the owner the measure**
   (D17). The rest of §11 and everything after it wait for the owner's word.
5. **timeclock-afis 0.4.0** (D20), then the clock's hang guard on the same branch, on the dev clock first.
6. **Production clocks** by release-and-pin.
7. **Later:** the migration that drops `afis_refine_weekly`, once every clock runs step 6's version.

Between steps 3 and 6, the production clocks keep today's bozorth3 registration, and the table fills ahead of them.
