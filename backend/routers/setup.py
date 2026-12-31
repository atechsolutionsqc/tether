"""
routers/setup.py

First administrator of a new installation. As long as there is no account at all,
the app shows a setup screen; whoever fills it in becomes the administrator.

GET  /api/setup/status    → {"needs_setup": bool}
POST /api/setup/complete  → creates the account, works once
"""
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr
from sqlalchemy.orm import Session

from db.database import get_db
from models.models import MspBilling, Role, Tenant, User
from rate_limit import consume
from security import hash_password, normalise_email, validate_password_strength

router = APIRouter()


class SetupIn(BaseModel):
    name:     str
    email:    EmailStr
    password: str


def needs_setup(db: Session) -> bool:
    # Any account counts, not only administrators: an installation in use must never
    # offer this screen again. The demo makes its own accounts.
    return os.environ.get("DEPLOYMENT_MODE") != "demo" and db.query(User.id).first() is None


@router.get("/status")
def setup_status(db: Session = Depends(get_db)):
    return {"needs_setup": needs_setup(db)}


@router.post("/complete", status_code=201)
def setup_complete(body: SetupIn, request: Request, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    if not consume("setup", ip, limit=10, window_sec=60):
        raise HTTPException(429, "Too many setup attempts. Please wait a minute.")

    # Changes nothing, but locks the row (SQLite: the file) until the commit. A second
    # request at the same moment waits here and then finds the first account.
    db.query(Role).filter(Role.name == "msp_admin").update({Role.name: Role.name}, synchronize_session=False)
    if not needs_setup(db):
        raise HTTPException(409, "Setup is already complete. Please sign in.")

    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Name is required")
    try:
        validate_password_strength(body.password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    # Standalone: administrator of the one company. Otherwise: MSP administrator.
    standalone = os.environ.get("DEPLOYMENT_MODE") == "standalone"
    role = db.query(Role).filter(Role.name == ("client_admin" if standalone else "msp_admin")).one()
    db.add(User(
        tenant_id=db.query(Tenant).order_by(Tenant.id).first().id if standalone else None,
        role_id=role.id,
        name=name,
        email=normalise_email(body.email),
        password_hash=hash_password(body.password),
        is_msp_staff=not standalone,
    ))
    # Payment confirmations go to this address (there is no billing row in standalone mode)
    db.query(MspBilling).update({MspBilling.billing_email: normalise_email(body.email)}, synchronize_session=False)
    db.commit()
    return {"ok": True}
