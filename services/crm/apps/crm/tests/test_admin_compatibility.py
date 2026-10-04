"""Render the real administrative templates after supported-Django upgrades."""
import pytest
from django.urls import reverse

from apps.users.models import User, UserRole, UserStatus


@pytest.mark.django_db
@pytest.mark.parametrize("page", ["index", "users", "user_change"])
def test_administrative_pages_render_for_staff(client, page):
    user = User.objects.create(
        username="isolated_staff", telegram_id=91000001, role=UserRole.ADMIN,
        status=UserStatus.ACTIVE, is_staff=True, is_superuser=True,
    )
    client.force_login(user)
    urls = {
        "index": reverse("admin:index"),
        "users": reverse("admin:users_user_changelist"),
        "user_change": reverse("admin:users_user_change", args=[user.pk]),
    }
    assert client.get(urls[page]).status_code == 200
