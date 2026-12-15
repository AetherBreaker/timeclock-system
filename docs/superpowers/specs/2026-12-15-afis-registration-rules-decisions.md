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

## Claude's calls (proposed, not yet approved)

None yet.

## Open

- What happens to a finger whose current SourceAFIS print fails the new rules when refinement can't build one that
  passes.
- Where the shared rules live, so the clock and the backend apply one copy.
- The SourceAFIS values of the bars, from a replay of production scans and registrations.
