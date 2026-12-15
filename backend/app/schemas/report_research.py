"""Bounded source planning, extractive facts and grounded report composition."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config=ConfigDict(extra='forbid')


class SourceRequest(StrictModel):
    source: Literal['file','knowledge','database','legal']
    question: str = Field(min_length=1,max_length=3000)
    purpose: str = Field(min_length=1,max_length=500)
    exhaustive: bool = False
    required: bool = True
    partition_types: list[Literal["Common","Group","Personal"]] = Field(default_factory=list,max_length=3)
    own_personal: bool = False


class ResearchPlan(StrictModel):
    subject: str = Field(min_length=1,max_length=500)
    period: str = Field(default='',max_length=100)
    scope: str = Field(default='',max_length=500)
    assumptions: list[str] = Field(default_factory=list,max_length=10)
    clarification: str = Field(default='',max_length=2000)
    requests: list[SourceRequest] = Field(default_factory=list,max_length=6)


class ExtractedFact(StrictModel):
    evidence_id: str
    label: str = Field(min_length=1,max_length=150)
    value: str = Field(min_length=1,max_length=50,pattern=r'^-?\d+(?:\.\d+)?$')
    raw_value: str = Field(min_length=1,max_length=60)
    unit: str = Field(min_length=1,max_length=100)
    entity: str = Field(min_length=1,max_length=200)
    period: str = Field(min_length=1,max_length=100)
    quote: str = Field(min_length=1,max_length=1500)


class Extraction(StrictModel):
    facts: list[ExtractedFact] = Field(default_factory=list,max_length=100)


class Calculation(StrictModel):
    id: str = Field(pattern=r'^c[1-9][0-9]*$')
    label: str = Field(min_length=1,max_length=150)
    operation: Literal['sum','difference','ratio','percentage']
    operands: list[str] = Field(min_length=2,max_length=30)


class Claim(StrictModel):
    text: str = Field(default='',max_length=2500)
    quote_unit_id: str = Field(default='',max_length=100)

    @model_validator(mode='after')
    def content_required(self):
        if not self.text.strip() and not self.quote_unit_id:
            raise ValueError('Nhận định cần nội dung hoặc mã đoạn trích')
        if self.quote_unit_id and self.mode != 'quote':
            raise ValueError('Mã đoạn trích chỉ dành cho trích nguyên văn')
        return self
    evidence_ids: list[str] = Field(min_length=1,max_length=10)
    mode: Literal['quote','summary'] = 'summary'


class ResearchSection(StrictModel):
    title: str = Field(min_length=1,max_length=250)
    claims: list[Claim] = Field(default_factory=list,max_length=12)
    fact_ids: list[str] = Field(default_factory=list,max_length=30)
    calculation_ids: list[str] = Field(default_factory=list,max_length=10)


class ResearchDraft(StrictModel):
    title: str = Field(min_length=1,max_length=250)
    sections: list[ResearchSection] = Field(min_length=1,max_length=12)
    calculations: list[Calculation] = Field(default_factory=list,max_length=15)


class RejectedClaim(StrictModel):
    section_index: int = Field(ge=0)
    claim_index: int = Field(ge=0)


class EvidenceReview(StrictModel):
    rejected_claims: list[RejectedClaim] = Field(default_factory=list,max_length=30)
    supported: bool
    sufficient: bool
    issues: list[str] = Field(default_factory=list,max_length=15)
    conflicts: list[str] = Field(default_factory=list,max_length=15)
    numeric_conflicts: list[list[str]] = Field(default_factory=list,max_length=15)
    missing: list[str] = Field(default_factory=list,max_length=10)
