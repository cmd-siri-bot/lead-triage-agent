-- ============================================================================
-- The scoring engine: facts in, tier and destination out. Plain SQL, so the
-- person who owns the sales process can read it and change it.
--
-- Nothing here calls a model and no number is written in this file. Points and
-- score thresholds come from config/scoring_weights.csv; size bands, funding
-- bands, countries and the hard floor come from config/icp.yaml. Both are loaded
-- by src/build_scoring_db.py.
--
--   v_normalized_leads  one row per lead, every signal joined
--   v_feature_scores    points for each signal
--   v_scored_leads      total, the tier that total earns, and the best score the
--                       lead could have had if the intent reading is wrong
--   v_final_routing     the one decision per lead, with its reason
--
-- Run with: python src/run_scoring.py
-- ============================================================================

DROP VIEW IF EXISTS v_final_routing;
DROP VIEW IF EXISTS v_scored_leads;
DROP VIEW IF EXISTS v_feature_scores;
DROP VIEW IF EXISTS v_normalized_leads;

-- ----------------------------------------------------------------------------
-- 1. One row per lead. Company facts win. What the lead typed on the form fills
--    a gap in the score, but never disqualifies anyone for being small.
-- ----------------------------------------------------------------------------
CREATE VIEW v_normalized_leads AS
SELECT
    l.lead_id, l.title, l.message, l.email,
    cm.matched_company,
    COALESCE(cm.matched_company, 'UNRESOLVABLE') IN ('UNRESOLVABLE', 'AMBIGUOUS') AS is_unresolved,
    cm.method     AS match_method,
    cm.confidence AS match_confidence,
    COALESCE(cm.is_personal_email, 0) AS is_personal_email,
    lc.role,
    lc.intent,
    COALESCE(lc.needs_review, 0) AS needs_review,
    lc.review_reason,
    c.industry_tier,
    c.employee_count_est,
    COALESCE(c.employee_count_est, r.employees) AS employees_for_score,
    c.geography   AS company_geography,
    COALESCE(gc.band, CASE WHEN c.geography IS NULL THEN gl.band END) AS geo_band,
    gl.band       AS lead_geo_band,
    c.funding_stage,
    CASE WHEN cm.is_competitor = 1 OR c.is_competitor = 'TRUE' THEN 'confirmed'
         WHEN c.is_competitor = 'SUSPECTED' THEN 'suspected' END AS competitor
FROM leads l
LEFT JOIN company_matches cm      ON cm.lead_id = l.lead_id
LEFT JOIN lead_classifications lc ON lc.lead_id = l.lead_id
LEFT JOIN companies c             ON c.company_name = cm.matched_company
LEFT JOIN geography_ref gc        ON gc.country = LOWER(TRIM(c.geography))
LEFT JOIN geography_ref gl        ON gl.country = LOWER(TRIM(l.country))
LEFT JOIN range_estimates r       ON r.employee_range = l.employee_range;

-- ----------------------------------------------------------------------------
-- 2. Points. Every value is looked up. A persona or intent without a row scores 0.
-- ----------------------------------------------------------------------------
CREATE VIEW v_feature_scores AS
WITH banded AS (
    SELECT n.*,
        COALESCE(n.industry_tier, 'unknown') AS industry_band,
        COALESCE((SELECT band FROM employee_bands WHERE n.employees_for_score BETWEEN min_n AND max_n), 'unknown')
            AS employee_band,
        COALESCE((SELECT band FROM funding_bands WHERE stage = n.funding_stage), 'unknown') AS funding_band
    FROM v_normalized_leads n
)
SELECT
    b.lead_id, b.employee_band, b.funding_band,
    COALESCE((SELECT points FROM scoring_weights WHERE feature = 'industry' AND value = b.industry_band),
             (SELECT points FROM scoring_weights WHERE feature = 'industry' AND value = 'unknown')) AS industry_pts,
    (SELECT points FROM scoring_weights WHERE feature = 'employee_band' AND value = b.employee_band) AS employee_pts,
    (SELECT points FROM scoring_weights WHERE feature = 'revenue_funding' AND value = b.funding_band) AS revenue_pts,
    COALESCE((SELECT points FROM scoring_weights WHERE feature = 'persona' AND value = b.role), 0) AS persona_pts,
    COALESCE((SELECT points FROM scoring_weights WHERE feature = 'intent' AND value = b.intent), 0) AS intent_pts,
    COALESCE((SELECT points FROM scoring_weights WHERE feature = 'geography' AND value = b.geo_band),
             (SELECT points FROM scoring_weights WHERE feature = 'geography' AND value = 'other')) AS geography_pts,
    CASE WHEN b.is_unresolved THEN 0 ELSE
        CASE WHEN b.is_personal_email = 1
             THEN (SELECT points FROM scoring_weights WHERE feature = 'penalty' AND value = 'personal_email_resolved')
             ELSE 0 END
      + CASE WHEN b.match_confidence * 100 < (SELECT value FROM thresholds WHERE name = 'low_confidence_match_pct')
             THEN (SELECT points FROM scoring_weights WHERE feature = 'penalty' AND value = 'low_confidence_match')
             ELSE 0 END
    END AS penalty_pts
