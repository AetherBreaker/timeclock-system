# SourceAFIS registration rules: decisions log

Settled with the owner from 2026-12-15, feeding the design for porting registration's rules to SourceAFIS. The owner's
decisions come first, then Claude's own calls, which the owner can overturn while reading the design.

## Owner's decisions

1. **Registration's rules are ported to SourceAFIS** (2026-12-15). They were always meant to be. Registration on
   SourceAFIS still has to enforce rules on the presses it takes, so the presses are high quality. "High quality" means
   mainly that each press is clean, is from the right finger and is not like anyone else's print: what today's
   bozorth3 rules check.
2. **Refinement applies the same rules** (2026-12-15). Every scan refinement selects to build a print must meet the
   same rules and requirements as a press taken during normal registration. The rules decide which scans refinement
   actually selects.
3. **The aim** (2026-12-15): with these rules on both paths and SourceAFIS matching, guarantee high-quality scans while
   staying flexible enough for prints that vary slightly from day to day.
4. **Order** (2026-12-15): this port comes first. Next, the old matcher is turned off on punches so that scans are
   faster. Its code stays; the clocks just stop doing the extra work on every punch. That second part is settled
   separately, after this one.
5. **Registration keeps every rule, scored by SourceAFIS** (2026-12-15): centring, the detail-point range, agreement
   (each kept press agrees with enough others), resemblance with cases A (replace the press), B (flag the other print
   for re-registration) and C (an admin decides). The screens stay as they are.
6. **Resemblance is judged only against other people's SourceAFIS prints** (2026-12-15). A finger without one can't
   be checked, and SourceAFIS can't match it either.
7. **The old scoring system stays whole** (2026-12-15), so one switch brings it back in an emergency. Removing its code
   is a later discussion, and only once the system is wholly independent of it.
8. **Refinement selects by the rules** (2026-12-15). Each candidate scan must pass the press checks and must not
   resemble another person's print. The chosen scans must each agree with enough of the others, at registration's
   bar. A failing scan is skipped and the next best taken; with too few passing scans, the finger gets no new print
   that run.
9. **Refinement's screen stays on top** (2026-12-15): a new print is still refused when another person's saved scan
   scores the screen bar against it.
10. **One copy of the rules and one set of settings** serve both the clock and the backend (2026-12-15).
11. **Every number is tuned for SourceAFIS** (2026-12-15). Only the spirit of each bozorth3 rule carries over, never
    its numbers.
12. **With the switch on SourceAFIS, registration runs the SourceAFIS rules only** (2026-12-15): no bozorth3 scoring
    of presses. The bozorth3 print is still saved from the same presses.
13. **Resemblance is judged against other people's prints and their confirmed scans, at a bar of 35** (2026-12-15),
    extending 6 to the scans of the same SourceAFIS-covered fingers. The owner's reasoning: saved scans show each
    finger's day-to-day spread, so an outlier that could climb past the match bar is visible directly, and a 5-point
    cushion below it is enough. A replay showed different people's scans can resemble each other past the match bar
    while scoring well under it against either print, so a check against prints alone misses them. Confirmed scans are
    those refinement trusts: matched, punched by the picked employee, uncorrected. Applies to registration presses and
    to refinement's candidates alike (2, 10).
14. **The rules change the systems, not anyone's existing print** (2026-12-15). Registration and refinement build
    new prints by them; prints already in use are not judged, flagged or replaced because of them. Not yet: any later
    review of existing prints is the owner's call.
15. **The SourceAFIS bars** (2026-12-16), from a replay of production scans and prints: a press's detail points must
    centre within 80 px; it must have 15 to 80 detail points; each kept press needs at least 1 other press scoring 40
    or more against it. Resemblance's bar is 35 (13).
16. **The shared rules live in timeclock-schema** (2026-12-16), which the clock and the backend already import for
    shared logic and which holds the settings. Rejected: timeclock-afis (a faithful SourceAFIS port, where policy and
    settings types don't belong, and every rule change would be a Rust release) and a new package (another repo and
    release chain for little code).
17. **Registration's speed is reported before the work goes on** (2026-12-16). As soon as a press's scoring time is
    measured on the dev clock, the work stops and the measure goes to the owner, whatever it is.
