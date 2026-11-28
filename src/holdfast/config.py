import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"{DOMAIN_LABEL}(?:\.{DOMAIN_LABEL})+", re.ASCII)


class SafetyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    send_mode: Literal["allowlist", "draft"] = "allowlist"
    send_allowlist: tuple[str, ...] = ("example.test",)
    max_days_ahead: int = Field(default=180, ge=1, le=3650)
    max_steps_per_email: int = Field(default=15, ge=0)
    max_llm_calls_per_run: int = Field(default=40, ge=0)
    max_run_cost_usd: Decimal = Field(default=Decimal("0.05"), ge=0)
    input_usd_per_million: Decimal = Field(default=Decimal("0.30"), ge=0)
    output_usd_per_million: Decimal = Field(default=Decimal("2.50"), ge=0)
    tool_timeout_s: float = Field(default=4, gt=0)
    llm_timeout_s: float = Field(default=30, gt=0)
    max_retries: int = Field(default=2, ge=0, le=2)

    @field_validator("send_allowlist", mode="before")
    @classmethod
    def domains(cls, values):
        if isinstance(values, str):
            values = values.split(",")
        domains = tuple(value.strip().lower() for value in values)
        if any(len(domain) > 253 or not DOMAIN.fullmatch(domain) for domain in domains):
            raise ValueError("Invalid allowlist domain")
        return domains

    @classmethod
    def load(cls, path: Path = Path(".env")):
        names = {field.upper(): field for field in cls.model_fields}
        values = environment(names, path)
        return cls.model_validate({names[key]: value for key, value in values.items()})


def environment(names, path=Path(".env")):
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.strip().partition("=")
            if separator and key in names and value.strip():
                values[key] = value.strip().strip("\"'")
    for key in names:
        if value := os.environ.get(key):
            values[key] = value
    return values
