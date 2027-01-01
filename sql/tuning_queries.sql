-- ============================================================================
-- "What if we changed this?" Read-only questions to ask before editing
-- config/scoring_weights.csv. Run a pipeline first, then:
--
--   sqlite3 -header -column data/enrichment.db < sql/tuning_queries.sql
--
-- To see a change for real: edit the CSV, run src/build_scoring_db.py and
-- src/run_scoring.py. Both take about a second and call no model.
-- ============================================================================

-- 1. What if sweet-spot companies were worth 20 points, up from 15? Which leads would
--    cross a line, by name.
WITH line AS (SELECT MAX(CASE WHEN name = 'p1_score' THEN value END) AS p1,
                     MAX(CASE WHEN name = 'p2_score' THEN value END) AS p2,
                     MAX(CASE WHEN name = 'p3_score' THEN value END) AS p3 FROM thresholds),
     proposed AS (SELECT lead_id, score, score + 5 AS new_score FROM v_scored_leads WHERE employee_band = 'sweet_spot')
SELECT p.lead_id, r.matched_company, r.role, r.intent, r.final_tier AS tier_now, p.score, p.new_score
FROM proposed p JOIN v_final_routing r USING (lead_id), line
WHERE r.dq_reason IS NULL AND (
      -- points only move a lead that also passes the gates in v_scored_leads
      (r.final_tier = 'P2' AND p.new_score >= p1 AND r.role IN ('economic_buyer', 'champion')
         AND r.intent IN ('active_evaluation', 'pricing_inquiry'))
   OR (r.final_tier = 'P3' AND p.new_score >= p2 AND r.intent <> 'general_research')
   OR (r.final_tier = 'DQ' AND p.new_score >= p3))
ORDER BY p.new_score DESC;

-- 2. Is P1 too generous? How many leads each P1 threshold would give the account executives.
WITH RECURSIVE t(threshold) AS (SELECT 75 UNION ALL SELECT threshold + 5 FROM t WHERE threshold < 95)
SELECT threshold,
       (SELECT COUNT(*) FROM v_final_routing WHERE final_tier = 'P1' AND score >= threshold) AS still_p1,
       ROUND(100.0 * (SELECT COUNT(*) FROM v_final_routing WHERE final_tier = 'P1' AND score >= threshold)
             / (SELECT COUNT(*) FROM leads), 1) AS pct_of_leads
FROM t;

-- 3. What are people being asked to look at, and would it have been worth it?
SELECT dq_reason AS why, COUNT(*) AS leads, ROUND(AVG(s.score)) AS avg_score, MAX(s.best_case_score) AS best_possible
FROM v_final_routing r JOIN v_scored_leads s USING (lead_id)
WHERE final_tier = 'HUMAN_REVIEW' GROUP BY dq_reason ORDER BY leads DESC;

-- 4. Public companies by real revenue. Funding stage gives all of these the same points.
SELECT c.company_name, c.employee_count_est, ROUND(e.sec_revenue_usd / 1e6) AS revenue_musd, e.sec_revenue_fy AS fiscal_year
FROM companies c JOIN enrichments e USING (domain)
WHERE c.funding_stage = 'public' AND e.sec_revenue_usd IS NOT NULL
ORDER BY e.sec_revenue_usd DESC LIMIT 15;