18. **How far back resemblance looks at scans is a setting**, tuneable for performance (2026-12-16).
19. **Refinement is a targeted tool** (2026-12-16), mostly for resolving problem cases. A run works only on the fingers
    it is pointed at. It never defaults to everyone, and never runs on everyone regardless of whether their print is
    fine.
20. **A hang guard on the clock's SourceAFIS calls** (2026-12-17), and only that: Cancel and closing a registration
    don't stop running work. timeclock-afis gains a stop flag that `Template.from_image`, `Matcher(...)` and
    `Matcher.match` check inside their loops. Registration's scoring jobs get the old matcher's time limit: a job not
    back in 15 s is stopped, counts as a failure and is retried, and 3 failures end the registration. A punch's reading
    and scoring, and a registration press's reading, stop after 5 s; a punch that runs out of time is treated like a
    press SourceAFIS couldn't read.
21. **Registration's speed is accepted, and the work ships** (2026-12-17). After testing registration on the dev clock,
    the owner accepted about 1.5 s a press at the 28-day default (17's measure) and approved the merge and the
    production release.

## Claude's calls (proposed, not yet approved)

1. With the switch on the old matcher, registration runs today's bozorth3 rules and settings unchanged, as part of
   keeping the old system whole (7).
2. The backend keeps a table of confirmed scans' SourceAFIS templates, extracted from their images, which the clocks
   mirror like the prints. A registration then checks against everyone's scans from its own store, offline too, without
   extracting images; the backend, not the clock, knows when a correction takes a scan out of the confirmed set.
   Replaces the earlier call that the clock saves each scan's template when it takes it.
3. Resemblance looks at every confirmed scan the scan log still holds (28 days), as the replay did. Now the default of
   the setting in 18.
4. Every score in the rules is the higher of the two directions, as the replay that set the bars scored them.
5. Refinement keeps replacing a targeted finger's print when a run builds a different passing set, as today; only its
   choice of scans follows the rules. Put to the owner 2026-12-16 and not corrected.
6. Scan pairs never flag a print for re-registration (a scan isn't part of one) but always count toward cases A and C.
7. Refinement's run results count skipped candidates by reason, so the owner can see how often scans miss the rules.
8. Superseded by 17: the measure goes to the owner whatever it is.
9. The backend keeps the template table in step every 5 minutes.
10. Case B judges and flags any active version, whether it was built from presses or from scans.
11. Refinement decides which pairs count the way registration does, so a stray template in someone else's print can't
    block a person's refinement.
12. The template table's `fingerprint_id` has no foreign key, so a re-registered finger's scans keep screening as today.
13. Only people the clocks match against count as another person: the clock's gallery on the clock, active employees on
    the backend.
14. A refine run names its fingers, each by employee and finger; it may name several, and uncovered fingers too. A run
    naming none is refused. A held finger stays skipped even when named, until its hold is cleared.
15. The weekly refine run goes (19 makes a run over everyone wrong). The backend stops scheduling it and the clocks stop
    reading `afis_refine_weekly`; a later migration drops the column once no clock reads it.
16. The resemblance window setting (18) is `afis_resemblance_days`, default 28. 0 turns the scan check off; the log
    keeps 28 days, so more counts as 28. It applies on the clock and in refinement alike (10).
17. Under 20, the registration save's own reading of presses (under `old`, presses are read when the version is saved)
    gets the same 5 s limit; a press that runs out of time is dropped from the version, as an unreadable one is.
18. Under 20, a registration job that ignores its stop still counts as a failure at its time limit, so a registration
    ends after 3 such failures whatever the stuck call does.
19. Under 20, a job's time limit stops its call even after the registration has ended (its third failure, or Cancel);
    only the counting stops, so a stuck call never outlives its limit.
20. The clock drops its mirrored scan templates past 28 days hourly, not only when a registration starts, so an idle
    or offline clock keeps none longer than the database does.
21. An error in a scoring job outside the scoring itself (recording, delivering, failing) goes to the crash alert and
    ends the registration once; a scorer's own error stays a counted, retried failure. A scoring session refuses fewer
    threads than its failure limit, which would leave a retry no thread to run on.

## Open

Nothing.
