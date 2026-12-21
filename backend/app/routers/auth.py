"""
Authentication Router - JWT with RBAC

PATTERN: Secure authentication with role-based access control
SKILLS: @api-design-principles, @secrets-management, @backend-dev-guidelines
FASE 1.2: Audit logging integration
"""

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func

from ..auth.jwt import (
    create_access_token,
    create_refresh_token,
    get_current_user,
    revoke_token,
    verify_refresh_token,
)
from ..auth.models import (
    ChangePasswordRequest,
    LoginRequest,
    RefreshTokenRequest,
    Token,
    User,
    UserCreate,
)
from ..auth.password import hash_password, verify_password
from ..auth.rbac import UserRole, require_admin
from ..config import settings
from ..db.database import get_db_context
from ..db.user_models import User as DBUser
from ..db.user_models import UserSession as DBUserSession
from ..middleware.rate_limit import limiter
from ..utils.audit_logger import AuditEventType, audit_logger
from ..utils.client_ip import get_client_ip

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v2/auth",
    tags=["authentication"],
)


INVALID_CREDENTIALS_DETAIL = (
    "Incorrect email or password. Repeated failures temporarily lock the account."
)

# Hash bcrypt válido de uma senha aleatória descartada: só serve para gastar o
# mesmo tempo de verificação quando o usuário não existe ou está bloqueado.
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


def _burn_password_check(password: str) -> None:
    """Executa uma verificação bcrypt descartável (equaliza o tempo de resposta)."""
    try:
        verify_password(password, _DUMMY_PASSWORD_HASH)
    except Exception:
        pass


def _password_matches(user: DBUser, password: str) -> bool:
    """verify_password que nunca propaga erro do backend de hash como HTTP 500."""
    try:
        return bool(user.verify_password(password))
    except Exception:
        return False


def _header_value(request: Request, name: str, max_length: int) -> Optional[str]:
    """Cabeçalho aparado ao tamanho da coluna (valor longo derrubava o INSERT)."""
    value = request.headers.get(name)
    return value[:max_length] if value else None


def _refresh_expiry() -> datetime:
    return datetime.utcnow() + timedelta(days=settings.jwt_refresh_expire_days)


def _access_ttl_seconds() -> int:
    return int(settings.jwt_expire_minutes) * 60


# ============================================================================
# AUTHENTICATION ENDPOINTS
# ============================================================================


@router.post("/register", response_model=User, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/hour")  # Strict rate limit for registration
async def register_user(
    request: Request,
    user_data: UserCreate,
    current_user: str = Depends(require_admin),  # Only admins can create users
):
    """
    Register new user (Admin only)

    RBAC: Requires ADMIN role

    **Features:**
    - Email uniqueness validation
    - Password hashing with bcrypt
    - Role assignment
    - Audit logging

    **Rate limit:** 5 requests per hour per IP
    """
    with get_db_context() as db:
        # Check if email already exists
        existing_user = db.query(DBUser).filter(DBUser.email == user_data.email).first()
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered",
            )

        # Create new user
        new_user = DBUser(
            email=user_data.email,
            password_hash=DBUser.hash_password(user_data.password),
            full_name=user_data.full_name,
            role=user_data.role,
            is_active=user_data.is_active,
        )

        db.add(new_user)
        db.commit()
        db.refresh(new_user)

        logger.info(f"New user registered: {new_user.email} (role: {new_user.role})")

        return User(
            id=str(new_user.id),
            email=new_user.email,
            full_name=new_user.full_name,
            is_active=new_user.is_active,
            is_superuser=new_user.role == UserRole.ADMIN,
            role=new_user.role,
            created_at=new_user.created_at,
        )


