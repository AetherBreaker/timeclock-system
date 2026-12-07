-- SourceAFIS monitoring, run by hand with psql against the production database (owner decision 14: queries, no page).
-- Each query starts at its `-- name:` line. "Local day" is the backend's zone, backend.environment.tz.

-- name: daily_decisions
-- Scans per local day by who decided and the setting they ran under, with how many matched.
SELECT (s.at AT TIME ZONE env.tz)::date AS day, s.decided_by, s.matcher_setting,
       count(*) AS scans, count(*) FILTER (WHERE s.result = 'matched') AS matched
FROM fingerprint_scans s
CROSS JOIN backend.environment env
GROUP BY 1, 2, 3
ORDER BY 1 DESC, 2, 3;

-- name: disagreements
-- Scans where the matchers differ in result, or both matched but to different employees. Needs both answers, so scans
-- from before the switch or without an image are left out.
SELECT s.at, s.id, s.old_result, s.afis_result, s.decided_by,
       nullif(concat_ws(' ', e.first_name, e.middle_name, e.last_name), '') AS old_employee_name, s.best_score AS old_score,
       nullif(concat_ws(' ', ae.first_name, ae.middle_name, ae.last_name), '') AS afis_employee_name, s.afis_best_score AS afis_score
FROM fingerprint_scans s
LEFT JOIN employees e ON e.id = s.best_employee_id
LEFT JOIN employees ae ON ae.id = s.afis_best_employee_id
WHERE s.old_result IS NOT NULL AND s.afis_result IS NOT NULL
  AND (s.old_result <> s.afis_result
       OR (s.old_result = 'matched' AND s.best_employee_id IS DISTINCT FROM s.afis_best_employee_id))
ORDER BY s.at DESC;

-- name: uncovered_fingers
-- Active employees' fingerprints with no active SourceAFIS print, counted per employee.
SELECT e.id AS employee_id, concat_ws(' ', e.first_name, e.middle_name, e.last_name) AS employee_name,
       count(*) AS uncovered, array_agg(f.finger::text ORDER BY f.finger) AS fingers
FROM fingerprints f
JOIN employees e ON e.id = f.employee_id AND e.active
WHERE NOT EXISTS (SELECT FROM afis_prints p WHERE p.fingerprint_id = f.id AND p.active)
GROUP BY e.id
ORDER BY uncovered DESC, employee_name;

-- name: lead_rule_what_if
-- With `\set lead 10`: of SourceAFIS-decided matches, how many led the runner-up by less than :lead, and how many of those
-- punched as someone other than the SourceAFIS best. No runner-up counts as a lead of the whole score; matches with no
-- punch can't be judged wrong.
SELECT count(*) AS matches,
       count(*) FILTER (WHERE under) AS under_lead,
       count(*) FILTER (WHERE under AND wrong) AS wrong_person
FROM (
  SELECT s.afis_best_score - coalesce(s.afis_other_score, 0) < :lead AS under,
         p.employee_id IS DISTINCT FROM s.afis_best_employee_id AND p.id IS NOT NULL AS wrong
  FROM fingerprint_scans s
  LEFT JOIN punches p ON p.id = s.punch_id
  WHERE s.decided_by = 'sourceafis' AND s.result = 'matched'
) m;
