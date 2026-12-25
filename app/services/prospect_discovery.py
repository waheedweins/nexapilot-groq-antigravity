"""Prospect discovery service with pluggable providers, deduplication, and scoring."""

import re
from typing import Protocol
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.scoring import calculate_lead_score
from app.database.models import (
    AuditEvent,
    Campaign,
    Contact,
    Enrichment,
    ICPProfile,
    LeadSource,
    Prospect,
)
from app.logging_config import get_logger
from app.schemas import DiscoveredProspect
from app.tools.duckduckgo_search import search_via_duckduckgo

logger = get_logger(__name__)

EXCLUDED_DOMAINS = {
    "linkedin.com",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "wikipedia.org",
    "reddit.com",
    "indeed.com",
    "glassdoor.com",
    "crunchbase.com",
    "bloomberg.com",
    "yelp.com",
    "zoominfo.com",
    "clutch.co",
    "g2.com",
    "pinterest.com",
    "tiktok.com",
}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def normalize_domain(url_or_domain: str | None) -> str:
    """Normalizes a URL or hostname to a lowercase bare domain (no scheme, www, or path)."""
    if not url_or_domain:
        return ""
    raw = url_or_domain.strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    host = (urlparse(raw).hostname or "").lower().strip(".")
    return host.removeprefix("www.")


def _is_excluded_domain(domain: str) -> bool:
    if not domain or "." not in domain:
        return True
    return any(domain == excl or domain.endswith(f".{excl}") for excl in EXCLUDED_DOMAINS)


def _derive_company_name(title: str | None, domain: str) -> str:
    if title:
        cleaned = re.split(r"\s*[|\-–—:]\s*", title.strip())[0].strip()
        if 2 <= len(cleaned) <= 80:
            return cleaned
    return domain.split(".")[0].replace("-", " ").title()


class DiscoveryProvider(Protocol):
    name: str

    async def discover(
        self,
        *,
        industry: str,
        location: str,
        min_employees: int | None,
        max_employees: int | None,
        target_count: int,
    ) -> list[DiscoveredProspect]: ...


