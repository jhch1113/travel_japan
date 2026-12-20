"""Thin async service wrapper & optional FastAPI entrypoint for future Web frontend integration."""

from __future__ import annotations

from typing import Any

from core.config import AppSettings, get_settings
from core.models.query import (
    DateStay,
    ExecutionMode,
    SearchQuery,
)
from core.models.result import PlatformDeeplink, SearchReport, WindowQuote
from core.services.search_service import StaySearchService


class WebStayServiceAdapter:
    """Stateless async wrapper enforcing multi-user safe defaults (`public_api` mode) for web backends."""

    def __init__(self, service: StaySearchService | None = None) -> None:
        self.service = service or create_configured_service()

    async def search(self, payload: dict[str, Any]) -> SearchReport:
        query = SearchQuery.model_validate(payload)
        # Multi-user web deployments never access host personal Chrome profiles
        safe_query = query.model_copy(update={"mode": ExecutionMode.PUBLIC_API})
        return await self.service.search_stays(safe_query)

    async def recommend_dates(self, payload: dict[str, Any]) -> list[WindowQuote]:
        query = SearchQuery.model_validate(payload).model_copy(
            update={"mode": ExecutionMode.PUBLIC_API}
        )
        return await self.service.recommend_cheapest_dates(query)

    def deeplinks(self, payload: dict[str, Any]) -> list[PlatformDeeplink]:
        query = SearchQuery.model_validate(payload).model_copy(
            update={"mode": ExecutionMode.PUBLIC_API}
        )
        return self.service.get_filtered_deeplinks(query)


def create_configured_service(
    settings: AppSettings | None = None,
    *,
    allow_interactive_cli_prompt: bool = True,
) -> StaySearchService:
    """Factory wiring Stage 1 and Stage 2 adapters according to AppSettings."""
    cfg = settings or get_settings()
    airbnb_prov = None
    ota_ver = None

    # Lazy-import browser adapters so pure public_api / web servers don't even require Chrome installed
    try:
        from core.providers.airbnb_browser import AirbnbBrowserProvider
        from core.providers.ota_verifier import OtaLoginVerifier

        airbnb_prov = AirbnbBrowserProvider(
            cfg, allow_interactive_cli_prompt=allow_interactive_cli_prompt
        )
        ota_ver = OtaLoginVerifier(
            cfg, allow_interactive_cli_prompt=allow_interactive_cli_prompt
        )
    except ImportError:
        pass

    return StaySearchService(
        settings=cfg,
        airbnb_provider=airbnb_prov,
        ota_verifier=ota_ver,
    )


def create_web_app() -> Any:
    """Optional FastAPI application factory (`uv pip install -e '.[web]'`)."""
    from fastapi import FastAPI

    api = FastAPI(
        title="Japan StayFinder Web API",
        version="0.1.0",
        description="Multi-platform Japan hotel & stay comparison API (`public_api` safe mode)",
    )
    adapter = WebStayServiceAdapter()

    @api.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "config": adapter.service.settings.safe_diagnostic_summary()}

    @api.post("/api/v1/stays/search", response_model=SearchReport)
    async def search_endpoint(query: SearchQuery) -> SearchReport:
        return await adapter.search(query.model_dump())

    @api.post("/api/v1/stays/recommend-dates", response_model=list[WindowQuote])
    async def recommend_dates_endpoint(query: SearchQuery) -> list[WindowQuote]:
        return await adapter.recommend_dates(query.model_dump())

    @api.post("/api/v1/stays/deeplinks", response_model=list[PlatformDeeplink])
    async def deeplinks_endpoint(query: SearchQuery) -> list[PlatformDeeplink]:
        stays: list[DateStay] = query.date_window.iter_stays()
        return adapter.service.get_filtered_deeplinks(query, stays)

    return api
