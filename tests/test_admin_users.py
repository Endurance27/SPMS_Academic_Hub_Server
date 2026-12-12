from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.endpoints.admin import router
from app.core.deps import get_current_user, get_db
from app.models.user import User, UserRole, UserStatus
from app.repositories.user_repository import UserRepository
from app.schemas.user import UserResponse


def lecturer(name, status=UserStatus.ACTIVE):
    return User(
        id=uuid4(),
        email="lecturer@example.com",
        name=name,
        role=UserRole.LECTURER,
        status=status,
        two_factor_enabled=False,
        hashed_password="not-for-output",
    )


def test_admin_lecturer_list():
    app = FastAPI()
    app.include_router(router, prefix="/api")
    admin = User(id=uuid4(), role=UserRole.SUPER)
    db = AsyncMock()
    db.execute.return_value = result = Mock()
    result.scalars.return_value.first.return_value = admin
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_db] = lambda: db

    user = lecturer(" Ama  Serwaa Mensah ")
    user.phone = "0200000000"
    user.last_login_at = datetime(2026, 12, 12, 9, tzinfo=timezone.utc)
    with (
        patch.object(UserRepository, "get_all", return_value=[user]) as get_all,
        patch.object(UserRepository, "count", return_value=1) as count,
        TestClient(app) as client,
    ):
        url = "/api/admin/users?page=1&per_page=20&role=lecturer"
        response = client.get(url)
        assert response.status_code == 200
        assert response.json()["meta"]["total"] == 1
        assert response.json()["data"] == [
            {
                "id": str(user.id),
                "email": user.email,
                "role": "lecturer",
                "first_name": "Ama",
                "last_name": "Serwaa Mensah",
                "phone_number": user.phone,
                "is_active": True,
                "two_factor_enabled": False,
                "last_login": "2026-12-12T09:00:00Z",
            }
        ]
        assert (
            client.get(url + "&phone_number=0200000000&last_login=2026-12-12T09:00:00Z").status_code
            == 200
        )
        filters = {
            "role": UserRole.LECTURER,
            "phone": user.phone,
            "last_login_at": user.last_login_at,
        }
        get_all.assert_awaited_with(0, 20, filters=filters)
        count.assert_awaited_with(filters=filters)


def test_single_name_and_nullable_fields():
    for status in (UserStatus.DISABLED, UserStatus.INVITED):
        result = UserResponse.model_validate(lecturer("Kofi", status))
        assert (result.first_name, result.last_name) == ("Kofi", "")
        assert result.is_active is False
        assert result.last_login is None
        assert result.phone_number is None
