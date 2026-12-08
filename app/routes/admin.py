from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from app.core import db_gateway as gateway
from app.core.security import require_admin

router = APIRouter(prefix="/admin", tags=["Admin"], dependencies=[Depends(require_admin)])


class AdminIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)


@router.get("/overview")
def overview():
    """Visitas + contas cadastradas para o painel (somente administradores)."""
    try:
        return {"visits": gateway.list_visits(), "users": gateway.list_users()}
    except gateway.GatewayError as e:
        raise HTTPException(status_code=e.status, detail=e.code)


@router.get("/admins")
def list_admins():
    try:
        return {"admins": gateway.list_admins()}
    except gateway.GatewayError as e:
        raise HTTPException(status_code=e.status, detail=e.code)


@router.post("/admins")
def add_admin(body: AdminIn):
    """Promove a administrador uma conta ja cadastrada (pelo e-mail)."""
    try:
        return gateway.add_admin(body.email)
    except gateway.GatewayError as e:
        raise HTTPException(status_code=e.status, detail=e.code)


@router.delete("/admins/{user_id}", status_code=204)
def remove_admin(user_id: str, user: dict = Depends(require_admin)):
    try:
        gateway.remove_admin(user_id, user["id"])
    except gateway.GatewayError as e:
        raise HTTPException(status_code=e.status, detail=e.code)
    return Response(status_code=204)