@router.post("/login", response_model=Token)
@limiter.limit("10/minute")  # Prevent brute force
async def login(request: Request, credentials: LoginRequest):
    """
    User login with JWT tokens

    **Features:**
    - Email/password authentication
    - Account lockout after 5 failed attempts (30 min)
    - JWT access token (30 min expiry)
    - JWT refresh token (7 days expiry)
    - Audit logging

    **Rate limit:** 10 requests per minute per IP

    **Returns:**
    - access_token: Short-lived token for API requests
    - refresh_token: Long-lived token for renewing access
    """
    client_ip = get_client_ip(request)
    email = credentials.email.strip()
    # Mesma resposta para e-mail inexistente, senha errada e conta bloqueada:
    # antes a conta bloqueada respondia 403 ANTES de checar a senha, e seis
    # requisições bastavam para saber se um e-mail existia.
    invalid_credentials = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=INVALID_CREDENTIALS_DETAIL,
    )

    with get_db_context() as db:
        # Find user by email (sem diferenciar maiúsculas/minúsculas)
        user = (
            db.query(DBUser)
            .filter(
                func.lower(DBUser.email) == email.lower(),
                DBUser.is_deleted.isnot(True),
            )
            .first()
        )

        if not user:
            # Trabalho de bcrypt equivalente ao de um usuário real: sem isso o
            # tempo de resposta revela quais e-mails existem.
            _burn_password_check(credentials.password)
            audit_logger.auth_login_failed(
                username=email,
                client_ip=client_ip,
                reason="user_not_found",
                user_agent=request.headers.get("user-agent"),
                request_id=getattr(request.state, "request_id", None),
            )
            raise invalid_credentials

        # Conta bloqueada: não testa a senha (um 401/403 diferente serviria de
        # oráculo de senha durante o bloqueio) e responde como credencial inválida.
        if user.is_locked():
            _burn_password_check(credentials.password)
            audit_logger.auth_login_failed(
                username=email,
                client_ip=client_ip,
                reason="account_locked",
                user_agent=request.headers.get("user-agent"),
                request_id=getattr(request.state, "request_id", None),
            )
            raise invalid_credentials

        # Verify password
        if not _password_matches(user, credentials.password):
            user.record_failed_login()
            db.commit()

            # FASE 1.2: Log wrong password attempt
            audit_logger.auth_login_failed(
                username=email,
                client_ip=client_ip,
                reason="invalid_password",
                user_agent=request.headers.get("user-agent"),
                request_id=getattr(request.state, "request_id", None),
                failed_attempts=user.failed_login_attempts,
            )

            logger.warning("Failed login attempt (user_id=%s)", user.id)

            raise invalid_credentials

        # Check if user is active
        if not user.is_active:
            # FASE 1.2: Log disabled account access attempt
            audit_logger.auth_login_failed(
                username=email,
                client_ip=client_ip,
                reason="account_disabled",
                user_agent=request.headers.get("user-agent"),
                request_id=getattr(request.state, "request_id", None),
            )

            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User account is disabled",
            )

        # Successful login
        user.record_successful_login()
        db.commit()

        # SECURITY FIX: Create tokens with device tracking
        device_id = _header_value(request, "X-Device-ID", 255)
        access_token, access_jti = create_access_token(
            data={"sub": str(user.id), "role": user.role.value}, device_id=device_id
        )
        refresh_token_str, refresh_jti = create_refresh_token(
            data={"sub": str(user.id)}, device_id=device_id
        )

        # Store refresh token session in database (user_sessions)
        refresh_session = DBUserSession(
            user_id=user.id,
            jti=refresh_jti,
            expires_at=_refresh_expiry(),
            user_agent=_header_value(request, "user-agent", 500),
            ip_address=client_ip,
            device_info=device_id,
        )

        db.add(refresh_session)
        db.commit()

        # FASE 1.2: Log successful login
        audit_logger.auth_login_success(
            user_id=str(user.id),
            username=user.email,
            client_ip=client_ip,
            user_agent=request.headers.get("user-agent"),
            request_id=getattr(request.state, "request_id", None),
            role=user.role.value,
        )

        # FASE 1.2: Log token creation
        audit_logger.token_created(
            user_id=str(user.id),
            token_type="access",
            jti=access_jti,
            client_ip=client_ip,
            request_id=getattr(request.state, "request_id", None),
        )

        logger.info("User logged in (user_id=%s, role=%s)", user.id, user.role.value)

        return Token(
            access_token=access_token,
            refresh_token=refresh_token_str,
            token_type="bearer",
            expires_in=_access_ttl_seconds(),
        )


