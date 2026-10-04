from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import RequestFactory
from django.urls import reverse

from apps.control.views import UserEditView
from apps.crm.views import WorkspaceSwitchView


@pytest.mark.parametrize("view,fallback", [
    (WorkspaceSwitchView, "crm:dashboard"), (UserEditView, "control:users"),
])
@pytest.mark.parametrize("target", [
    "https://attacker.invalid/login", "//attacker.invalid/login", "/\\attacker.invalid/login",
    "javascript:alert(1)", "https://testserver/crm/", "", "   ",
])
def test_post_return_cannot_leave_crm(view, fallback, target):
    request = RequestFactory().post("/", {"next": target})
    request.session = {}
    with patch("apps.control.views.get_object_or_404", return_value=SimpleNamespace()):
        response = view().post(request, **({"pk": 1} if view is UserEditView else {}))
    assert response.status_code == 302 and response.url == reverse(fallback)


@pytest.mark.parametrize("view", [WorkspaceSwitchView, UserEditView])
def test_post_return_preserves_local_path_and_query(view):
    request = RequestFactory().post("/", {"next": "/crm/control/users/?status=active"})
    request.session = {}
    with patch("apps.control.views.get_object_or_404", return_value=SimpleNamespace()):
        response = view().post(request, **({"pk": 1} if view is UserEditView else {}))
    assert response.url == "/crm/control/users/?status=active"
