"""Expose the same guarded operations to Telegram staff, without duplicating business logic."""
from fastapi import APIRouter
from fastapi.routing import APIRoute

from . import admin_api, media, team

router = APIRouter(prefix="/api/v1/team", tags=["partners-team"])
for source in (admin_api.router, media.router, team.router):
    for route in source.routes:
        if isinstance(route, APIRoute):
            path = route.path.removeprefix("/api/admin/v1/partners")
            router.add_api_route(path, route.endpoint, methods=route.methods, response_model=route.response_model,
                                  name="team_" + route.name)
