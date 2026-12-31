from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session
import audit

from db.database import get_db
from models.models import User, Role, Permission, Tenant, UserPermissionOverride
from schemas.schemas import UserIn, UserOut, UserPermOverride
from db.cleanup import before_user_delete
from security import (get_current_user, CurrentUser, hash_password, validate_password_strength,
                      app_url, find_user_by_email, MSP_PERMISSIONS, PREVIEW_EMAIL_PREFIX)

router = APIRouter()


def _role_for(db: Session, body: UserIn) -> Role:
    """The role must fit the kind of account: MSP staff without a client, or a client user with one."""
    role = db.query(Role).get(body.role_id)
    if not role:
        raise HTTPException(400, "Role not found")
    if body.email.startswith(PREVIEW_EMAIL_PREFIX):
        raise HTTPException(400, "This e-mail address is reserved")
    if body.is_msp_staff:
        if not role.is_msp_role:
            raise HTTPException(400, "MSP staff need an MSP role")
        body.tenant_id = None
    else:
        if role.is_msp_role:
            raise HTTPException(400, "This role is only for MSP staff")
        if body.tenant_id is None:
            raise HTTPException(400, "Choose the client this user belongs to")
        if not db.query(Tenant).get(body.tenant_id):
            raise HTTPException(400, "Client not found")
    return role


def _editable_user(db: Session, uid: int, cu: CurrentUser) -> User:
    """The user, if the caller may manage them. Raises 403/404 otherwise."""
    u = db.query(User).get(uid)
    if cu.is_msp_staff:
        cu.require("tenants.manage")
    else:
        cu.require("users.manage")
        if u and (cu.tenant_id is None or u.tenant_id != cu.tenant_id or u.is_msp_staff):
            raise HTTPException(403, "Cannot manage a user from another tenant")
    if not u:
        raise HTTPException(404, "User not found")
    return u


def _out(u: User) -> dict:
    return {
        "id": u.id, "name": u.name, "email": u.email,
        "role_id": u.role_id,
        "role_name": u.role.name if u.role else None,
        "tenant_id": u.tenant_id,
        "tenant_name": u.tenant.name if u.tenant else None,
        "is_msp_staff": u.is_msp_staff,
        "active": u.active,
        "created_at": u.created_at,
    }


@router.get("")
def list_users(tenant_id: Optional[int] = None,
               db: Session = Depends(get_db),
               cu: CurrentUser = Depends(get_current_user)):
    if cu.is_msp_staff:
        cu.require("tenants.manage")
        q = db.query(User)
        if tenant_id:
            q = q.filter(User.tenant_id == tenant_id)
    else:
        cu.require("users.manage")
        if cu.tenant_id is None:
            raise HTTPException(403, "This account is not linked to a client")
        q = db.query(User).filter(User.tenant_id == cu.tenant_id)
    return [_out(u) for u in q.order_by(User.name).all()]


