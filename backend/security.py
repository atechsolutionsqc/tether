import os
import re
import hashlib
from datetime import datetime, timedelta
from typing import Optional
import bcrypt
from jose import jwt, JWTError
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from db.database import get_db

SECRET_KEY = os.environ.get("SECRET_KEY", "")
if not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY environment variable is not set. "
        "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
    )
if SECRET_KEY in ("please-change-this-to-a-long-random-string", "replace-with-a-long-random-string",
                  "your-long-random-string"):
    raise RuntimeError(
        "SECRET_KEY is still the public example value, so anyone could sign in as any user. "
        "Generate your own with: python -c \"import secrets; print(secrets.token_hex(32))\""
    )
ALGORITHM          = "HS256"
TOKEN_EXPIRE_HOURS = 24 * 7
BASE_DOMAIN        = os.environ.get("BASE_DOMAIN", "localhost")
DEPLOYMENT_MODE    = os.environ.get("DEPLOYMENT_MODE", "selfhosted").lower()
# A session ends when the password changes. Can be switched off, but is on by default.
ENFORCE_TOKEN_PFP  = os.environ.get("ENFORCE_TOKEN_PFP", "true").lower() == "true"

# Permissions that reach over all clients. Only MSP staff can ever have them,
# whatever role or per-user permission is stored.
MSP_PERMISSIONS = {"tenants.manage", "tenants.promote", "msp.dashboard", "msp.impersonate"}

# Hidden accounts for "Preview as client" (admin_router). They can never sign in.
PREVIEW_EMAIL_PREFIX = "__preview@"


def app_url() -> str:
    """Address of this installation, for links in e-mails and invites.

    Never taken from the request: the Host header is chosen by the visitor."""
    url = os.environ.get("APP_URL", "").strip().rstrip("/")
    if url:
        return url
    if BASE_DOMAIN.split(":")[0] in ("", "localhost", "127.0.0.1"):
        return "http://localhost:8000"
    return f"https://{BASE_DOMAIN}"


def normalise_email(email: str) -> str:
    return (email or "").strip().lower()


def find_user_by_email(db: Session, email: str):
    """Exact match first (older accounts can have capitals), then without looking at capitals."""
    from sqlalchemy import func
    from models.models import User
    email = (email or "").strip()
    return (db.query(User).filter(User.email == email).first()
            or db.query(User).filter(func.lower(User.email) == email.lower()).order_by(User.id).first())

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/auth/login")


# ── Password helpers ──────────────────────────────────────────────────────────

def validate_password_strength(password: str) -> None:
    """Raise ValueError if the password does not meet complexity requirements."""
    min_length = 12 if DEPLOYMENT_MODE == "saas" else 8
    if len(password) < min_length:
        raise ValueError(f"Password must be at least {min_length} characters")
    if DEPLOYMENT_MODE == "saas":
        if not re.search(r"[A-Z]", password):
            raise ValueError("Password must contain at least one uppercase letter")
        if not re.search(r"[a-z]", password):
            raise ValueError("Password must contain at least one lowercase letter")
        if not re.search(r"[0-9]", password):
            raise ValueError("Password must contain at least one number")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8")[:72], bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8")[:72], hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False


# ── JWT ───────────────────────────────────────────────────────────────────────

def _pw_fingerprint(password_hash: str) -> str:
    """Short fingerprint of the stored hash — embedded in JWT to detect password changes."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


def create_token(user_id: int, tenant_id: Optional[int], is_msp_staff: bool,
                 password_hash: str = "") -> str:
    expire = datetime.utcnow() + timedelta(hours=TOKEN_EXPIRE_HOURS)
    return jwt.encode({
        "sub": str(user_id),
        "tid": tenant_id,
        "msp": is_msp_staff,
        "pfp": _pw_fingerprint(password_hash),
        "exp": expire,
    }, SECRET_KEY, algorithm=ALGORITHM)


def create_totp_challenge_token(user_id: int) -> str:
    """Short-lived token issued when TOTP is required. Not a full session — only redeemable at /auth/totp/authenticate."""
    expire = datetime.utcnow() + timedelta(minutes=5)
    return jwt.encode({
        "sub":  str(user_id),
        "totp": True,   # marks this as a challenge token, not a session
        "exp":  expire,
    }, SECRET_KEY, algorithm=ALGORITHM)


def decode_totp_challenge_token(token: str) -> int:
    """Returns user_id or raises 401."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired TOTP challenge")
    if not payload.get("totp"):
        raise HTTPException(status_code=401, detail="Invalid TOTP challenge token")
    return int(payload["sub"])


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Could not validate credentials",
                            headers={"WWW-Authenticate": "Bearer"})


