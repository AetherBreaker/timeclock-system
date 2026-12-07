# Shift list: over-the-limit filter — decisions log

Settled with the owner from 2026-12-04; feeds the short design. Owner's decisions first, then what's still open.

## Owner's decisions

1. **A filter on the Shifts page narrows the list to employees over the weekly limit (40 hours), with a toggle to
   include salaried employees** (owner, 2026-12-04).
2. **It goes on the Shifts list, not the Employees list** (owner, 2026-12-07).
3. **Salaried means `employees.overtime_emails_to_managers` is off** (owner, 2026-12-07). No new column.
4. **"Over" means at or over `weekly_hours_alert`**, the total each card shows; salaried hidden until "Include
   salaried" is on; the filters work with the others and live in the page address (owner approved 2026-12-07, with
   item 5's change).
5. **A filter for people within the early warning threshold of the cap too** (owner, 2026-12-07).
6. **No timer:** the list redraws on changes as today; the emails cover the live moment (approved 2026-12-07).
7. **Backend shift list only, no database change, one backend release** (approved 2026-12-07).

## Open

- Whether the early-warning filter includes people already over the cap, and how the two filters are presented.