@router.post("/refresh", response_model=Token)
@limiter.limit("20/hour")
async def refresh_token(request: Request, refresh_request: RefreshTokenRequest):
    """
    Refresh access token using refresh token

    **Features:**
    - Token rotation (new refresh token issued)
    - Revocation support
    - Expiry validation

    **Rate limit:** 20 requests per hour per IP

    SECURITY FIX: Agora usa verify_refresh_token (função separada)
    """
    try:
        # SECURITY FIX: Usar função específica para refresh tokens
        payload = verify_refresh_token(refresh_request.refresh_token)

        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload",
            )

        with get_db_context() as db:
            # Verify refresh token session in database (by JTI)
            refresh_jti = payload.get("jti")
            if not refresh_jti:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid refresh token (missing jti)",
                )

            stored_session = (
                db.query(DBUserSession)
                .filter(DBUserSession.jti == str(refresh_jti))
                .filter(DBUserSession.user_id == user_id)
                # Lock de linha: duas renovações paralelas do MESMO refresh
                # token não podem ambas rotacionar (duas famílias de tokens).
                .with_for_update()
                .first()
            )

            if (
                not stored_session
                or (not stored_session.is_active)
                or stored_session.is_expired()
            ):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired refresh token",
                )

            # Get user
            user = db.query(DBUser).filter(DBUser.id == user_id).first()
            if not user or not user.is_active:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User not found or inactive",
                )

            # Revoke old refresh session (token rotation)
            stored_session.revoke(reason="token_rotation")

            # SECURITY FIX: Create new tokens with device tracking
            device_id = _header_value(request, "X-Device-ID", 255)
            access_token, access_jti = create_access_token(
                data={"sub": str(user.id), "role": user.role.value}, device_id=device_id
            )
            new_refresh_token, refresh_jti = create_refresh_token(
                data={"sub": str(user.id)}, device_id=device_id
            )

            # Store new refresh session
            new_refresh_session = DBUserSession(
                user_id=user.id,
                jti=refresh_jti,
                expires_at=_refresh_expiry(),
                user_agent=_header_value(request, "user-agent", 500),
                ip_address=get_client_ip(request),
                device_info=device_id,
            )

            db.add(new_refresh_session)
            db.commit()

            logger.info("Token refreshed (user_id=%s)", user.id)

            return Token(
                access_token=access_token,
                refresh_token=new_refresh_token,
                token_type="bearer",
                expires_in=_access_ttl_seconds(),
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Token refresh failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token refresh failed",
        )


@router.post("/logout")
@limiter.limit("30/minute")
async def logout(
    request: Request,
    refresh_request: RefreshTokenRequest,
    current_user: str = Depends(get_current_user),
):
    """
    Logout user and revoke refresh token

    **Features:**
    - Revokes refresh token
    - Prevents token reuse

    **Rate limit:** 30 requests per minute
    """
    with get_db_context() as db:
        # Decode refresh token to find its jti and revoke the session in DB.
        payload = verify_refresh_token(refresh_request.refresh_token)
        refresh_jti = payload.get("jti")
        if refresh_jti:
            stored_session = (
                db.query(DBUserSession)
                .filter(DBUserSession.jti == str(refresh_jti))
                .filter(DBUserSession.user_id == current_user)
                .first()
            )
            if stored_session:
                stored_session.revoke(reason="logout")
                db.commit()

        # Best-effort: revoke access token via Redis blacklist (if enabled and token provided)
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            from ..auth.jwt import verify_token  # local import to avoid cycles

            access_token = auth_header.split(" ", 1)[1].strip()
            try:
                access_payload = verify_token(
                    access_token, expected_type="access", check_revocation=False
                )
                access_jti = access_payload.get("jti")
                access_exp = access_payload.get("exp")
                if access_jti and access_exp:
                    await revoke_token(
                        jti=str(access_jti),
                        exp=datetime.utcfromtimestamp(int(access_exp)),
                    )
            except Exception:
                # Ignore failures (logout should still succeed)
                pass

        # FASE 1.2: Log logout
        audit_logger.auth_logout(
            user_id=current_user,
            username="",  # Not available in this context
            client_ip=request.client.host if request.client else "unknown",
            request_id=getattr(request.state, "request_id", None),
        )

        logger.info(f"User logged out: {current_user}")

        return {"message": "Successfully logged out"}


