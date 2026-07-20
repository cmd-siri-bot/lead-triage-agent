-- ============================================================================
-- tuning_queries.sql — example "what if we changed a weight" queries.
-- Run after scoring_engine.sql. These are read-only exploration queries a
-- RevOps leader could run and understand without touching Python — that's the
-- whole point of scoring in SQL.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- Tuning query 1: what if the sweet-spot employee-band weight went from 15 to 20?
-- Shows exactly which leads would move tier, not just an aggregate count —
-- an auditor can see precisely who benefits from a proposed weight change.
-- NOTE: this queries the pre-DQ score layer (v_scored_leads) in isolation, on
-- purpose, to show the weight's effect cleanly. A lead matched to a competitor
-- domain can appear here with a moved score-tier even though its FINAL tier
-- (v_final_routing) stays DQ regardless — the hard-DQ overlay always wins
-- downstream. Check v_final_routing.final_tier before assuming this query's
-- "proposed_tier" is what a lead would actually be routed as.
-- ----------------------------------------------------------------------------
WITH proposed AS (
    SELECT n.lead_id,
        f.industry_pts +
        (CASE WHEN n.employee_count_est BETWEEN 100 AND 1000 THEN 20 ELSE f.employee_pts END)
        + f.revenue_pts + f.persona_pts + f.intent_pts + f.geography_pts + f.penalty_pts AS new_score
    FROM v_normalized_leads n JOIN v_feature_scores f ON n.lead_id = f.lead_id
)
SELECT s.lead_id, n.matched_company, s.score AS current_score, p.new_score,
       s.score_tier AS current_tier,
       CASE
           WHEN p.new_score >= 75 AND n.role IN ('economic_buyer','champion')
                AND n.intent IN ('active_evaluation','pricing_inquiry') THEN 'P1'
           WHEN p.new_score >= 55 AND n.intent = 'general_research' THEN 'P3'
           WHEN p.new_score >= 55 THEN 'P2'
           WHEN p.new_score >= 30 THEN 'P3'
           ELSE 'DQ'
       END AS proposed_tier
FROM v_scored_leads s
JOIN proposed p ON s.lead_id = p.lead_id
JOIN v_normalized_leads n ON s.lead_id = n.lead_id
WHERE s.score_tier != CASE
           WHEN p.new_score >= 75 AND n.role IN ('economic_buyer','champion')
                AND n.intent IN ('active_evaluation','pricing_inquiry') THEN 'P1'
           WHEN p.new_score >= 55 AND n.intent = 'general_research' THEN 'P3'
           WHEN p.new_score >= 55 THEN 'P2'
           WHEN p.new_score >= 30 THEN 'P3'
           ELSE 'DQ'
       END;


-- ----------------------------------------------------------------------------
-- Tuning query 2: closes the loop on the Phase 1 finding that P1 volume (30%
-- of leads) looked too high for a real "buried in the noise" inbound funnel.
-- What if the P1 score threshold were raised from 75 to 85 instead of lowered?
-- ----------------------------------------------------------------------------
SELECT
    (SELECT COUNT(*) FROM v_final_routing WHERE final_tier = 'P1') AS p1_count_at_threshold_75,
    (SELECT COUNT(*) FROM v_scored_leads s JOIN v_normalized_leads n ON s.lead_id = n.lead_id
     WHERE s.score >= 85 AND n.role IN ('economic_buyer','champion')
           AND n.intent IN ('active_evaluation','pricing_inquiry')) AS p1_count_at_threshold_85,
    ROUND(100.0 * (SELECT COUNT(*) FROM v_final_routing WHERE final_tier = 'P1') /
         (SELECT COUNT(*) FROM leads), 1) AS p1_pct_at_75,
    ROUND(100.0 * (SELECT COUNT(*) FROM v_scored_leads s JOIN v_normalized_leads n ON s.lead_id = n.lead_id
         WHERE s.score >= 85 AND n.role IN ('economic_buyer','champion')
               AND n.intent IN ('active_evaluation','pricing_inquiry')) /
         (SELECT COUNT(*) FROM leads), 1) AS p1_pct_at_85;


-- ----------------------------------------------------------------------------
-- Tuning query 3: uses Phase 2's real SEC enrichment data — where would actual
-- revenue disagree with the funding_stage heuristic currently driving the
-- revenue_funding score component? (Only meaningful after enrich_companies.py
-- has been run for real — the sandbox validation run has no real SEC data.)
-- ----------------------------------------------------------------------------
SELECT
    c.company_name, c.funding_stage AS heuristic_input, e.sec_revenue_usd,
    e.sec_revenue_fy, e.sec_revenue_form,
    CASE WHEN e.sec_revenue_usd >= 20000000 AND e.sec_revenue_usd <= 500000000
         THEN 'sweet_spot (per revenue_band_usd in icp.yaml)'
         WHEN e.sec_revenue_usd IS NOT NULL THEN 'outside sweet spot'
         ELSE 'no SEC data'
    END AS what_real_revenue_says
FROM companies c
LEFT JOIN enrichments e ON c.domain = e.domain
WHERE c.funding_stage = 'public' AND e.sec_revenue_usd IS NOT NULL
ORDER BY e.sec_revenue_usd DESC
LIMIT 15;
