"""Configuration for optional local PPT skills."""

from pydantic import BaseModel, ConfigDict


class PptSkillConfig(BaseModel):
    """Local skill roots and explicitly selected PPT skill folder names."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    directories: tuple[str, ...] = ()
    enabled_skills: tuple[str, ...] = ()