@router.get("/me", response_model=User)
async def get_current_user_profile(current_user: str = Depends(get_current_user)):
    """
    Get current authenticated user profile

    **Authentication:** Required
    """
    with get_db_context() as db:
        user = db.query(DBUser).filter(DBUser.id == current_user).first()

        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )

        return User(
            id=str(user.id),
            email=user.email,
            full_name=user.full_name,
            is_active=user.is_active,
            is_superuser=user.role == UserRole.ADMIN,
            role=user.role,
            created_at=user.created_at,
            updated_at=user.updated_at,
        )


@router.post("/change-password")
@limiter.limit("5/hour")
async def change_password(
    request: Request,
    password_data: ChangePasswordRequest,
    current_user: str = Depends(get_current_user),
) -> dict[str, str]:
    """Rotate the authenticated user's password and revoke refresh sessions."""
    with get_db_context() as db:
        user = db.query(DBUser).filter(DBUser.id == current_user).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if not user.verify_password(password_data.current_password):
            raise HTTPException(status_code=400, detail="Current password is invalid")
        if user.verify_password(password_data.new_password):
            raise HTTPException(
                status_code=400, detail="New password must differ from current password"
            )

        auth_header = request.headers.get("Authorization", "")
        if not auth_header.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Invalid access token")

        from ..auth.jwt import verify_token

        token_payload = verify_token(
            auth_header.split(" ", 1)[1].strip(),
            expected_type="access",
            check_revocation=False,
        )
        token_jti = token_payload.get("jti")
        token_exp = token_payload.get("exp")
        if not token_jti or not token_exp:
            raise HTTPException(status_code=401, detail="Invalid access token")

        try:
            revoked = await revoke_token(
                str(token_jti),
                datetime.fromtimestamp(int(token_exp), tz=timezone.utc),
            )
        except Exception as exc:
            logger.error(
                "Could not revoke access token during password change: %s", exc
            )
            raise HTTPException(
                status_code=503, detail="Token revocation unavailable"
            ) from exc
        if not revoked:
            raise HTTPException(status_code=503, detail="Token revocation unavailable")

        user.password_hash = DBUser.hash_password(password_data.new_password)
        user.last_password_change = datetime.now(timezone.utc)
        sessions = (
            db.query(DBUserSession)
            .filter(DBUserSession.user_id == current_user)
            .filter(DBUserSession.is_active.is_(True))
            .all()
        )
        for session in sessions:
            session.revoke(reason="password_change")
        db.commit()

        user_email = user.email
        user_role = user.role.value

    await audit_logger.log(
        AuditEventType.PASSWORD_CHANGE,
        "password_changed",
        user_id=current_user,
        user_email=user_email,
        user_role=user_role,
    )
    return {"message": "Password changed; sign in again"}


# ============================================================================
# ADMIN USER MANAGEMENT
# ============================================================================


@router.get("/users", dependencies=[Depends(require_admin)])
async def list_users(current_user: str = Depends(require_admin)):
    """
    List all users (Admin only)

    RBAC: Requires ADMIN role
    """
    with get_db_context() as db:
        users = db.query(DBUser).all()

        return [
            {
                "id": str(user.id),
                "email": user.email,
                "full_name": user.full_name,
                "role": user.role.value,
                "is_active": user.is_active,
                "created_at": user.created_at.isoformat(),
                "last_login": user.last_login.isoformat() if user.last_login else None,
            }
            for user in users
        ]
