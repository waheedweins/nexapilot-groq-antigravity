"""Shared Pydantic schemas for discovery, structured research, and lead qualification."""

from typing import Literal

from pydantic import BaseModel, Field


class ResearchSource(BaseModel):
    url: str | None = None
    source_type: str = "web_search"
    title: str | None = None
    snippet: str | None = None


class StructuredResearch(BaseModel):
    company_name: str | None = None
    domain: str | None = None
    website: str | None = None
    industry: str | None = None
    location: str | None = None
    employee_count: int | None = None
    linkedin_url: str | None = None
    sources: list[ResearchSource] = Field(default_factory=list)
    internal_rag_context: list[dict] = Field(default_factory=list)
    external_duckduckgo_snippets: list[dict] = Field(default_factory=list)
    external_web_snippets: list[dict] = Field(default_factory=list)


class ScoreBreakdown(BaseModel):
    target_industry: int = Field(ge=0, le=25, default=0)
    company_size: int = Field(ge=0, le=20, default=0)
    valid_website: int = Field(ge=0, le=10, default=0)
    relevant_location: int = Field(ge=0, le=15, default=0)
    verified_business_contact: int = Field(ge=0, le=15, default=0)
    buying_intent: int = Field(ge=0, le=15, default=0)

    @property
    def total(self) -> int:
        return (
            self.target_industry
            + self.company_size
            + self.valid_website
            + self.relevant_location
            + self.verified_business_contact
            + self.buying_intent
        )


class QualificationResult(BaseModel):
    score_points: int = Field(ge=0, le=100)
    score_label: Literal["hot", "warm", "cold"]
    breakdown: ScoreBreakdown
    reasoning: str


class DiscoveredContact(BaseModel):
    full_name: str | None = None
    job_title: str | None = None
    email: str | None = None
    phone: str | None = None
    linkedin_url: str | None = None
    email_verification_status: Literal["verified", "unverified", "invalid"] = "unverified"


class DiscoveredProspect(BaseModel):
    company_name: str
    domain: str
    website: str | None = None
    industry: str | None = None
    location: str | None = None
    employee_count: int | None = None
    linkedin_url: str | None = None
    source_type: str = "duckduckgo"
    source_url: str | None = None
    raw_snippet: str | None = None
    contacts: list[DiscoveredContact] = Field(default_factory=list)
    enrichment_data: dict = Field(default_factory=dict)
