"""Structured user requirements and evidence-bound judge results."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid

PositiveId = Annotated[StrictInt, Field(gt=0)]
Text = Annotated[StrictStr, Field(min_length=1)]


class InstructionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SlideCountRule(InstructionModel):
    type: Literal["slide_count"]
    exact: PositiveId | None = None
    min: PositiveId | None = None
    max: PositiveId | None = None

    @model_validator(mode="after")
    def validate_bounds(self):
        if self.exact is not None:
            if self.min is not None or self.max is not None:
                raise invalid("slide_count.exact cannot be combined with min/max")
        elif self.min is None and self.max is None:
            raise invalid("slide_count requires exact or min/max")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise invalid("slide_count.min must not exceed max")
        return self


class Requirement(InstructionModel):
    requirement_id: Text
    requirement: Text
    category: Literal["visual_quality", "style", "content", "structure", "other"]
    enforcement: Literal["hard", "soft"] | None = None
    scope_slide_ids: list[PositiveId] | None = None
    requires_source: bool = False
    rule: SlideCountRule | None = None

    @model_validator(mode="after")
    def validate_policy(self):
        if not self.requirement_id.strip() or not self.requirement.strip():
            raise invalid("Requirement ID and description must not be blank")
        if self.enforcement is None:
            self.enforcement = "soft" if self.category == "style" else "hard"
        if self.category == "visual_quality" and self.enforcement != "hard":
            raise invalid("visual_quality requirements must be hard")
        if self.scope_slide_ids is not None:
            if not self.scope_slide_ids or len(set(self.scope_slide_ids)) != len(self.scope_slide_ids):
                raise invalid("scope_slide_ids must be nonempty and unique, or null for the full deck")
        if self.rule is not None and self.scope_slide_ids is not None:
            raise invalid("slide_count rules are full-deck requirements")
        return self


def validate_requirements(values):
    if not values:
        raise invalid("requirements must be nonempty when supplied")
    requirements = [Requirement.model_validate(value) for value in values]
    ids = [item.requirement_id for item in requirements]
    if len(ids) != len(set(ids)):
        raise invalid("requirement_id values must be unique")
    return requirements


class InstructionPage(InstructionModel):
    slide_id: PositiveId
    html_path: Text
    png_path: Text | None = None


class InstructionOptions(InstructionModel):
    model: Text = "gpt-5.5"
    api: Literal["openai"] = "openai"
    workers: Annotated[StrictInt, Field(ge=1, le=16)] = 3
    request_limit: PositiveId = 4
    timeout: Annotated[float, Field(gt=0)] = 120.0
    cache_enabled: bool = True


class InstructionRequest(InstructionModel):
    schema_version: Literal["1.0"] = "1.0"
    evaluation_id: Text
    requirements: list[Requirement] = Field(min_length=1)
    pages: list[InstructionPage] = Field(min_length=1)
    output_dir: Text
    options: InstructionOptions = Field(default_factory=InstructionOptions)
    source_run: Text | None = None
    deck_slide_ids: list[PositiveId] | None = None

    @model_validator(mode="after")
    def validate_ids(self):
        validate_requirements(self.requirements)
        ids = [page.slide_id for page in self.pages]
        if len(ids) != len(set(ids)):
            raise invalid("Instruction page IDs must be unique")
        if self.deck_slide_ids is not None:
            if not self.deck_slide_ids or len(self.deck_slide_ids) != len(set(self.deck_slide_ids)):
                raise invalid("deck_slide_ids must be nonempty and unique")
            if not set(ids) <= set(self.deck_slide_ids):
                raise invalid("Input pages contain IDs outside deck_slide_ids")
        return self


class InstructionEvidence(InstructionModel):
    affected_slides: list[PositiveId] = Field(default_factory=list)
    inspected_slide_ids: list[PositiveId]
    object_refs: list[Text] = Field(default_factory=list)
    image_slide_ids: list[PositiveId] = Field(default_factory=list)


class InstructionDecision(InstructionModel):
    requirement_id: Text
    status: Literal["passed", "failed", "incomplete"]
    reason: Text
    evidence: InstructionEvidence
    finding_type: Literal["violation", "missing_content", "uncertain"] = "violation"
    suggestion: StrictStr = ""
