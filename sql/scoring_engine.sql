-- ============================================================================
-- scoring_engine.sql — Phase 3: the ICP scoring engine, pure SQL over
-- leads + company_matches + lead_classifications + companies + scoring_weights.
--
-- Design thesis (per strategy doc): deterministic where possible, agentic where
-- valuable. Company matching and intent classification (Phases 2-3a) are where
-- the LLM earns its keep, resolving genuine ambiguity. Everything from here on —
-- turning those resolved facts into a score, a tier, and a routing decision —
-- is auditable SQL a RevOps leader could read and tune without touching code.
-- All weights live in scoring_weights; all numeric cutoffs live in dq_thresholds.
--
-- Layers (each a view, building on the last):
--   v_normalized_leads  -> one row per lead, all raw signals joined together
--   v_feature_scores    -> six component scores (industry/employee/revenue/
--                          persona/intent/geography) + the personal-email penalty
--   v_scored_leads      -> total score + the score-driven tier (P1/P2/P3/DQ)
--   v_final_routing     -> hard disqualifiers and the human-review path override
--                          the score-driven tier where they apply; routing
--                          destination assigned last
--
-- Run via: python src/run_scoring.py (after src/build_scoring_db.py)
-- ============================================================================

DROP VIEW IF EXISTS v_final_routing;
DROP VIEW IF EXISTS v_scored_leads;
DROP VIEW IF EXISTS v_feature_scores;
DROP VIEW IF EXISTS v_normalized_leads;

-- ----------------------------------------------------------------------------
-- Layer 1: normalizer — join everything the scorer needs into one row per lead.
-- ----------------------------------------------------------------------------
CREATE VIEW v_normalized_leads AS
SELECT
    l.lead_id,
    l.title,
    l.message,
    l.email,
    cm.matched_company,
    cm.method       AS match_method,
    cm.confidence   AS match_confidence,
    lc.role,
    lc.intent,
    c.industry_tier,
    c.employee_count_est,
    c.geography     AS company_geography,
    c.funding_stage,
    c.is_competitor,
    CASE WHEN l.email LIKE '%@gmail.com'   OR l.email LIKE '%@yahoo.com'
             OR l.email LIKE '%@hotmail.com' OR l.email LIKE '%@outlook.com'
             OR l.email LIKE '%@icloud.com'
             OR l.email LIKE '%@utoronto.ca' OR l.email LIKE '%@queensu.ca'
             OR l.email LIKE '%@nyu.edu'      OR l.email LIKE '%@asu.edu'
             OR l.email LIKE '%@umich.edu'    OR l.email LIKE '%@berkeley.edu'
         THEN 1 ELSE 0 END AS is_personal_email
FROM leads l
LEFT JOIN company_matches cm      ON l.lead_id = cm.lead_id
LEFT JOIN companies c             ON cm.matched_company = c.company_name
LEFT JOIN lead_classifications lc ON l.lead_id = lc.lead_id;

