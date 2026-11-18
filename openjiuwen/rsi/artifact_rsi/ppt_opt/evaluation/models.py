"""Strict public input contracts for the three layered checks."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.schema.instruction import Requirement

SlideId = Annotated[StrictInt, Field(gt=0)]
Identifier = Annotated[StrictStr, Field(min_length=1)]


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PageInput(ReviewInput):
    slide_id: SlideId
    html_path: Identifier
    png_path: Identifier | None = None


class CheckInput(ReviewInput):
    schema_version: Literal["1.0"]
    output_dir: Identifier


class StepInput(CheckInput):
    step_id: Identifier
    edit_kind: Literal["layout", "content", "joint"]
    before: PageInput
    candidate: PageInput
    semantic_base_html_path: Identifier
    edit_contract_path: Identifier | None = None


class TurnInput(CheckInput):
    turn_id: Identifier
    target_slide_ids: list[SlideId] = Field(min_length=1)
    step_report_paths: list[Identifier] = Field(min_length=1)
    pages: list[PageInput] = Field(min_length=1)
    source_run: Identifier | None = None
    baseline_report_path: Identifier | None = None
    options: dict
    requirements: list[Requirement] | None = None
    deck_slide_ids: list[SlideId] | None = None


class SubmissionInput(CheckInput):
    submission_id: Identifier
    pages: list[PageInput] = Field(min_length=1)
    source_run: Identifier
    baseline_report_path: Identifier | None = None
    options: dict
    requirements: list[Requirement] | None = None
