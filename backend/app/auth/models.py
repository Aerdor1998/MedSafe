"""
Modelos Pydantic para autenticação
"""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, EmailStr, Field

from .rbac import UserRole


class UserBase(BaseModel):
    """Schema base de usuário"""

    email: EmailStr
    full_name: Optional[str] = None
    is_active: bool = True
    is_superuser: bool = False


class UserCreate(UserBase):
    """Schema para criação de usuário"""

    password: str = Field(..., min_length=8)
    role: UserRole = UserRole.READONLY


class UserUpdate(BaseModel):
    """Schema para atualização de usuário"""

    email: Optional[EmailStr] = None
    full_name: Optional[str] = None
    password: Optional[str] = Field(None, min_length=8)
    is_active: Optional[bool] = None


class User(UserBase):
    """Schema de usuário completo.

    `email` é `str` (não `EmailStr`) de propósito: este é um schema de
    RESPOSTA e precisa serializar usuários já persistidos (ex.: `admin@admin`,
    sem ponto no domínio), senão `/auth/me` estoura 500. Validação estrita de
    email fica na entrada (`UserCreate`/`UserUpdate`).
    """

    email: str
    id: str
    role: UserRole
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class Token(BaseModel):
    """Schema de token JWT"""

    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    expires_in: int = 1800  # 30 minutos


class TokenPayload(BaseModel):
    """Schema do payload do token"""

    sub: str
    exp: int
    iat: int
    type: str


class LoginRequest(BaseModel):
    """Schema de requisição de login.

    `email` é `str` (não `EmailStr`) de propósito: o login só compara
    igualdade com o valor persistido, e `EmailStr` rejeita TLDs reservados
    como o `admin@medsafe.local` seedado (422 antes de chegar à rota).
    """

    # Limites: valores enormes ou com NUL faziam o bcrypt lançar ValueError
    # (HTTP 500 só para e-mails existentes — um oráculo de enumeração).
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=256)


class RefreshTokenRequest(BaseModel):
    """Schema de requisição de refresh token"""

    refresh_token: str = Field(..., min_length=1, max_length=4096)


class ChangePasswordRequest(BaseModel):
    """Authenticated password rotation request."""

    current_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=12, max_length=256)
