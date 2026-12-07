# SourceAFIS switchover: decisions log

Settled with the owner on 2026-12-07, feeding `2026-12-07-sourceafis-switchover-design.md`. The owner's decisions come
first, then Claude's own calls, which the owner can overturn while reading the design.

## Owner's decisions

1. **Switch the clocks to SourceAFIS now, with no re-registration round.** Things are too busy to have everyone
   re-register.
2. **Prints are built from each person's own saved punch scans, and refined automatically from then on.** Refinement is
   part of this transition. The switch-day build is its first run.
3. **Refinement rules:**
   - A scan counts once its punch has stood for 7 days without being corrected or voided.
   - A print is built from the 5 scans that agree most with each other.
   - A rebuilt print goes live only if no other person's saved scan scores 40 or more against it.
   - Refinement runs by hand at first, then weekly once the owner turns that on.
   - Every rebuild is logged, and the previous version is kept so the rebuild can be undone.
   - The waiting period can be set short on the test database.
4. **SourceAFIS decides from go-live**, with no silent period before it does.
5. **Both matchers run on every scan.** Each scan records both answers and which matcher decided, so the new matcher's
   success can be monitored, including whether the old matcher would have matched when SourceAFIS decided.
6. **The old matcher only covers prints SourceAFIS doesn't have yet.** When SourceAFIS doesn't accept a scan, the old
   matcher's answer counts only if the print it picks has no SourceAFIS version. This keeps the old matcher's
   wrong-person reads on weak captures from coming back.
7. **One database setting, three positions:**
   - old matcher only, with SourceAFIS still running and recorded;
   - SourceAFIS, with the old matcher covering uncovered prints (the launch position);
   - SourceAFIS, with the old matcher covering any print.

   It is flipped with a database line. There is no switch on the backend web page.
8. **Tested on the dev clock first.** It goes on the dev clock, against the test database, before it touches live
   clocks. It reaches the live clocks only through a release.
9. **A live check at go-live.** The owner has a few people try it, including people who have had trouble, and flips the
   setting back if it gives trouble.
10. **Registration stores its press images**, so a future change of matcher doesn't need everyone to re-register.
11. **Every print keeps the images it was built from.**
    - A registered print keeps its registration presses.
    - A refined print keeps the 5 scans it was built from, exempt from the 28-day image clearing.
    - A replaced version's images stay with it while it's kept for undo, and are deleted with it.
12. **SourceAFIS accepts at 40 with no lead rule at launch.** The threshold and the lead are both settings. Live data
    decides later whether a lead rule is worth adding.
13. **Launch order:**
    - The database change ships first, with the setting at "old matcher only", so the clock release changes nothing
      until it is flipped.
    - The owner flips it when ready for the live check.
14. **Monitoring is database queries Claude runs on request.** There is no page.
15. **Picking a print's scans uses the replay's rule.** The candidates are at most 6 scans a week, evenly spaced, and
    the pick is by agreement.
    - The owner first asked for each of the 5 scans to come from a different day, then had it tested before committing
      to it.
    - On saved scans, the strict version left fingers used only on some days without a print, and lowered first-try
      accepts.
    - A soft version, which prefers different days, came out even overall but moved accepts from one person to another.
    - The owner went back to the replay's rule.
16. **The design is approved** (2026-12-07), with every Claude's call in it.

## Claude's calls

- Registration builds both kinds of print from the same kept presses. A newly registered person needs an old-matcher
  print for as long as the "old matcher only" position exists. Proposed with decision 10, whose answer changed only the
  press images.
- Registration keeps today's press checks. Proposed alongside the point above.
- The old matcher keeps today's 45 and margin 20 when it covers a print.
- After the builder check:
  - **Refinement is keyed by the `fingerprints` row.** A re-registration starts fresh, and the old print's scans never
    rebuild the new one.
  - **The selection rule is copied exactly from the replay's analysis code**, including its pool of at most 6 scans a
    week. The weeks are local calendar weeks.
  - **Undo swaps versions, so it can be reversed.** On a switch-day build, which has no previous version, it makes the
    finger uncovered. Either way it puts the finger on hold until a line clears the hold, so refinement can't silently
    redo it.
  - **Under `old`, the punch doesn't wait for SourceAFIS.** Every scan records SourceAFIS's time. The production clocks'
    times are reported before the flip. There is no timeout.
  - **The owner's `scan_log` view follows the decision.** Its name and score are the deciding matcher's pick, and it
    gains each matcher's own columns.

## Open

None.
