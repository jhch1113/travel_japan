"""Abstract BaseProvider contract implemented by every platform adapter."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from core.models.offer import PlatformOffer
from core.models.query import DateStay, PlatformId, SearchQuery


class BaseProvider(ABC):
    """Common interface for Stage 1 API providers and Stage 2 Browser providers."""

    provider_id: PlatformId

    @abstractmethod
    async def search(
        self,
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        """Fetch raw offers for a single stay window and return normalized PlatformOffer objects."""

    @abstractmethod
    def normalize(
        self,
        raw_item: dict[str, Any],
        query: SearchQuery,
        stay: DateStay,
    ) -> list[PlatformOffer]:
        """Normalize a single provider-specific raw record into zero or more PlatformOffers."""

    @abstractmethod
    async def healthcheck(self) -> dict[str, Any]:
        """Return configuration and reachability status without leaking credentials."""