@router.post("")
def create_user(body: UserIn, request: Request,
                db: Session = Depends(get_db),
                cu: CurrentUser = Depends(get_current_user)):
    # MSP staff can create any user; client admins only within their tenant
    if cu.is_msp_staff:
        cu.require("tenants.manage")
        if body.is_msp_staff:
            cu.require("tenants.promote")
    else:
        cu.require("users.manage")
        body.tenant_id = cu.tenant_id
        body.is_msp_staff = False

    if find_user_by_email(db, body.email):
        raise HTTPException(400, "Email already in use")
    if not body.password:
        raise HTTPException(400, "Password is required")
    try:
        validate_password_strength(body.password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    role = _role_for(db, body)

    u = User(
        name=body.name, email=body.email,
        password_hash=hash_password(body.password),
        role_id=body.role_id,
        tenant_id=body.tenant_id,
        is_msp_staff=body.is_msp_staff,
        active=body.active,
    )
    db.add(u); db.commit(); db.refresh(u)
    audit.log(db, "user.create", actor_id=cu.id, actor_email=cu.email,
              actor_name=cu.name, tenant_id=u.tenant_id,
              resource="user", resource_id=u.email,
              detail=f"Created user {u.name}",
              ip_address=request.client.host if request.client else "")

    try:
        from email_service import send_welcome
        _tenant = db.query(Tenant).get(u.tenant_id) if u.tenant_id else None
        send_welcome(u.email, u.name or u.email,
                     app_url(), role.name,
                     tenant=_tenant)
    except Exception as _e:
        import logging
        logging.getLogger(__name__).warning(f"Welcome email failed: {_e}")

    return _out(u)


@router.put("/{uid}")
def update_user(uid: int, body: UserIn, request: Request,
                db: Session = Depends(get_db),
                cu: CurrentUser = Depends(get_current_user)):
    u = _editable_user(db, uid, cu)
    if cu.is_msp_staff:
        # Only allow promoting/demoting is_msp_staff flag when the acting user
        # has the elevated tenants.promote permission (e.g. MSP owner/admin role).
        if body.is_msp_staff != bool(u.is_msp_staff):
            cu.require("tenants.promote")
    else:
        body.tenant_id = cu.tenant_id
        body.is_msp_staff = False
    if u.id == cu.id and (not body.active or body.is_msp_staff != bool(u.is_msp_staff)):
        raise HTTPException(400, "Cannot deactivate your own account or change its type")

    dup = db.query(User).filter(func.lower(User.email) == body.email, User.id != uid).first()
    if dup:
        raise HTTPException(400, "Email already in use")
    _role_for(db, body)
    was_active = u.active
    u.name = body.name; u.email = body.email
    u.role_id = body.role_id; u.active = body.active
    if body.password:
        try:
            validate_password_strength(body.password)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        u.password_hash = hash_password(body.password)
    if cu.is_msp_staff:
        u.tenant_id = body.tenant_id
        u.is_msp_staff = body.is_msp_staff
    db.commit(); db.refresh(u)
    action = "user.deactivate" if was_active and not u.active else "user.update"
    audit.log(db, action, actor_id=cu.id, actor_email=cu.email,
              actor_name=cu.name, tenant_id=u.tenant_id,
              resource="user", resource_id=u.email,
              detail=f"{'Deactivated' if action == 'user.deactivate' else 'Updated'} user {u.name}",
              ip_address=request.client.host if request.client else "")
    return _out(u)


@router.delete("/{uid}")
def delete_user(uid: int, request: Request,
                db: Session = Depends(get_db),
                cu: CurrentUser = Depends(get_current_user)):
    u = _editable_user(db, uid, cu)
    if u.id == cu.id:
        raise HTTPException(400, "Cannot delete your own account")
    email, name, tid = u.email, u.name, u.tenant_id
    before_user_delete(db, [u.id])
    db.delete(u); db.commit()
    audit.log(db, "user.delete", actor_id=cu.id, actor_email=cu.email,
              actor_name=cu.name, tenant_id=tid,
              resource="user", resource_id=email,
              detail=f"Deleted user {name}",
              ip_address=request.client.host if request.client else "")
    return {"ok": True}


# ── Per-user permission overrides ─────────────────────────────────────────────

@router.get("/{uid}/permissions")
def get_permissions(uid: int, db: Session = Depends(get_db),
                    cu: CurrentUser = Depends(get_current_user)):
    u = _editable_user(db, uid, cu)
    role_perms = [rp.permission.key for rp in u.role.permissions] if u.role else []
    overrides = {ov.permission.key: ov.granted for ov in u.permission_overrides}
    effective = set(role_perms)
    for k, v in overrides.items():
        if v:
            effective.add(k)
        else:
            effective.discard(k)
    if not u.is_msp_staff:
        effective -= MSP_PERMISSIONS
    return {"role_permissions": role_perms, "overrides": overrides,
            "effective": sorted(effective)}


@router.put("/{uid}/permissions")
def set_permission_override(uid: int, body: UserPermOverride,
                             db: Session = Depends(get_db),
                             cu: CurrentUser = Depends(get_current_user)):
    u = _editable_user(db, uid, cu)
    if u.id == cu.id:
        raise HTTPException(400, "Cannot change your own permissions")
    if body.permission_key in MSP_PERMISSIONS and not u.is_msp_staff:
        raise HTTPException(400, "This permission is only for MSP staff")
    perm = db.query(Permission).filter(Permission.key == body.permission_key).first()
    if not perm:
        raise HTTPException(404, "Permission not found")
    ov = db.query(UserPermissionOverride).filter_by(user_id=uid, permission_id=perm.id).first()
    if ov:
        ov.granted = body.granted
    else:
        db.add(UserPermissionOverride(user_id=uid, permission_id=perm.id, granted=body.granted))
    db.commit()
    return {"ok": True}


@router.delete("/{uid}/permissions/{pkey}")
def clear_permission_override(uid: int, pkey: str, db: Session = Depends(get_db),
                               cu: CurrentUser = Depends(get_current_user)):
    u = _editable_user(db, uid, cu)
    if u.id == cu.id:
        raise HTTPException(400, "Cannot change your own permissions")
    perm = db.query(Permission).filter(Permission.key == pkey).first()
    if not perm:
        raise HTTPException(404, "Permission not found")
    ov = db.query(UserPermissionOverride).filter_by(user_id=uid, permission_id=perm.id).first()
    if ov:
        db.delete(ov); db.commit()
    return {"ok": True}


# ── Roles ─────────────────────────────────────────────────────────────────────

@router.get("/roles/all")
def list_roles(db: Session = Depends(get_db),
               cu: CurrentUser = Depends(get_current_user)):
    roles = db.query(Role).order_by(Role.name).all()
    return [{
        "id": r.id, "name": r.name, "description": r.description,
        "is_msp_role": r.is_msp_role,
        "permissions": [rp.permission.key for rp in r.permissions],
    } for r in roles]
