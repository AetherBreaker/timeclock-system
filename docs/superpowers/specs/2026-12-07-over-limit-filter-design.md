# Shift list: hours filter (near or over the weekly limit)

Short design, 2026-12-07, approved piece by piece in conversation; decisions log beside it. *(Claude's call)* marks
what the owner didn't decide.

## Why

Editors want to see at a glance who is near or over the weekly paid-hours limit in a week, leaving out salaried
employees, whose hours over the limit don't matter, unless they ask for them.

## What

- On the **Shifts** page (`/`), in the filter row with Employee, Group and Role *(Claude's call: the attention
  switch lives in the attention bar, which isn't drawn when nothing needs attention)*:
  - An **Hours** selector with three choices: *All*; *At or past the warning* (paid total at or over
    `weekly_hours_alert` less `overtime_warning_minutes`; people over the limit included); *At or over the limit*
    (at or over `weekly_hours_alert`). The choices' labels show the lines from the settings, e.g. "At or past the
    warning (39:30)", "At or over 40:00" *(wording: Claude's call)*.
  - An **Include salaried** switch, shown while Hours isn't *All*, off by default. Salaried means
    `employees.overtime_emails_to_managers` is off (owner).
- The paid total is the one each card already shows: worked plus paid break for the shown week, as of the read
  (`week_hours`), the same figure the overtime emails use.
- The hours filter narrows the list like the Group and Role filters: before the attention bar counts, so its counts
  cover only the shown employees *(Claude's call: consistent with the other filters)*. It combines with Employee, Group,
  Role, attention and the week arrows; "Clear filters" drops it (and Include salaried) too.
- Both live in the page address (`hours=warning|over`, `salaried=1`) like the other filters *(names: Claude's call)*.
- No timer: the list redraws on changes as today (owner).

## Not

- No Employees-list change (owner). No database change. No new column for salaried (owner).

## Approaches

The owner placed it: a filter on the Shifts list, which already reads the week and each employee's paid total. A
separate page or an Employees-list filter would need week handling and totals added; neither was wanted. Two
independent switches (over / near) were replaced by one selector, so the choices can't conflict (owner chose the
nested reading, where the warning choice includes people over the limit).

## Left to the builder

Where in the drawing pass the totals are computed (they're per employee already, for the cards), the label text
within the above, and tests. `Person` needs `overtime_emails_to_managers` (and `load_context` must read it).
Release: one backend release-and-pin (approved), then the submodule pin here.
