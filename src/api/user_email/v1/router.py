from typing import Annotated
from uuid import UUID

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Header, Response
from pydantic import BaseModel

from src.api.user_email.service import UserEmailService

router = APIRouter(tags=["internal"], route_class=DishkaRoute)


class UserEmailResponse(BaseModel):
    email: str


@router.get("/users/{user_id}/email")
async def get_user_email(
    user_id: UUID,
    response: Response,
    service: FromDishka[UserEmailService],
    authorization: Annotated[str | None, Header()] = None,
) -> UserEmailResponse:
    email = await service.get(authorization, user_id)
    response.headers["Cache-Control"] = "no-store"
    return UserEmailResponse(email=email)
