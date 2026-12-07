# Shift list: over-the-limit filter — decisions log

Settled with the owner from 2026-12-04; feeds the short design. Owner's decisions first, then what's still open.

## Owner's decisions

1. **A filter on the shift page narrows the list to employees over the weekly limit (40 hours), with a toggle to
   include salaried employees** (owner, 2026-12-04).
2. **It goes on the Shifts list, not the Employees list** (owner, 2026-12-07: "the employees list doesn't need one").
3. **Salaried means `employees.overtime_emails_to_managers` is off** (owner, 2026-12-07: that switch is "pretty much
   only used for salaried employees for right now"). No new column.

## Open

- What the list is for, and whether it must update by itself as someone crosses the limit mid-shift.
- Proposed, not yet approved: "over" means at or over `weekly_hours_alert`; salaried excluded until the toggle is on.
