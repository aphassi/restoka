"""Pydantic contract shared by the model transport and business verifier."""
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class FinalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["act", "clarify", "escalate", "refuse"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    facts: dict[str, Any] = Field(default_factory=dict)
    process_status: Literal["active", "waiting", "completed", "error"] = "completed"

    @classmethod
    def response_format(cls) -> dict[str, Any]:
        return {"type": "json_schema", "json_schema": {
            "name": cls.__name__, "schema": cls.model_json_schema(), "strict": False,
        }}
