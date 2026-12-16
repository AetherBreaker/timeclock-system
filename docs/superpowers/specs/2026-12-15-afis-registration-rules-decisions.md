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

## Claude's calls (proposed, not yet approved)

1. With the switch on the old matcher, registration runs today's bozorth3 rules and settings unchanged, as part of
   keeping the old system whole (7).
2. The backend keeps a table of confirmed scans' SourceAFIS templates, extracted from their images, which the clocks
   mirror like the prints. A registration then checks against everyone's scans from its own store, offline too, without
   extracting images; the backend, not the clock, knows when a correction takes a scan out of the confirmed set.
   Replaces the earlier call that the clock saves each scan's template when it takes it.
3. Resemblance looks at every confirmed scan the scan log still holds (28 days), as the replay did.
4. Every score in the rules is the higher of the two directions, as the replay that set the bars scored them.
5. Refinement keeps replacing a finger's print when a run builds a different passing set, as today; only its choice of
   scans follows the rules. Put to the owner 2026-12-16 and not corrected.
6. Scan pairs never flag a print for re-registration (a scan isn't part of one) but always count toward cases A and C.
7. Refinement's run results count skipped candidates by reason, so the owner can see how often scans miss the rules.
8. If a press's scoring passes 3 s on the dev clock, the owner hears before any score direction is dropped.
9. The backend keeps the template table in step every 5 minutes.
10. Case B judges and flags any active version, whether it was built from presses or from scans.
11. Refinement decides which pairs count the way registration does, so a stray template in someone else's print can't
    block a person's refinement.
12. The template table's `fingerprint_id` has no foreign key, so a re-registered finger's scans keep screening as today.
13. Only people the clocks match against count as another person: the clock's gallery on the clock, active employees on
    the backend.

## Open

Nothing.
