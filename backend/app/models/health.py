from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: Literal["ok"]
    gmail_connected: bool
    last_optout_check_at: str | None
