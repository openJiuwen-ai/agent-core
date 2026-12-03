"""Strict input contracts for edit step checks."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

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
