-- SourceAFIS operations, run by hand with psql against the production database. One statement per line, each under its
-- comment; replace every <placeholder>, angle brackets included. Fingers: left_/right_ + thumb, index, middle, ring, little.

-- EMERGENCY: flip back to the old matcher. Every clock takes it on its next scan.
UPDATE config.settings SET fingerprint_matcher = 'old';
-- Flip to SourceAFIS deciding; a finger SourceAFIS covers can't be matched by the old matcher.
UPDATE config.settings SET fingerprint_matcher = 'sourceafis';
-- Flip to SourceAFIS deciding, with the old matcher still able to match any finger SourceAFIS rejects.
UPDATE config.settings SET fingerprint_matcher = 'sourceafis_any';

-- Refine one finger (find its id below); list several ids comma-separated.
INSERT INTO backend.afis_refine_runs (fingerprint_ids) VALUES ('{<fingerprint id>}');
-- The latest refine run's status and counts (built and rejected list fingerprint ids in `results`).
SELECT id, requested_by, status, requested_at, started_at, finished_at, error, results->'scans' AS scans, jsonb_array_length(results->'built') AS built, results->'unchanged' AS unchanged, results->'too_few' AS too_few, results->'held' AS held, results->'gone' AS gone, results->'pruned' AS pruned, jsonb_array_length(results->'rejected') AS rejected, results->'failed' AS failed, results->'seconds' AS seconds, results->'fingerprints' AS fingerprints, results->'skipped' AS skipped, results->'dropped' AS dropped FROM backend.afis_refine_runs ORDER BY id DESC LIMIT 1;

-- Find a fingerprint id by employee name and finger, with whether it has an active SourceAFIS print and a hold.
SELECT f.id, concat_ws(' ', e.first_name, e.middle_name, e.last_name) AS employee_name, f.finger, EXISTS (SELECT FROM afis_prints p WHERE p.fingerprint_id = f.id AND p.active) AS covered, EXISTS (SELECT FROM afis_holds h WHERE h.fingerprint_id = f.id) AS held FROM fingerprints f JOIN employees e ON e.id = f.employee_id WHERE concat_ws(' ', e.first_name, e.middle_name, e.last_name) ILIKE '%<name>%' AND f.finger = '<finger>';
-- Undo a finger's SourceAFIS print one step (swapped, uncovered or restored); it also holds the finger from refining.
SELECT backend.afis_undo('<fingerprint id>');
-- Clear a finger's hold, so refine runs may rebuild it again.
DELETE FROM afis_holds WHERE fingerprint_id = '<fingerprint id>';

-- How many days old a confirmed scan must be before refining may build from it.
UPDATE config.settings SET afis_refine_wait_days = <days>;
-- How far back registration and refinement check other people's scans; 0 turns it off; the speed knob.
UPDATE config.settings SET afis_resemblance_days = <days>;