FROM banded b;

-- ----------------------------------------------------------------------------
-- 3. Total and tier. P1 needs the right person AND a buying intent, not points
--    alone. Vague interest stops at P3 (hand audit, 2026-07-19).
-- ----------------------------------------------------------------------------
CREATE VIEW v_scored_leads AS
WITH totals AS (
    SELECT f.*, n.role, n.intent,
        MAX(0, industry_pts + employee_pts + revenue_pts + persona_pts + intent_pts + geography_pts + penalty_pts)
            AS score,
        MAX(0, industry_pts + employee_pts + revenue_pts + persona_pts + geography_pts + penalty_pts
               + (SELECT MAX(points) FROM scoring_weights WHERE feature = 'intent')) AS best_case_score
    FROM v_feature_scores f JOIN v_normalized_leads n ON n.lead_id = f.lead_id
)
SELECT
    lead_id, industry_pts, employee_pts, revenue_pts, persona_pts, intent_pts, geography_pts, penalty_pts,
    employee_band, funding_band, score, best_case_score,
    CASE
        WHEN score >= (SELECT value FROM thresholds WHERE name = 'p1_score')
             AND role IN ('economic_buyer', 'champion')
             AND intent IN ('active_evaluation', 'pricing_inquiry') THEN 'P1'
        WHEN score >= (SELECT value FROM thresholds WHERE name = 'p2_score')
             AND intent <> 'general_research' THEN 'P2'
        WHEN score >= (SELECT value FROM thresholds WHERE name = 'p3_score') THEN 'P3'
        ELSE 'DQ'
    END AS score_tier
FROM totals;

-- ----------------------------------------------------------------------------
-- 4. The decision. First matching rule wins, and the order is the policy:
--      certain disqualifiers   attack, known competitor, sanctioned country, too small
--      a person looks          possible attack, sanctioned country on the form, or an
--                              unsure reading of someone who could be worth a call
--      junk                    job seekers and spam the classifier is sure about
--      a person looks          possible competitor, company not identified
--      the score               everyone else
-- ----------------------------------------------------------------------------
CREATE VIEW v_final_routing AS
WITH decided AS (
    SELECT n.*, s.score, s.best_case_score, s.score_tier,
        CASE
            WHEN n.intent = 'injection_attempt' THEN 'injection_attempt'
            WHEN n.competitor = 'confirmed' THEN 'competitor'
            WHEN n.geo_band = 'restricted' THEN 'restricted_country'
            WHEN n.employee_count_est < (SELECT value FROM thresholds WHERE name = 'hard_floor_employees')
                THEN 'below_hard_floor'
            WHEN n.review_reason = 'possible_injection' THEN 'possible_injection'
            WHEN n.needs_review = 1 AND (n.is_unresolved
                 OR s.best_case_score >= (SELECT value FROM thresholds WHERE name = 'p2_score')) THEN n.review_reason
            WHEN n.intent IN ('job_seeking', 'spam_or_garbage') THEN n.intent
            WHEN n.lead_geo_band = 'restricted' THEN 'check_country'
            WHEN n.competitor = 'suspected' OR n.intent = 'competitor_recon' THEN 'possible_competitor'
            WHEN n.is_unresolved THEN 'cannot_resolve'
        END AS reason
    FROM v_normalized_leads n JOIN v_scored_leads s ON s.lead_id = n.lead_id
)
SELECT
    lead_id, matched_company, role, intent, match_method, match_confidence, score,
    CASE
        WHEN reason IN ('injection_attempt', 'competitor', 'restricted_country', 'below_hard_floor', 'job_seeking',
                        'spam_or_garbage') THEN 'DQ'
        WHEN reason IS NOT NULL THEN 'HUMAN_REVIEW'
        ELSE score_tier
    END AS final_tier,
    reason AS dq_reason,
    CASE
        WHEN reason = 'injection_attempt' THEN 'security_log'
        WHEN reason IN ('competitor', 'restricted_country', 'below_hard_floor', 'job_seeking', 'spam_or_garbage')
            THEN 'suppress'
        WHEN reason IS NOT NULL THEN 'human_queue:' || reason
        WHEN score_tier = 'P1' THEN 'ae_queue:' || CASE
            WHEN employee_count_est >= (SELECT value FROM thresholds WHERE name = 'enterprise_employees')
            THEN 'enterprise' ELSE 'mid_market' END
        WHEN score_tier = 'P2' THEN 'sdr_queue'
        WHEN score_tier = 'P3' THEN 'nurture'
        ELSE 'suppress'
    END AS routing
FROM decided;
