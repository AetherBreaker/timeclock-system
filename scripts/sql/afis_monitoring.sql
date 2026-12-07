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
-- With `\set lead 10`: of SourceAFIS-decided matches, how many led the runner-up by less than :lead, and of those, how many
-- show a sign of the wrong person. The punch is always SourceAFIS's pick, so the signs are a later correction of the punch
-- (an amend, or a void: both are punch_corrections rows) and the old matcher matching someone else. No runner-up counts as
-- a lead of the whole score.
SELECT count(*) AS matches,
       count(*) FILTER (WHERE under) AS under_lead,
       count(*) FILTER (WHERE under AND corrected) AS corrected,
       count(*) FILTER (WHERE under AND old_disagrees) AS old_disagrees
FROM (
  SELECT s.afis_best_score - coalesce(s.afis_other_score, 0) < :lead AS under,
         EXISTS (SELECT FROM punch_corrections c WHERE c.punch_id = s.punch_id) AS corrected,
         s.old_result = 'matched' AND s.best_employee_id IS DISTINCT FROM s.afis_best_employee_id AS old_disagrees
  FROM fingerprint_scans s
  WHERE s.decided_by = 'sourceafis' AND s.result = 'matched'
) m;

-- name: afis_timing
-- SourceAFIS's time per scan (extraction and scoring, ms) per clock per local day. Scans with no afis_ms (no image, or
-- skipped under `old` while the clock's SourceAFIS worker was busy) are left out.
SELECT (s.at AT TIME ZONE env.tz)::date AS day, s.instance_id, count(*) AS scans,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY s.afis_ms) AS median_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY s.afis_ms) AS p95_ms,
       max(s.afis_ms) AS max_ms
FROM fingerprint_scans s
CROSS JOIN backend.environment env
WHERE s.afis_ms IS NOT NULL
GROUP BY 1, 2
ORDER BY 1 DESC, 2;
