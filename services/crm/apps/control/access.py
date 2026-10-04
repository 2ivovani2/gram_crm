"""Control resources belong to the Gramly workspace, including global HR rows."""
from apps.crm.access import has_permission
from apps.crm.models import Workspace


def has_control_permission(user, code, workspace=None):
    if workspace is not None and not Workspace.objects.filter(
        pk=getattr(workspace, "pk", workspace), slug="gramly", is_active=True,
    ).exists():
        return False
    return has_permission(user, code)
