from fastapi import APIRouter

from app.models.health import HealthResponse

router = APIRouter()


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    # Gmail connection and the opt-out check arrive in ticket B8.
    return HealthResponse(status="ok", gmail_connected=False, last_optout_check_at=None)
