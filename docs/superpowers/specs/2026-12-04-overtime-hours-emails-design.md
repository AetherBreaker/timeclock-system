# Overtime hours emails

Design, 2026-12-04. The owner's decisions are in `2026-12-04-overtime-hours-emails-decisions.md`; anything marked
*(Claude's call)* here is not one of them.

## 1. Why

Employees should stop before they go over the weekly paid-hours limit, and someone should know when they reach it. The
backend emails the employee 30 minutes before the limit and again at it. Every manager address set for the employee's
group gets its own copy of each, so an employee without an email, or one who doesn't read it, can still be reminded by a
manager. Salaried employees, whose hours over the limit don't matter, can be switched off.

This is the first use of the notification system the original design planned (2026-10-26 design, §6.11 and §14), and
only its email channel.

## 2. Goals, non-goals, anti-goals

**Goals**

- An employee and their group's managers hear 30 minutes before the employee reaches the limit, and again, unmistakably,
  when they reach it, each email sent at that moment.
- A correction never suppresses a real warning: one that brings someone back under a line says so and makes that line's
  email due again.
- The owner chooses the manager addresses per group, and switches either kind of email off per employee.

**Non-goals**

- Texts, phone push, or alerts on the clock's screen; any other alert type.
- Blocking or restricting anyone's punches.
- Editing the manager addresses on the shift page (they're typed into the database by hand).
- Any email from the test database.

**Anti-goals** (failures even if everything else works)

- An email to anyone from `timeclock_test`. Its employees are copies of production's, real addresses included.
- A manager address taken from an employee row (managers' own addresses there are personal).
- One recipient seeing another's address: an employee's personal address on a manager's copy, or the reverse.
- The same email twice to the same person, or a due email silently never sent.

## 3. Constraints

- Production only: the backend serves `timeclock` and `timeclock_test`, and this runs against production alone
  (`Database.production`).
- The measure and the limit are the punch menu's: paid time this week (worked plus paid break, Monday 00:00 to Monday
  00:00 local) from `timeclock_schema.shifts.total_hours`, against `config.settings.weekly_hours_alert`. Every rule for
  counting hours stays in `total_hours`.
- The backend knows only what has reached the database. Clocks upload within seconds normally; an offline clock makes
  the emails late, or wrong until its punches arrive (then a reset notice corrects it, §4.4). Accepted by the owner for
  now.
- Mail goes through aeth_ext's sender from `SETTINGS.alerts_email` (info@), as the payroll report does.
- The clocks are untouched: they read named employee columns, so new ones don't reach them, and no clock release is
  needed.
- The schema migration ships through a backend release-and-pin, never by hand.
- Nothing from production (names, counts, hours) goes into these public repos' docs, tests or commits.

## 4. Behaviour

### 4.1 The two lines

- **Reached line:** the limit, `weekly_hours_alert` (40.00 today).
- **Warning line:** the limit less `config.settings.overtime_warning_minutes` (owner: a database setting; default 30;
  the name is Claude's call). Checked above 0 and below the limit.

Both follow the settings: changing either moves the lines.

### 4.2 Recipients

Each email goes, as a separate message per address, to:

- the employee's `email`, if set and their **employee switch** is on;
- every address in the **manager list** for the employee's current group, if their **managers switch** is on.

Both switches are on by default and independent. An address that is both the employee's and on the manager list gets
one copy *(Claude's call)*. Nobody to send to means nothing is sent, and the alert still counts as handled *(Claude's
call)*. Recipients are read at send time: switching one on later, adding an email, or adding a
manager address doesn't send an email that's already been handled *(Claude's call)*. Inactive employees get nothing.

### 4.3 When the warning and reached emails go out

For each active employee, the backend tracks which of the two emails is **done** this week, and the line each was done
at.

- **On the clock** (an open shift, including on break or at lunch): at or past the reached line with reached not done,
  send the reached email, and the warning counts as done too (a warning has nothing left to warn about). Otherwise, at
  or past the warning line with the warning not done, send the warning.
- **Off the clock:** nothing is sent. Someone already past a line (a correction added time while they were out) gets
  the email at their next clock-in that week, by the rule above.
- An email counts as done only at the line it was done at *(Claude's call)*. A change to either setting mid-week makes
  an email due again at its new line, without a reset notice: raising 40 to 45 after the reached email sends a new
  reached email at 45.
- A new week starts with nothing done. A change to an earlier week's punches sends nothing.

### 4.4 Back under: the reset notice

When a done email's line is above the employee's total, that email is no longer done and the backend sends one **reset
notice**, whichever emails reset. Any cause counts: a page correction, a late upload, a hand edit, or a change to
`paid_break_minutes` or `break_limit_minutes` that lowers the total. It goes at once, on or off the clock *(Claude's
call: it reports a change just made)*. Its recipients are those of §4.2 at that moment: the same people as the email it
undoes, unless switches or addresses changed in between *(Claude's call)*.

### 4.5 Timing

The backend plans the exact moment (the owner's pick, §8):

- **A check** totals every active employee's week, sends whatever is due (§4.3, §4.4), and records it.
- **Next check:** for each employee on the clock and not at lunch, `now + (their next line not done − their total)`;
  the earliest of these. Paid time grows at most as fast as the wall clock, so this is never late. Waking early (a break
  past its allowance) only finds nothing due and plans again. A punch dated ahead of now (a clock's time slightly
  ahead, the auto clock-out's stamp) also gets a check at its time, since until then it doesn't count: a clock-in dated
  a second ahead would otherwise leave nobody on the clock and nothing planned. Nobody on the clock and no punch ahead:
  no check until a change arrives.
- **Changes trigger a check.** Every punch, correction, employee, group and settings change already notifies the
  `timeclock` channel (0001's `notify_change`). Wait a few seconds after a change and check once, so a burst of
  notifications from one save, or an edit made in steps by hand, is judged once *(Claude's call)*.
- **Startup and every reconnect of the listener** run a check, catching what was missed while down.

### 4.6 Failures

- **A send fails:** alert the owner once per outage (aeth_ext `alert`, `wait=False`) and retry a few minutes later.
  Each retry is a full check, so what's due is judged afresh: a warning that couldn't go out before the limit becomes
  just the reached email.
- Each copy is recorded as it's sent, so a retry after a partial failure sends only the copies that didn't go; nobody
  gets one twice *(Claude's call)*.
- **An address the mail server refuses outright** fails that copy alone: alert, record it, and don't retry it
  *(Claude's call)*. Retrying is for outages.
- **A database error:** alert and retry, as the auto clock-out does. Only bugs escape as fatal.

## 5. The emails

Plain text, from info@ shown as "SFT Timeclock" *(Claude's call)*. Every recipient gets the same text. The employee's
name is their full name as the payroll report shows it. Times are the backend's zone, 12-hour; the week is named by its
Monday and Sunday. Hours are written out ("39 hours 30 minutes"; "40 hours" when the minutes are 0 in a line's name).
Every total is the employee's real total when the email is sent, so a late email is still accurate.

The subject's first part is a tag, for mail filters: one filter on `[Overtime Hours` catches all three (owner).

**Warning**

> **Subject:** [Overtime Hours Warning] Ann Smith will reach 40 hours this week at about 2:44 PM
>
> Ann Smith has 39 hours 30 minutes of paid time this week (Monday, November 30 to Sunday, December 6), as of 2:14 PM.
> If they keep working, they'll reach 40 hours at about 2:44 PM.

**Reached**

> **Subject:** [Overtime Hours Reached] Ann Smith has reached 40 hours this week
>
> Ann Smith has reached 40 hours of paid time this week (Monday, November 30 to Sunday, December 6): 40 hours 0 minutes
> as of 2:44 PM. Any more time on the clock this week is over 40 hours.

**Reset**

> **Subject:** [Overtime Hours Reset] Ann Smith is back under 40 hours this week
>
> After a change to their punches, Ann Smith now has 38 hours 50 minutes of paid time this week (Monday, November 30 to
> Sunday, December 6), as of 4:10 PM. The 30-minute warning and the 40-hour email will be sent again if they reach
> those marks.

The examples assume the default 30-minute lead; "30-minute warning" follows the setting. The reset subject names the
lowest line reset ("back under 39 hours 30 minutes" when only the warning resets)
*(Claude's call)*. Its last sentence names the emails that reset: both as above, or "The 40-hour email will be sent
again if they reach 40 hours.", or "The 30-minute warning will be sent again if they reach 39 hours 30 minutes."

## 6. Database (timeclock-schema, one migration)

- **`config.settings`:** `overtime_warning_minutes integer NOT NULL DEFAULT 30`, checked `> 0` and below
  `weekly_hours_alert` in minutes (§4.1). Its change notifies the channel like any settings change, so the backend
  re-plans. The clocks ignore it.

- **`employees`:** two columns, `overtime_emails_to_employee` and `overtime_emails_to_managers`, `boolean NOT NULL
  DEFAULT true` *(names: Claude's call)*. `refuse_own_settings` (0016) refuses an editor changing their own, and its
  message names them. `timeclock_editor_access` gets `SELECT` and `UPDATE` on both (0015's and 0016's column grants).
  `log_employee_changes` logs them already (it logs every column).
- **The manager list:** `backend.group_manager_emails (group_name, email)`, primary key on both. `group_name` references
  `groups (name)` `ON UPDATE CASCADE ON DELETE CASCADE`, so a row reads "Warehouse | someone@..." in DBeaver *(Claude's
  call)*. `email` checked lowercase and well formed, as `backend.report_recipients` (0026). Edited by hand; only
  production's rows are read. No rows at release: the owner adds them. No grants (only the backend's own login reads it).
- **The record of what was sent**, shape left to the builder. It must survive restarts and let the owner see in DBeaver
  every email sent: when, which kind, for which employee and week, to which addresses, and the total it reported. The
  done state of §4.3 can be derived from it or kept beside it.

## 7. The shift page

The backend's employee editor gets both switches, on a card of their own, beside the other switches' pattern: drafted,
saved with the rest, shown with their change history, and locked on your own row (the page's `LOCKED_FOR_SELF` and the
trigger above). When the employee has no email, the employee switch notes that nothing will be sent to them *(Claude's
call)*. Labels are the builder's.

## 8. Approaches considered

| Approach | Trade-off |
| --- | --- |
| **A. Plan the exact moment (chosen by the owner)** | Sends on the mark; a correction or late upload is judged within seconds; idle when nobody is near a line. Reuses the auto clock-out's pattern: a `LISTEN` loop re-planning a dynamic `At` entry on the runner. |
| B. Check every minute | Less code (no listening or planning), but up to a minute late, about 1,440 checks a day when nobody is close, and a failure repeats every minute unless held back. |
| On the clocks | Rejected: two clocks, either can be offline, neither knows the manager addresses or can send mail. |

## 9. Left to the builder

- Code structure: a job module beside `auto_clock_out`, its listener and runner entry; whether to use
  `timeclock_schema.alerts` (if it does, TODO 18, dropping the clock's obsolete confirmation-notice hook, goes in the
  same schema release).
- The sent record's shape (§6), the change delay and retry interval (§4.5, §4.6), how messages are batched to the
  sender.
- The page's labels and layout within §7.
- Tests, against throwaway databases with a fake mail sender; the owner checks the result on production.
- Nothing else about releases: their order is the owner's (§10).

## 10. Release order (owner)

Production must hold the owner's settings before the emails can run, so the database change ships first, alone:

1. **timeclock-schema** release with the migration (§6) and whatever schema code goes with it.
2. **timeclock-backend** release-and-pin that only bumps its timeclock-schema dependency, so the backend applies the
   migration to both databases at startup. No job, no page change. Then tell the owner.
3. **The owner** sets the salaried employees' switches and fills `backend.group_manager_emails` in DBeaver.
4. **Only after the owner's go-ahead,** the timeclock-backend release with the job and the page switches, then the
   submodule bump here. The emails start on that deploy, against settings already in place.
