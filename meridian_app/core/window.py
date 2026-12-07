"""Time window shared by response curves and budget optimization.

One Window resolves to both forms Meridian wants: the explicit `selected_times`
list (Analyzer.response_curves) and `start_date`/`end_date` (BudgetOptimizer),
so curves and the optimizer always describe the same weeks.

`latest_52` is the forward-plan default: the most recent 52 weeks of flighting
stand in for the next fiscal year.
"""
from typing import Literal

from pydantic import BaseModel, Field, model_validator

WindowMode = Literal["latest_52", "all", "custom"]


class Window(BaseModel):
    mode: WindowMode = "latest_52"
    start: str | None = Field(None, description="custom: first week (YYYY-MM-DD), inclusive")
    end: str | None = Field(None, description="custom: last week (YYYY-MM-DD), inclusive")

    @model_validator(mode="after")
    def _check(self):
        if self.mode == "custom" and not (self.start and self.end):
            raise ValueError("custom window needs start and end")
        if self.mode == "custom" and self.start > self.end:
            raise ValueError("window start must be <= end")
        return self

    def resolve(self, times: list[str]) -> "ResolvedWindow":
        """Clip to the model's weeks; raises ValueError if no week falls inside."""
        times = sorted(times)
        if self.mode == "all":
            sel = times
        elif self.mode == "latest_52":
            sel = times[-52:]
        else:
            sel = [t for t in times if self.start <= t <= self.end]
        if not sel:
            raise ValueError(f"window {self.start}..{self.end} contains no model weeks")
        return ResolvedWindow(mode=self.mode, start=sel[0], end=sel[-1], times=sel)

    @property
    def key(self) -> str:
        """Cache key (file name safe)."""
        return self.mode if self.mode != "custom" else f"custom_{self.start}_{self.end}"


class ResolvedWindow(BaseModel):
    mode: WindowMode
    start: str
    end: str
    times: list[str]

    @property
    def n_weeks(self) -> int:
        return len(self.times)
