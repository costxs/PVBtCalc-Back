from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core import db_gateway as gateway
from app.core.security import require_admin

router = APIRouter(prefix="/admin", tags=["Admin"], dependencies=[Depends(require_admin)])


class AdminEmail(BaseModel):
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AdminId(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)


def _guard(fn, *args):
    try:
        return fn(*args)
    except gateway.GatewayError as e:
        raise HTTPException(status_code=e.status, detail=e.code)


@router.get("/overview")
def overview():
    """Visitas + contas cadastradas para o painel (somente administradores)."""
    return _guard(lambda: {"visits": gateway.list_visits(), "users": gateway.list_users()})


@router.get("/admins")
def list_admins():
    return _guard(gateway.list_admins)


@router.post("/admins")
def add_admin(data: AdminEmail):
    """Atribui acesso de administrador a uma conta ja cadastrada."""
    return _guard(gateway.add_admin, data.email.strip())


@router.post("/admins/remove", status_code=204)
def remove_admin(data: AdminId, user: dict = Depends(require_admin)):
    """Remove o acesso de administrador (nunca o proprio)."""
    _guard(gateway.remove_admin, data.user_id, user["id"])
