# Switching the clocks to SourceAFIS

Design, owner-approved 2026-12-07. The owner's decisions are in `2026-12-07-sourceafis-switchover-decisions.md`. Anything marked
*(Claude's call)* here is not one of them.

## 1. Why

The clocks match fingerprints with libfprint's bozorth3 against prints made at registration. Too many punches need a
retry, and weak captures have occasionally been read as the wrong person. An offline replay of the production scans
compared the two matchers on the same scans: SourceAFIS 3.18.1 was clearly better on first-try accepts and on wrong-person
reads. Its prints were built from each person's own everyday punch scans, which are a large part of why it does well.
`timeclock-afis` is a Rust port of SourceAFIS 3.18.1 with results identical to Java's. It is released on SFTPyPI and is
the matcher this switches to.

SourceAFIS works from images. A registration today keeps only the bozorth3 print merged from its presses, and throws the
press images away, so no registered print can be read by SourceAFIS. The clocks do save every punch scan's image for 28
days, so the fingers people actually punch with can be built from those scans. Second fingers that nobody punches with
have no scans, and neither does anyone registered very recently.

The owner can't afford a re-registration round, so the switch has to feel seamless:

- Prints are built and refined from saved scans.
- The old matcher covers only the prints SourceAFIS doesn't have yet.
- Both matchers' answers are recorded on every scan, so the new matcher's success can be watched.
- One database setting rolls it back.

## 2. Goals, non-goals, anti-goals

**Goals**

- From go-live, SourceAFIS decides every punch it can, and nobody re-registers.
- A finger with no SourceAFIS print yet still punches through the old matcher, and gets its own SourceAFIS print once it
  has been used enough.
- Prints keep improving from confirmed punches, without anyone doing anything.
- Every scan records what both matchers said and which one decided.
- One database line flips the clocks to "old matcher only", or widens what the old matcher may cover. It takes effect
  within seconds on every clock.
- Every print keeps the images it was built from, so the next matcher change doesn't need a re-registration round either.

**Non-goals**

- Removing the old matcher, or the bozorth3 prints. Both stay as long as the rollback position exists.
- A page for the setting or for monitoring. Both happen in the database.
- Changing the registration screens, or the old matcher's own rules.
- A lead rule for SourceAFIS at launch. The setting exists; live data decides whether to use it.

**Anti-goals**

- The old matcher accepting a scan for a finger SourceAFIS already covers, while the switch is in its launch position.
  That is how its wrong-person reads on weak captures would come back.
- A rebuilt print that attracts other people.
- Any scan image, score or punch figure in a repository. These are biometric and production data.

## 3. Constraints

- **Repos:**
  - `timeclock-schema` holds the migration.
  - `timeclock-backend` holds the refinement job. It connects to both databases as `postgres` and already runs scheduled
    jobs.
  - `timeclock-system` holds the clock app.
- **Migrations ship by a backend release-and-pin**, never by hand.
- **Production deploys go only through `poe release-and-pin`.** A device-facing change goes on the dev clock first. The
  dev clock runs on `timeclock_test`.
- **`timeclock-afis` details:**
  - It comes from the private SFTPyPI index, which both apps already use for other packages, as a cp314 wheel for
    manylinux x86_64 and win_amd64.
  - Images go in at 512 dpi, the scanner's resolution and the value the replay used.
  - `Template.from_image(pixels, width, height, dpi)`, `Template.to_bytes()` / `from_bytes()`, and
    `Matcher(probe).match(candidate) -> float`. No threshold is applied, and the work releases the GIL.

- **The clock role cannot read scans back:** `fingerprint_scans` allows it only `SELECT (id)`. Anything that reads saved
  scans runs in the backend.
- **The 28-day clearing (`prune_scan_biometrics`) stays as it is.** Images a print keeps are copies held by the print,
  not exemptions in `fingerprint_scans`.

## 4. Behaviour

### 4.1 What a SourceAFIS print is

**A version.** One finger's SourceAFIS print is a *version*: up to 5 SourceAFIS templates, the images they were made
from, and where those images came from (registration presses, or saved scans with their scan ids).

- A finger has at most one active version.
- It may also have one previous version, kept for undo.

**Covered or uncovered.** A finger with an active version is *covered*; one without is *uncovered*.

**Scoring.** A version's score for a probe is the highest score among its templates. This is the replay's rule.

The bozorth3 print in `fingerprints.template` is untouched and keeps serving the old matcher.

### 4.2 Matching a scan

Every scan runs both matchers.

- **The old matcher** works exactly as today. libfprint's identify runs against every bozorth3 print, and today's rules
  (`fingerprint_match_min_score` 45, `fingerprint_match_margin` 20, the margin taken over the full roster) give the old
  matcher's own result.
- **SourceAFIS** works as follows:
  - It takes the probe's image from the same capture and makes a template.
  - It scores every covered finger.
  - Its own result comes from the SourceAFIS settings: accept the best print if it scores at least
    `afis_match_min_score` (40) and leads the best print of a different employee by at least `afis_match_margin` (0).
    Otherwise it reports too weak, too close or no match, by the same rules as today's `_decide`.
  - If the image couldn't be read, SourceAFIS has no result and is treated as not accepting.

The decision depends on the matcher setting (§4.3).

| Setting | Who decides |
|---------|-------------|
| `old` | The old matcher's result is the decision, as today. SourceAFIS runs only to be recorded. |
| `sourceafis` | SourceAFIS's acceptance decides. If SourceAFIS doesn't accept, the old matcher's acceptance counts only if the print it accepted is uncovered. Otherwise the scan gets SourceAFIS's own non-match result. |
| `sourceafis_any` | As `sourceafis`, but the old matcher's acceptance counts for any print. |

A scan the old matcher would have taken, but may not here, gets the usual retry message. The person scans again, as with
any other retry. Nothing on the screen says which matcher decided.

**Time** *(Claude's call)*. Under `old`, the decision doesn't wait for SourceAFIS: the old matcher posts it as today, and
SourceAFIS's answer is recorded once it's ready. Under the two `sourceafis` positions, the decision waits for SourceAFIS.

- Each scan records how long SourceAFIS took.
- The production clocks run under `old` between the release and switch day, so their times are known before the flip.
  Claude reports them with the switch-day counts.
- There is no time limit or timeout. If a clock is too slow, speeding it up is work to do before the flip.
- On a desktop the port reads an image in tens of milliseconds, and one comparison costs far less. The clocks are slower
  machines, which is why their times are measured rather than assumed.

### 4.3 The matcher setting

`config.settings.fingerprint_matcher`, an enum with `old`, `sourceafis` and `sourceafis_any`. The migration defaults it to
`old`. It is changed with one line, for example
`UPDATE config.settings SET fingerprint_matcher = 'sourceafis'`. Clocks already re-read `config.settings` on its change
notification, so a flip reaches every clock within seconds. Each scan records the position it was decided under.

### 4.4 What each scan records

`fingerprint_scans` keeps its present columns with their present meaning: the old matcher's best, its second-best from
another employee, every print's score, the margin, and the result.

- `result` becomes the decision, which under `old` is the same thing.
- The old matcher's own result gets a column of its own.

It gains:

- SourceAFIS's best fingerprint, employee, finger and score;
- SourceAFIS's second-best of another employee;
- every covered print's score (jsonb, as `scores`);
- SourceAFIS's own result;
- the setting's position;
- which matcher decided: `sourceafis`, `old`, or null when nothing was accepted;
- SourceAFIS's time in milliseconds.

Scores are real numbers, not integers. The monitoring queries (§4.8) need nothing else.

**The owner's `scan_log` view** *(Claude's call)*. Its employee name and score follow the decision:

- the deciding matcher's pick;
- when nothing was accepted, the pick of the matcher the position puts first.

Without this, a scan could read "matched" next to the old matcher's pick of someone else, which looks exactly like a
wrong-person read. The view also gains which matcher decided, and each matcher's own pick, score and result.

### 4.5 Registration

Registration works as today:

- the same screens and press checks;
- the same agreement and resemblance rules, in bozorth3 terms;
- the same admin approvals.

It also keeps each kept press's image, which `probe.get_image()` gives on the same capture call identify already uses.

When a registration saves, the clock stores three things:

- the bozorth3 print merged from the 5 kept presses, as today;
- a SourceAFIS version made from the same 5 press images, active at once, which makes the finger covered;
- the 5 press images with that version.

This follows the clock's offline-first path: the rows are written locally and pushed on the next sync, like today's
prints and change log.

- A re-registration replaces both kinds of print.
- A removed finger takes its versions and images with it.

### 4.6 Refinement

Refinement is a backend job. It runs per database, so it works on `timeclock_test` the same way. It builds or rebuilds
the SourceAFIS version of each finger from that finger's own confirmed punch scans.

A *finger* here is one `fingerprints` row. A re-registration makes a new row, so it starts fresh: scans that matched the
old print never count for the new one *(Claude's call)*. People re-register because a print isn't working, and
rebuilding the new print from the old one's scans would undo that.

1. **Qualifying scans.** A scan qualifies for a finger when all of these hold:
   - its decision matched that finger;
   - its outcome is `punched`;
   - its punch exists, for the same employee, with no `punch_corrections` row;
   - it is at least `afis_refine_wait_days` old (7);
   - it still has its image.

   The candidates are of two kinds *(owner, the replay's rule)*:

   - at most 6 qualifying scans from each local calendar week (Monday to Sunday), evenly spaced through it: the week's
     scans in time order, every k-th from the first, where k is the week's count divided by 6 (at least 1), stopping at
     6;
   - the scan images of the current version, when that version was built from scans.

   Registration presses are never candidates. Presses from one sitting agree strongly with each other, so they would
   keep winning, and a refined print has to replace them.
2. **Selection** *(owner, the replay's rule)*. This needs at least `afis_refine_scans` candidates (5); with fewer, the
   finger is left as it is. Exactly 5 are all taken. Otherwise the pick is the replay's "agree" rule, as its analysis
   code does it:

   - The agreement of two candidates is the higher of the two directions' SourceAFIS scores. A candidate's agreement
     with itself is 0.
   - The first pick is the candidate with the highest sum of agreement with all the others.
   - Each next pick is the candidate with the highest sum of agreement with those already chosen, until 5 are chosen.
   - Ties go to the earlier scan.

   **Requiring each pick to come from a different day was tested and rejected.** A test on saved scans found two things:
   - Fingers used only on some days never qualified, so the strict version left them without a print and lowered
     first-try accepts.
   - A soft version, which prefers different days, helped no one overall: it moved accepts from one person to another.

   The weekly cap already spreads the picks across weeks.

   If the chosen set is the current version's, nothing changes.
3. **Screening.** The candidate version is scored against every saved scan, still holding its image, whose punch stood
   for a different employee. If any scores `afis_refine_screen_bar` (40) or more, the candidate is rejected and the
   finger keeps its current version. The rejection is recorded in the run's results. Fingers on hold (step 5) are
   skipped.
4. **Going live.** The candidate becomes the active version and its images are copied into it. The version it replaces
   becomes the previous one. Any older previous version is deleted with its images. A `fingerprint_changes` row with
   action `rebuild` logs it. A change notification moves the clocks to the new version within seconds.
5. **Undo** *(Claude's call, beyond the owner's "the previous version is kept")*. One database line undoes a finger's
   latest change. The undo is logged as action `undo`.
   - **Swap:** the previous version becomes active again, and the version backed out becomes the previous one, so
     undoing again reverses the undo.
   - **No previous version** (every switch-day build): undo deactivates the active version and keeps it as the previous
     one. The finger is uncovered and the old matcher covers it.
   - **Hold:** either way, the finger goes on hold. Refinement skips held fingers until another line clears the hold.
     Otherwise the next run would pick the same scans and silently put back the version just undone.
6. **When it runs:**
   - By hand: one database line asks the backend for a run on that database.
   - Weekly: only while `afis_refine_weekly` is true. It starts false.

### 4.7 Switch day

Switch day is refinement's first run on production, by hand, while the setting is still `old`.

- Fingers with enough qualifying scans become covered.
- The rest stay uncovered and punch through the old matcher until refinement covers them. This includes second fingers,
  people who rarely punch, and anyone registered recently.

Claude reports the run's counts to the owner in chat. The owner then flips the setting to `sourceafis` and has a few
people try it, including some who have had trouble. If it gives trouble, the owner flips it back to `old`, or to
`sourceafis_any` if SourceAFIS is turning down people the old matcher would take.

### 4.8 Monitoring

These are queries Claude runs on request, kept in the repo with no data in them:

- each day's scans by which matcher decided, and by the setting's position;
- the scans where the two matchers' results disagree;
- the number of uncovered fingers over time;
- what a SourceAFIS lead rule would have done, from the recorded best and second-best scores.

## 5. Database (`timeclock-schema`, one migration)

- **Enums:**
  - `fingerprint_matcher` ('old', 'sourceafis', 'sourceafis_any');
  - `matcher_name` ('sourceafis', 'old');
  - `fingerprint_change_action` gains 'rebuild', and 'undo' for undo.
- **`config.settings` gains:**
  - `fingerprint_matcher` (default 'old');
  - `afis_match_min_score` real (40) and `afis_match_margin` real (0);
  - `afis_refine_wait_days` int (7), `afis_refine_scans` int (5) and `afis_refine_screen_bar` real (40);
  - `afis_refine_weekly` boolean (false).

  The clock's settings select gains the match ones.
- **Versions table:** one row per version, with:
  - id;
  - `fingerprint_id`, referencing `fingerprints` on delete cascade;
  - templates, the serialized SourceAFIS templates;
  - source (`registration` or `scans`);
  - `active`, with at most one active version per fingerprint;
  - built_at, instance_id and db_login.

  It carries a change-notify trigger like `fingerprints`.
- **Version images table:** version id (cascade), position, image, width, height, and the scan id when copied from a
  scan.
- **Grants:**
  - The clock role may insert versions and images, read versions without their images, and delete through the
    fingerprint cascade.
  - It may never read images.
  - The editor role gets nothing new.
- **`fingerprint_scans`** gains the columns of §4.4. The clock's insert grant covers them.
- **Refinement:** a run-request table, or a function, that the backend picks up, in the way `auto_clock_out_runs` drives
  its job. Also the undo function, the per-fingerprint hold and the line that clears it.
- **`scan_log`:** redefined as §4.4 says.

## 6. Clock app (`timeclock-system`)

- **Dependency:** `timeclock-afis` from SFTPyPI.
- **Gallery:**
  - Each covered finger's active version is synced into the local store, and deserialized once and cached like today's
    prints.
  - `set_gallery` also takes the SourceAFIS gallery and settings.
- **Matching:**
  - `Scanner._identify` is still the one matcher boundary. It runs libfprint's identify as today, then SourceAFIS on the
    probe image, off the GTK thread.
  - `_decide` grows the SourceAFIS rules and the table in §4.2.
  - `record_scan` writes the §4.4 fields.
- **Registration:**
  - `capture()` also returns the press image.
  - `Press` carries it.
  - The save writes the version and images (§4.5), with the sync push extended to match.

## 7. Backend (`timeclock-backend`)

- **Dependency:** `timeclock-afis`.
- **The refinement job (§4.6):** a by-hand run per request, plus the weekly cron while `afis_refine_weekly` is true, for
  each served database.
- **Its results:** each run records its results (fingers built, unchanged, skipped for too few scans, rejected by
  screening) where Claude's queries can read them.

## 8. Approaches considered

1. **Everyone re-registers every finger, then switch.** Rejected: the owner can't spare the time now. One-sitting
   presses also make weaker prints than weeks of real punches.
2. **Build from scans, switch, and have the rest re-register afterwards.** Rejected: second fingers and recent
   registrations stop working until people re-register.
3. **Register the uncovered fingers first, then switch.** Rejected for the same reason as 1.
4. **The old matcher covers uncovered fingers while refinement closes the gap** *(chosen)*. Nobody re-registers. Every
   finger works throughout, and the gap closes as fingers are used.

Two variants were also decided:

- **The old matcher covering any finger** is a setting position, not the default. Weak captures are where its
  wrong-person reads happen, and those are exactly the scans SourceAFIS turns down.
- **A silent period before SourceAFIS decides** was declined. The `old` default until the flip gives the same safety
  for as long as the owner wants.

## 9. Testing on the dev clock

`timeclock_test` already holds prints and saved scans from the dev clock. Before any production release:

- set `afis_refine_wait_days` short and run refinement by hand;
- on the dev clock, try:
  - a covered finger, which SourceAFIS should decide;
  - an uncovered finger, which the old matcher should cover;
  - a covered finger's weak capture, which should be a retry under `sourceafis`;
- try all three setting positions and confirm each takes effect without a restart;
- check that a new registration stores both prints, the version and the press images;
- run undo;
- run the monitoring queries.

## 10. Left to the builder

- Table, column and function names beyond those fixed above.
- The local store's schema and sync code.
- The thread layout for SourceAFIS work.
- How a run request reaches the backend.
- Where the run results are kept.
- The SQL file layout for the monitoring queries.

## 11. Release order

1. **Schema release.** A backend release that only bumps the schema carries the migration to both databases, with the
   setting at `old`.
2. **Backend release** with the refinement job. Try it by hand on `timeclock_test`.
3. **Clock release** to the dev clock, then the tests in §9.
4. **Production clocks** by release-and-pin. Nothing changes yet, because the setting is `old`.
5. **Switch day:**
   - Refinement by hand on production.
   - Claude reports the counts, and the clocks' SourceAFIS times since step 4.
   - The owner flips to `sourceafis` and runs the live check.
6. **After a couple of weeks of watching,** the owner sets `afis_refine_weekly`.
