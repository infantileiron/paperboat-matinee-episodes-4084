from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=150)
    password: str = Field(min_length=1, max_length=128)


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    options: dict[str, JsonValue] = Field(default_factory=dict, max_length=20)


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["approved", "returned"]
    note: str = Field(min_length=3, max_length=500)


class HandoffBatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    name: str | None = Field(default=None, min_length=1, max_length=150)
    note: str | None = Field(default=None, max_length=500)
    records: list[dict[str, JsonValue]] = Field(min_length=1, max_length=2000)


class OrderStatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Literal["pending", "in_progress", "done"]
    assignee: str | None = Field(default=None, max_length=150)
    note: str | None = Field(default=None, max_length=500)


class IssueHandoffInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    batch_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    note: str | None = Field(default=None, max_length=500)