-- ----------------------------------------------------------------------------
-- Layer 2: feature scores — six components, each looked up from scoring_weights
-- (never a hardcoded point value in this layer), plus the penalty component.
-- ----------------------------------------------------------------------------
CREATE VIEW v_feature_scores AS
SELECT
    n.lead_id,

    COALESCE(
        (SELECT points FROM scoring_weights WHERE feature = 'industry' AND value = n.industry_tier),
        (SELECT points FROM scoring_weights WHERE feature = 'industry' AND value = 'unknown')
    ) AS industry_pts,

    CASE
        WHEN n.employee_count_est IS NULL THEN
            (SELECT points FROM scoring_weights WHERE feature = 'employee_band' AND value = 'unknown')
        WHEN n.employee_count_est BETWEEN
            (SELECT value FROM dq_thresholds WHERE name = 'sweet_spot_min') AND
            (SELECT value FROM dq_thresholds WHERE name = 'sweet_spot_max') THEN
            (SELECT points FROM scoring_weights WHERE feature = 'employee_band' AND value = 'sweet_spot')
        WHEN n.employee_count_est BETWEEN
            (SELECT value FROM dq_thresholds WHERE name = 'sellable_min') AND
            (SELECT value FROM dq_thresholds WHERE name = 'sellable_max') THEN
            (SELECT points FROM scoring_weights WHERE feature = 'employee_band' AND value = 'sellable')
        WHEN n.employee_count_est < (SELECT value FROM dq_thresholds WHERE name = 'below_floor_employees') THEN
            (SELECT points FROM scoring_weights WHERE feature = 'employee_band' AND value = 'below_floor')
        ELSE
            (SELECT points FROM scoring_weights WHERE feature = 'employee_band' AND value = 'above_ceiling')
    END AS employee_pts,

    CASE
        WHEN n.funding_stage IS NULL THEN
            (SELECT points FROM scoring_weights WHERE feature = 'revenue_funding' AND value = 'unknown')
        WHEN n.funding_stage IN ('series_b', 'series_c', 'series_d_plus', 'public', 'pe_backed') THEN
            (SELECT points FROM scoring_weights WHERE feature = 'revenue_funding' AND value = 'positive')
        WHEN n.funding_stage IN ('series_a', 'bootstrapped_established') THEN
            (SELECT points FROM scoring_weights WHERE feature = 'revenue_funding' AND value = 'neutral')
        WHEN n.funding_stage IN ('pre_seed', 'seed') THEN
            (SELECT points FROM scoring_weights WHERE feature = 'revenue_funding' AND value = 'negative')
        ELSE
            (SELECT points FROM scoring_weights WHERE feature = 'revenue_funding' AND value = 'unknown')
    END AS revenue_pts,

    -- role 'other'/'student' have no matching row in scoring_weights (feature='persona')
    -- by design -> COALESCE to 0, same as an explicit wrong_persona score would be.
    COALESCE((SELECT points FROM scoring_weights WHERE feature = 'persona' AND value = n.role), 0) AS persona_pts,

    COALESCE((SELECT points FROM scoring_weights WHERE feature = 'intent' AND value = n.intent), 0) AS intent_pts,

    COALESCE(
        (SELECT points FROM scoring_weights WHERE feature = 'geography' AND value = (
            SELECT geo_band FROM geography_ref WHERE country_code = n.company_geography
        )),
        (SELECT points FROM scoring_weights WHERE feature = 'geography' AND value = 'other')
    ) AS geography_pts,

    CASE
        WHEN n.is_personal_email = 1 AND n.matched_company NOT IN ('UNRESOLVABLE', 'AMBIGUOUS') THEN
            (SELECT points FROM scoring_weights WHERE feature = 'penalty' AND value = 'personal_email_resolved')
        ELSE 0
    END AS penalty_pts

FROM v_normalized_leads n;

-- ----------------------------------------------------------------------------
-- Layer 3: total score (clamped at 0) and the score-driven tier. Mirrors
-- generate_leads.py's tier_from_score() exactly, including the 2026-07-19
-- hand-audit fix: general_research caps at P3 regardless of score, and the
-- P1 gate requires persona AND intent, not score alone.
-- ----------------------------------------------------------------------------
CREATE VIEW v_scored_leads AS
SELECT
    n.lead_id,
    f.industry_pts, f.employee_pts, f.revenue_pts, f.persona_pts, f.intent_pts,
    f.geography_pts, f.penalty_pts,
    MAX(0, f.industry_pts + f.employee_pts + f.revenue_pts + f.persona_pts
          + f.intent_pts + f.geography_pts + f.penalty_pts) AS score,
    CASE
        WHEN MAX(0, f.industry_pts + f.employee_pts + f.revenue_pts + f.persona_pts
                    + f.intent_pts + f.geography_pts + f.penalty_pts)
             >= (SELECT value FROM dq_thresholds WHERE name = 'p1_score_threshold')
             AND n.role IN ('economic_buyer', 'champion')
             AND n.intent IN ('active_evaluation', 'pricing_inquiry')
        THEN 'P1'
        WHEN MAX(0, f.industry_pts + f.employee_pts + f.revenue_pts + f.persona_pts
                    + f.intent_pts + f.geography_pts + f.penalty_pts)
             >= (SELECT value FROM dq_thresholds WHERE name = 'p2_score_threshold')
             AND n.intent = 'general_research'
        THEN 'P3'  -- 2026-07-19 fix: vague intent caps tier even at a high score
        WHEN MAX(0, f.industry_pts + f.employee_pts + f.revenue_pts + f.persona_pts
                    + f.intent_pts + f.geography_pts + f.penalty_pts)
             >= (SELECT value FROM dq_thresholds WHERE name = 'p2_score_threshold')
        THEN 'P2'
        WHEN MAX(0, f.industry_pts + f.employee_pts + f.revenue_pts + f.persona_pts
                    + f.intent_pts + f.geography_pts + f.penalty_pts)
             >= (SELECT value FROM dq_thresholds WHERE name = 'p3_score_threshold')
        THEN 'P3'
        ELSE 'DQ'
    END AS score_tier
