# Overtime hours emails: decisions log

Settled with the owner on 2026-12-04, feeding `2026-12-04-overtime-hours-emails-design.md`. Owner's decisions first, then
Claude's own calls (which the owner can overturn while reading the design).

## Owner's decisions

1. **Email first.** The weekly-hours alerts start with email only. An employee gets them only if they gave an email.
2. **Manager copies per group.** Each group has one or more manager addresses, and each gets a copy of every alert for
   that group's employees, so someone without an email (or who doesn't read it) can still be reminded by a manager.
3. **Manager addresses are a database setting** the owner fills in by hand, meant for corporate addresses. Never taken
   from employees with the `manager` role (theirs are personal addresses).
4. **Every email names the employee**, and each recipient gets a separate email of their own.
5. **Two alerts:** an early warning 30 minutes before the limit, and one at the limit that makes it very clear the
   employee has reached it.
6. **The limit is `config.settings.weekly_hours_alert`.** The warning is 30 minutes before whatever it's set to.
7. **The test database sends no email at all.** Testing happens on production, where a stray email is harmless.
8. **Two independent switches per employee:** email to the employee, and copies to their managers. Salaried employees
   get both off.
9. **Late alerts:** found while on the clock, sent at once; found while off the clock, sent at their next clock-in that
   week; already past the limit when first found, only the at-the-limit email.
10. **Back under:** when a sent alert's line is no longer reached, a notice with the new total goes to the same people
    and that alert can be sent again, so a correction never suppresses a real warning. One notice per drop, even when
    both alerts reset.
11. **Any cause of a drop counts** (a page correction, a clock uploading a punch late, a hand edit); the notice says
    "after a change to their punches". The emails are only as current as what the clocks have uploaded (for the time
    being).
12. **The switches are on the backend's employee editor**, and an editor can't change their own.
13. **The backend plans the exact moment** (approach A): it works out when the next line comes due, sleeps until then,
    and re-checks on every relevant change. Not a once-a-minute poll.
14. **Subject tags:** `[Overtime Hours Warning]`, `[Overtime Hours Reached]`, `[Overtime Hours Reset]`.
15. **Release order:** the database change ships first and alone (a schema release, then a backend release that only
    bumps the schema). The owner then sets the switches and manager addresses, and only after their go-ahead does the
    release with the emails go out, so the backend starts with the right settings. No business-wide on/off setting.
16. **The warning's lead is a database setting** (default 30 minutes), not fixed in code.
17. **The design is approved** (2026-12-04), with every Claude's call in it.

## Claude's calls

- Sent from the existing alerts address (info@) shown as "SFT Timeclock".
- The hours in every email are the employee's real total when it's sent, so a late email is still accurate.
- Drafted email bodies (design §5); the owner changed only the subject so far.
- From the builder check: reset notices go to the recipients at that moment; any drop counts, break-setting changes
  included; a punch dated ahead gets its own check; an address the server refuses fails that copy only; an address
  that is both the employee's and a manager's gets one copy.
