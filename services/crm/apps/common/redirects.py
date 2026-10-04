from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme


def local_return_url(request, fallback):
    """Accept the local paths submitted by CRM forms; otherwise use a named route."""
    target = request.POST.get("next", "").strip()
    if target.startswith("/") and not target.startswith("//") and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return target
    return reverse(fallback)
