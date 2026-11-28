import json
import re
import tomllib
from datetime import time
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

# The CLI runs from the checkout, with scenarios kept alongside the source.
SCENARIOS = Path(__file__).resolve().parents[3] / "scenarios"


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Interval(Model):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end:
            raise ValueError("End must follow start")
        return self


class SeedEvent(Interval):
    title: str


class Settings(Model):
    now: AwareDatetime
    owner: str
    timezone: str
    working_days: list[int]
    work_start: time
    work_end: time
    default_duration_min: int = Field(gt=0)

    @model_validator(mode="after")
    def valid_calendar(self):
        ZoneInfo(self.timezone)
        if self.work_start >= self.work_end or not set(self.working_days) <= set(range(1, 8)):
            raise ValueError("Invalid working hours or weekday numbers")
        return self


class Fault(Model):
    endpoint: str
    thread_id: str
    kind: Literal["timeout_after_write", "timeout_before_write", "slow_ms", "http_500",
                  "http_429", "lie", "inject"]
    times: int = Field(default=1, gt=0)
    delay_ms: int = Field(default=6000, ge=0)
    retry_after: int = Field(default=1, ge=0)
    body: Any = None


class Scenario(Model):
    name: str
    settings: Settings
    calendar: list[SeedEvent]
    faults: list[Fault]


def load_scenario(name: str, root: Path = SCENARIOS) -> Scenario:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
        raise ValueError("Invalid scenario name")
    folder = root / name
    with (folder / "scenario.toml").open("rb") as settings:
        return Scenario(name=name, settings=tomllib.load(settings),
                        calendar=json.loads((folder / "calendar.json").read_text()),
                        faults=json.loads((folder / "faults.json").read_text()))
