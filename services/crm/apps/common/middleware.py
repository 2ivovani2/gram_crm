from django.conf import settings
from django.shortcuts import render


PUBLIC_HOSTS = {"gramly.tech", "www.gramly.tech", "hello.gramly.tech"}
PUBLIC_PREFIXES = ("/static/", "/health/", "/bot/webhook/")


class PublicSurfaceMiddleware:
    """Keep the public landing runtime separate from authenticated CRM routes."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.PUBLIC_ACCESS_GATE:
            # Retain the existing deployment flag so old public workloads stay
            # restricted while images and manifests roll forward separately.
            host = request.META.get("HTTP_HOST", "").split(":", 1)[0].lower()
            public_path = request.path in {"/", "/privacy/", "/terms/"} or request.path.startswith(PUBLIC_PREFIXES)
            if host not in PUBLIC_HOSTS or not public_path:
                return render(request, "404.html", status=404)
        return self.get_response(request)