class ApolloDiscoveryProvider:
    """Discovers B2B companies via Apollo's organization search endpoint."""

    name = "apollo"
    SEARCH_URL = "https://api.apollo.io/api/v1/mixed_companies/search"

    async def discover(
        self,
        *,
        industry: str,
        location: str,
        min_employees: int | None,
        max_employees: int | None,
        target_count: int,
    ) -> list[DiscoveredProspect]:
        settings = get_settings()
        if not settings.apollo_api_key:
            logger.warning("apollo_discovery_skipped_missing_key")
            return []

        per_page = min(max(1, target_count), 100)
        body: dict = {
            "q_organization_keyword_tags": [industry],
            "organization_locations": [location],
            "per_page": per_page,
            "page": 1,
        }
        if min_employees is not None or max_employees is not None:
            low = min_employees or 1
            high = max_employees or 10000
            body["organization_num_employees_ranges"] = [f"{low},{high}"]

        headers = {
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
            "x-api-key": settings.apollo_api_key,
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(self.SEARCH_URL, json=body, headers=headers)
                res.raise_for_status()
                data = res.json()
        except (httpx.HTTPError, ValueError) as e:
            logger.exception("apollo_discovery_failed", error=str(e))
            return []

        results: list[DiscoveredProspect] = []
        for org in data.get("organizations", []):
            website = org.get("website_url") or org.get("primary_domain")
            domain = normalize_domain(website)
            if not domain:
                continue
            full_url = (
                website
                if isinstance(website, str) and website.startswith("http")
                else f"https://{domain}"
            )
            results.append(
                DiscoveredProspect(
                    company_name=org.get("name") or _derive_company_name(None, domain),
                    domain=domain,
                    website=full_url,
                    industry=org.get("industry") or industry,
                    location=org.get("country") or org.get("city") or location,
                    employee_count=org.get("estimated_num_employees"),
                    linkedin_url=org.get("linkedin_url"),
                    source_type="apollo",
                    source_url=self.SEARCH_URL,
                    raw_snippet=org.get("short_description"),
                    enrichment_data={
                        "apollo_id": org.get("id"),
                        "founded_year": org.get("founded_year"),
                    },
                )
            )
        return results[:target_count]


class DuckDuckGoDiscoveryProvider:
    """Zero-cost open-web company discovery fallback using DuckDuckGo search."""

    name = "duckduckgo"

    async def discover(
        self,
        *,
        industry: str,
        location: str,
        min_employees: int | None,
        max_employees: int | None,
        target_count: int,
    ) -> list[DiscoveredProspect]:
        query = f"{industry} companies in {location} official website"
        max_results = min(max(target_count * 2, 10), 50)
        raw_results = await search_via_duckduckgo(query, max_results=max_results)

        seen_domains: set[str] = set()
        prospects: list[DiscoveredProspect] = []
        for item in raw_results:
            url = item.get("url")
            domain = normalize_domain(url)
            if not domain or domain in seen_domains or _is_excluded_domain(domain):
                continue
            seen_domains.add(domain)

            snippet = str(item.get("content") or "")
            emails = _EMAIL_RE.findall(snippet)
            prospects.append(
                DiscoveredProspect(
                    company_name=_derive_company_name(item.get("title"), domain),
                    domain=domain,
                    website=f"https://{domain}",
                    industry=industry,
                    location=location,
                    source_type="duckduckgo",
                    source_url=url,
                    raw_snippet=snippet or None,
                    enrichment_data={
                        "extracted_emails": emails[:3],
                        "search_query": query,
                    },
                )
            )
            if len(prospects) >= target_count:
                break

        return prospects


def select_default_provider() -> DiscoveryProvider:
    settings = get_settings()
    if settings.apollo_api_key:
        return ApolloDiscoveryProvider()
    return DuckDuckGoDiscoveryProvider()


async def discover_and_store_prospects(
    db: AsyncSession,
    campaign: Campaign,
    icp: ICPProfile | None = None,
    provider: DiscoveryProvider | None = None,
) -> dict:
    """Discovers, deduplicates, scores, and persists prospects for a campaign."""
    active_provider = provider or select_default_provider()
    candidates = await active_provider.discover(
        industry=campaign.industry,
        location=campaign.location,
        min_employees=icp.min_employees if icp else campaign.min_employees,
        max_employees=icp.max_employees if icp else campaign.max_employees,
        target_count=campaign.target_count,
    )

    existing_rows = await db.execute(
        select(Prospect.domain).where(Prospect.campaign_id == campaign.id)
    )
    existing_domains = {d for (d,) in existing_rows.all()}

    target_industries = (
        list(icp.target_industries)
        if icp and icp.target_industries
        else [campaign.industry]
    )
    target_locations = (
        list(icp.target_locations)
        if icp and icp.target_locations
        else [campaign.location]
    )
    min_emp = icp.min_employees if icp and icp.min_employees is not None else campaign.min_employees
    max_emp = icp.max_employees if icp and icp.max_employees is not None else campaign.max_employees
    intent_keywords = list(icp.intent_keywords) if icp and icp.intent_keywords else None
    disqualifiers = list(icp.disqualifiers) if icp and icp.disqualifiers else None

    created = 0
    duplicates_skipped = 0
    counts = {"hot": 0, "warm": 0, "cold": 0}

    for candidate in candidates:
        domain = normalize_domain(candidate.domain or candidate.website)
        if not domain or domain in existing_domains:
            duplicates_skipped += 1
            continue
        existing_domains.add(domain)

        primary_contact = candidate.contacts[0] if candidate.contacts else None
        primary_email = primary_contact.email if primary_contact else None
        email_verified = (
            primary_contact.email_verification_status == "verified"
            if primary_contact
            else False
        )

        qual = calculate_lead_score(
            website=candidate.website or f"https://{domain}",
            industry=candidate.industry,
            location=candidate.location,
            employee_count=candidate.employee_count,
            contact_email=primary_email,
            email_verified=email_verified,
            evidence_text=" ".join(
                filter(None, [candidate.company_name, candidate.industry, candidate.raw_snippet])
            ),
            target_industries=target_industries,
            target_locations=target_locations,
            min_employees=min_emp,
            max_employees=max_emp,
            intent_keywords=intent_keywords,
            disqualifiers=disqualifiers,
        )

        prospect = Prospect(
            campaign_id=campaign.id,
            company_name=candidate.company_name,
            domain=domain,
            website=candidate.website or f"https://{domain}",
            industry=candidate.industry,
            location=candidate.location,
            employee_count=candidate.employee_count,
            linkedin_url=candidate.linkedin_url,
            status="qualified",
            score_points=qual.score_points,
            score_label=qual.score_label,
            score_breakdown=qual.breakdown.model_dump(),
            score_reasoning=qual.reasoning,
            research_summary={
                "source_type": candidate.source_type,
                "source_url": candidate.source_url,
                "snippet": candidate.raw_snippet,
            },
        )
        db.add(prospect)
        await db.flush()

        db.add(
            LeadSource(
                prospect_id=prospect.id,
                source_type=candidate.source_type,
                source_url=candidate.source_url,
                raw_snippet=candidate.raw_snippet,
            )
        )
        if candidate.enrichment_data:
            db.add(
                Enrichment(
                    prospect_id=prospect.id,
                    provider=active_provider.name,
                    data=candidate.enrichment_data,
                )
            )

        seen_emails: set[str] = set()
        for c in candidate.contacts:
            norm_email = c.email.strip().lower() if c.email else None
            if norm_email and norm_email in seen_emails:
                continue
            if norm_email:
                seen_emails.add(norm_email)
            db.add(
                Contact(
                    prospect_id=prospect.id,
                    full_name=c.full_name,
                    job_title=c.job_title,
                    email=norm_email,
                    phone=c.phone,
                    linkedin_url=c.linkedin_url,
                    email_verification_status=c.email_verification_status,
                )
            )

        created += 1
        counts[qual.score_label] += 1

    summary = {
        "provider": active_provider.name,
        "discovered": len(candidates),
        "created": created,
        "duplicates_skipped": duplicates_skipped,
        "qualified_hot": counts["hot"],
        "qualified_warm": counts["warm"],
        "qualified_cold": counts["cold"],
    }

    db.add(
        AuditEvent(
            owner_sub=campaign.owner_sub,
            entity_type="campaign",
            entity_id=str(campaign.id),
            action="prospect_discovery",
            status="completed",
            details=summary,
        )
    )
    await db.commit()
    logger.info("campaign_discovery_completed", campaign_id=str(campaign.id), **summary)
    return summary
