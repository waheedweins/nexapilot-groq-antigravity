"""Deterministic 100-point B2B lead scoring engine.

Rubric (100 points total):
  - target_industry:           25
  - company_size:              20
  - valid_website:             10
  - relevant_location:         15
  - verified_business_contact: 15
  - buying_intent:             15

Classification thresholds:
  - 75..100 -> hot
  - 45..74  -> warm
  - 0..44   -> cold
"""

from urllib.parse import urlparse

from app.schemas import QualificationResult, ScoreBreakdown

DEFAULT_INTENT_KEYWORDS = (
    "automation",
    "ai",
    "growth",
    "expansion",
    "hiring",
    "funding",
    "solar",
    "enterprise",
    "transformation",
    "crm",
    "efficiency",
)


def _is_valid_website(website: str | None) -> bool:
    if not website or not isinstance(website, str):
        return False
    candidate = website.strip()
    if not candidate:
        return False
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    parsed = urlparse(candidate)
    host = parsed.hostname or ""
    return "." in host and len(host) >= 4


def _matches_any(value: str | None, targets: list[str]) -> bool:
    if not value or not targets:
        return False
    lower_val = value.lower()
    return any(
        t.strip().lower() in lower_val or lower_val in t.strip().lower()
        for t in targets
        if t
    )


def score_to_label(points: int) -> str:
    if points >= 75:
        return "hot"
    if points >= 45:
        return "warm"
    return "cold"


def calculate_lead_score(
    *,
    website: str | None = None,
    industry: str | None = None,
    location: str | None = None,
    employee_count: int | None = None,
    contact_email: str | None = None,
    email_verified: bool = False,
    evidence_text: str = "",
    target_industries: list[str] | None = None,
    target_locations: list[str] | None = None,
    min_employees: int | None = None,
    max_employees: int | None = None,
    intent_keywords: list[str] | None = None,
    disqualifiers: list[str] | None = None,
) -> QualificationResult:
    """Computes a deterministic 0-100 lead score with full factor breakdown."""
    text_lower = (evidence_text or "").lower()
    if disqualifiers and any(d.strip().lower() in text_lower for d in disqualifiers if d):
        breakdown = ScoreBreakdown()
        return QualificationResult(
            score_points=0,
            score_label="cold",
            breakdown=breakdown,
            reasoning="Disqualified based on ICP exclusion criteria.",
        )

    # 1. Target industry (25 pts)
    industry_pts = 0
    if target_industries:
        if _matches_any(industry, target_industries):
            industry_pts = 25
        elif any(t.strip().lower() in text_lower for t in target_industries if t):
            industry_pts = 15
    elif industry:
        industry_pts = 15

    # 2. Company size (20 pts)
    size_pts = 0
    if employee_count is not None and employee_count > 0:
        min_ok = min_employees is None or employee_count >= min_employees
        max_ok = max_employees is None or employee_count <= max_employees
        if min_ok and max_ok:
            size_pts = 20
        elif min_employees is not None and employee_count >= max(1, min_employees // 2):
            size_pts = 10

    # 3. Valid website (10 pts)
    website_pts = 10 if _is_valid_website(website) else 0

    # 4. Relevant location (15 pts)
    location_pts = 0
    if target_locations:
        if _matches_any(location, target_locations):
            location_pts = 15
        elif any(loc.strip().lower() in text_lower for loc in target_locations if loc):
            location_pts = 10
    elif location:
        location_pts = 10

    # 5. Verified business contact (15 pts)
    contact_pts = 0
    if email_verified and contact_email:
        contact_pts = 15
    elif contact_email and "@" in contact_email:
        contact_pts = 8

    # 6. Buying intent signals (15 pts)
    keywords = intent_keywords if intent_keywords else list(DEFAULT_INTENT_KEYWORDS)
    matched_keywords = [kw for kw in keywords if kw and kw.strip().lower() in text_lower]
    if len(matched_keywords) >= 2:
        intent_pts = 15
    elif len(matched_keywords) == 1:
        intent_pts = 8
    else:
        intent_pts = 0

    breakdown = ScoreBreakdown(
        target_industry=industry_pts,
        company_size=size_pts,
        valid_website=website_pts,
        relevant_location=location_pts,
        verified_business_contact=contact_pts,
        buying_intent=intent_pts,
    )
    total = breakdown.total
    label = score_to_label(total)

    reasons = [
        f"Score {total}/100 ({label}):",
        f"industry={industry_pts}/25",
        f"size={size_pts}/20",
        f"website={website_pts}/10",
        f"location={location_pts}/15",
        f"contact={contact_pts}/15",
        f"intent={intent_pts}/15",
    ]
    if matched_keywords:
        reasons.append(f"intent_signals={','.join(matched_keywords[:4])}")

    return QualificationResult(
        score_points=total,
        score_label=label,  # type: ignore[arg-type]
        breakdown=breakdown,
        reasoning=" | ".join(reasons),
    )