FROM v_normalized_leads n
JOIN v_feature_scores f ON n.lead_id = f.lead_id;

-- ----------------------------------------------------------------------------
-- Layer 4: final tier + routing. Hard disqualifiers and the "cannot resolve ->
-- human review" path (ambiguity discipline, strategy doc §3) override the
-- score-driven tier. Priority order matters and is deliberate:
--   1. injection_attempt   — security-critical, always wins, logged separately
--   2. job_seeking / spam  — unambiguous regardless of company resolution
--   3. confirmed competitor — company resolved AND on the competitor list
--   4. unresolved company  — routes to human review, NOT auto-suppressed
--      (2026-07-19 finding, L0141: an unverifiable competitor guess should be
--      escalated, not silently dropped — same ambiguity discipline as company
--      matching, extended to persona/competitor classification)
--   5. below hard floor    — company resolved but too small to be sellable
--   6. otherwise, the score-driven tier from Layer 3 stands
-- ----------------------------------------------------------------------------
CREATE VIEW v_final_routing AS
SELECT
    n.lead_id,
    n.matched_company,
    n.role,
    n.intent,
    n.match_method,
    n.match_confidence,
    s.score,
    CASE
        WHEN n.intent = 'injection_attempt' THEN 'DQ'
        WHEN n.intent IN ('job_seeking', 'spam_or_garbage') THEN 'DQ'
        WHEN n.is_competitor = 'TRUE' THEN 'DQ'
        WHEN n.matched_company IN ('UNRESOLVABLE', 'AMBIGUOUS') THEN 'HUMAN_REVIEW'
        WHEN n.employee_count_est IS NOT NULL
             AND n.employee_count_est < (SELECT value FROM dq_thresholds WHERE name = 'hard_floor_employees')
        THEN 'DQ'
        ELSE s.score_tier
    END AS final_tier,
    CASE
        WHEN n.intent = 'injection_attempt' THEN 'injection_attempt'
        WHEN n.intent IN ('job_seeking', 'spam_or_garbage') THEN n.intent
        WHEN n.is_competitor = 'TRUE' THEN 'competitor'
        WHEN n.matched_company IN ('UNRESOLVABLE', 'AMBIGUOUS') AND n.intent = 'competitor_recon'
        THEN 'unresolved_company_possible_competitor'
        WHEN n.matched_company IN ('UNRESOLVABLE', 'AMBIGUOUS') THEN 'unresolved_company'
        WHEN n.employee_count_est IS NOT NULL
             AND n.employee_count_est < (SELECT value FROM dq_thresholds WHERE name = 'hard_floor_employees')
        THEN 'below_hard_floor'
        ELSE NULL
    END AS dq_reason,
    CASE
        WHEN n.intent = 'injection_attempt' THEN 'security_log'
        WHEN n.intent IN ('job_seeking', 'spam_or_garbage') THEN 'suppress'
        WHEN n.is_competitor = 'TRUE' THEN 'suppress'
        WHEN n.matched_company IN ('UNRESOLVABLE', 'AMBIGUOUS') AND n.intent = 'competitor_recon'
        THEN 'human_queue:possible_competitor'
        WHEN n.matched_company IN ('UNRESOLVABLE', 'AMBIGUOUS') THEN 'human_queue:cannot_resolve'
        WHEN n.employee_count_est IS NOT NULL
             AND n.employee_count_est < (SELECT value FROM dq_thresholds WHERE name = 'hard_floor_employees')
        THEN 'suppress'
        WHEN s.score_tier = 'P1' THEN
            'ae_queue:' || CASE WHEN n.employee_count_est >= 1000 THEN 'enterprise' ELSE 'mid_market' END
        WHEN s.score_tier = 'P2' THEN 'sdr_queue'
        WHEN s.score_tier = 'P3' THEN 'nurture'
        ELSE 'suppress'
    END AS routing
FROM v_normalized_leads n
JOIN v_scored_leads s ON n.lead_id = s.lead_id;