# ── Tenant resolution from request host ──────────────────────────────────────

def resolve_tenant_slug(request: Request) -> Optional[str]:
    """
    Extract tenant slug from subdomain.
    acme.yourdomain.com  → "acme"
    acme.localhost      → "acme"
    localhost           → None  (MSP root)
    192.168.1.20        → None  (opened by IP address: there are no subdomains)
    """
    host = request.headers.get("host", "").split(":")[0]  # strip port
    base = BASE_DOMAIN.split(":")[0]

    if host == base or host in ("localhost", "testclient", "testserver"):
        return None
    if host.startswith("[") or re.fullmatch(r"[\d.]+", host):
        return None
    if host.endswith("." + base):
        return host[: -(len(base) + 1)]
    # Could be a custom domain — caller handles lookup
    return host  # return raw host; router will do DB lookup


# ── Current-user dependency ───────────────────────────────────────────────────

class CurrentUser:
    """Attached to request state after auth."""
    def __init__(self, user):
        self.id          = user.id
        self.email       = user.email
        self.name        = user.name
        self.tenant_id   = user.tenant_id
        self.is_msp_staff = user.is_msp_staff
        self.role_name   = user.role.name if user.role else ""
        # build effective permission set: role defaults + overrides
        granted = {rp.permission.key for rp in user.role.permissions} if user.role else set()
        for ov in user.permission_overrides:
            if ov.granted:
                granted.add(ov.permission.key)
            else:
                granted.discard(ov.permission.key)
        if not user.is_msp_staff:
            granted -= MSP_PERMISSIONS
        self._perms = granted

    def can(self, perm: str) -> bool:
        return perm in self._perms

    def require(self, perm: str):
        if not self.can(perm):
            raise HTTPException(status_code=403, detail=f"Permission required: {perm}")


def get_current_user(token: str = Depends(oauth2_scheme),
                     db: Session = Depends(get_db)) -> CurrentUser:
    from models.models import User
    payload = decode_token(token)
    if payload.get("totp"):
        # Only proves the password. The second step has not been done yet.
        raise HTTPException(status_code=401, detail="Two-factor code required")
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")
    user = db.query(User).get(int(user_id))
    if not user or not user.active:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    if ENFORCE_TOKEN_PFP:
        token_pfp = payload.get("pfp")
        if token_pfp != _pw_fingerprint(user.password_hash):
            raise HTTPException(status_code=401, detail="Session expired. Please log in again.")
    return CurrentUser(user)


def get_tenant_id(request: Request, db: Session = Depends(get_db),
                  current_user: CurrentUser = Depends(get_current_user)) -> Optional[int]:
    """
    Determine which tenant_id to scope queries to.
    - MSP staff hitting root domain → tenant_id from query param or None (all tenants)
    - MSP staff hitting a subdomain → scoped to that tenant
    - Client user → always their own tenant
    """
    from models.models import Tenant, TenantDomain

    slug = resolve_tenant_slug(request)

    if current_user.is_msp_staff:
        if slug is None:
            # MSP root — they may pass ?tenant=<slug> to scope
            t_slug = request.query_params.get("tenant")
            if t_slug:
                t = db.query(Tenant).filter(Tenant.slug == t_slug).first()
                if not t:
                    raise HTTPException(status_code=404, detail="Client not found")
                return t.id
            return None  # no scoping, sees everything
        else:
            # resolve slug or custom domain
            t = (db.query(Tenant).filter(Tenant.slug == slug).first() or
                 db.query(TenantDomain).filter(TenantDomain.domain == slug,
                                               TenantDomain.verified == True).first())
            if t is None:
                # Unknown subdomain — return an impossible id so queries return empty
                return -1
            return t.tenant_id if hasattr(t, "tenant_id") else t.id
    else:
        # client user always scoped to their own tenant
        if current_user.tenant_id is None:
            # None would mean "all clients"
            raise HTTPException(status_code=403, detail="This account is not linked to a client")
        return current_user.tenant_id
