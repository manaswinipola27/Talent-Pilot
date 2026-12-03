"""
Auth Router — Register, Login, Profile
"""
import logging
from fastapi import APIRouter, HTTPException, status, Depends
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, EmailStr, Field, field_validator
import bcrypt

from auth_utils import create_access_token
from database import get_supabase

logger = logging.getLogger(__name__)
router = APIRouter()


def hash_password(plain: str) -> str:
    encoded = plain.encode("utf-8")
    if len(encoded) > 72:
        raise ValueError("Password must be 72 bytes or fewer.")
    return bcrypt.hashpw(encoded, bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    encoded = plain.encode("utf-8")
    if len(encoded) > 72:
        return False
    try:
        return bcrypt.checkpw(encoded, hashed.encode("utf-8"))
    except ValueError:
        return False


class RegisterRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    email: EmailStr
    password: str = Field(..., min_length=8)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Full name is required.")
        return cleaned

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: EmailStr) -> str:
        return str(value).strip().lower()

    @field_validator("password")
    @classmethod
    def _validate_password_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be 72 bytes or fewer.")
        return value


class LoginRequest(BaseModel):
    email: EmailStr
    password: str

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: EmailStr) -> str:
        return str(value).strip().lower()


def _authenticate_user(email: str, password: str) -> tuple[dict, str]:
    normalized_email = email.strip().lower()
    sb = get_supabase()
    result = sb.table("users").select("*").eq("email", normalized_email).execute()
    if not result.data:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    user = result.data[0]
    if not verify_password(password, user["password_hash"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    token = create_access_token({"sub": user["id"], "email": user["email"]})
    return user, token


@router.post("/register", summary="Register a new user")
async def register(body: RegisterRequest):
    sb = get_supabase()
    try:
        existing = sb.table("users").select("id").eq("email", body.email).execute()
        if existing.data:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists.",
            )

        hashed = hash_password(body.password)
        result = sb.table("users").insert({
            "name": body.name,
            "email": body.email,
            "password_hash": hashed,
        }).execute()
        if not result.data:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Registration failed while creating account.",
            )
        user = result.data[0]
        token = create_access_token({"sub": user["id"], "email": user["email"]})
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": {"id": user["id"], "name": user["name"], "email": user["email"]},
        }
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except Exception as e:
        err_msg = str(e)
        lowered = err_msg.lower()
        if "duplicate" in lowered or "unique" in lowered or "23505" in lowered:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists.",
            )
        logger.exception("Registration failed for %s: %s", body.email, err_msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err_msg)


@router.post("/login", summary="Login and receive JWT")
async def login(body: LoginRequest):
    user, token = _authenticate_user(body.email, body.password)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {"id": user["id"], "name": user["name"], "email": user["email"]},
    }


@router.post("/swagger_login", include_in_schema=False)
async def swagger_login(form_data: OAuth2PasswordRequestForm = Depends()):
    """This route allows the green 'Authorize' button in Swagger UI to work."""
    _, token = _authenticate_user(form_data.username, form_data.password)
    # Swagger expects specifically: access_token and token_type
    return {"access_token": token, "token_type": "bearer"}
