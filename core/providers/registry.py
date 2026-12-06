"""Provider adapter router/registry."""

import contextlib
from typing import Any

import httpx

from core.contracts.media import DiscoveryCountKind, DiscoveryResult
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.providers.base import BaseProviderAdapter
from core.providers.compatibility_registry import CompatibilityRegistry
from core.providers.terabox_provider import is_terabox_url
from core.providers.webpage_fallback import (
    discover_webpage_fallback,
    is_instagram_url,
    is_pinterest_url,
)
from core.queue.circuit_breaker import ProviderCircuitBreaker


class ProviderRegistry:
    """Routes incoming URLs to the highest-priority matching provider adapter."""

    def __init__(
        self,
        adapters: list[BaseProviderAdapter],
        *,
        allow_non_standard_ports: bool = False,
        max_redirect_hops: int = 5,
        http_client: httpx.AsyncClient | None = None,
        circuit_breaker: ProviderCircuitBreaker | None = None,
        compat_registry: CompatibilityRegistry | None = None,
        redis_client: Any | None = None,
    ) -> None:
        self._adapters = adapters
        self._allow_non_standard_ports = allow_non_standard_ports
        self._max_redirect_hops = max_redirect_hops
        self._http_client = http_client
        self._circuit_breaker = circuit_breaker
        self._compat_registry = compat_registry
        self._redis = redis_client
        self._disabled_providers_cache: set[str] = set()

    async def refresh_disabled_providers(self) -> None:
        """Refresh shared disabled-provider set from Redis so worker processes stay in sync."""
        if self._redis is None or not hasattr(self._redis, "smembers"):
            return
        with contextlib.suppress(Exception):
            members = await self._redis.smembers("providers:disabled")
            self._disabled_providers_cache = {str(m) for m in members}

    def is_provider_available(self, provider_id: str) -> bool:
        """Return True if provider_id is enabled in compatibility registry and circuit is closed."""
        if provider_id in self._disabled_providers_cache:
            return False
        if self._compat_registry is not None:
            entry = self._compat_registry.entries.get(provider_id)
            if entry is not None and entry.status == "disabled":
                return False
        return not (
            self._circuit_breaker is not None
            and not self._circuit_breaker.allow_request(provider_id)
        )

    def resolve(self, url: str) -> BaseProviderAdapter:
        """Return the first available adapter capable of handling url."""
        matched_unavailable = False
        for adapter in self._adapters:
            if not adapter.can_handle(url):
                continue
            if not self.is_provider_available(adapter.provider_id):
                matched_unavailable = True
                continue
            return adapter
        if matched_unavailable:
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "Provider is temporarily disabled or circuit-open.",
            )
        raise MediaSaveoError(
            ErrorCode.SOURCE_UNSUPPORTED,
            "No provider adapter matched the submitted URL.",
        )

    async def discover_with_fallback(
        self,
        url: str,
        *,
        max_items: int = 25,
    ) -> DiscoveryResult:
        """Try matching adapters in order, then redirect/HTML og:image fallback."""
        await self.refresh_disabled_providers()
        last_error: MediaSaveoError | None = None
        for adapter in self._adapters:
            if not adapter.can_handle(url):
                continue
            if not self.is_provider_available(adapter.provider_id):
                last_error = MediaSaveoError(
                    ErrorCode.SOURCE_UNAVAILABLE,
                    f"Provider '{adapter.provider_id}' is temporarily disabled or circuit-open.",
                )
                continue
            try:
                result = await adapter.discover(url, max_items=max_items)
                if result.count_kind != DiscoveryCountKind.ZERO:
                    if self._circuit_breaker is not None:
                        self._circuit_breaker.record_success(adapter.provider_id)
                    return result
            except MediaSaveoError as exc:
                if (
                    self._circuit_breaker is not None
                    and exc.code == ErrorCode.SOURCE_UNAVAILABLE
                ):
                    self._circuit_breaker.record_failure(adapter.provider_id, error=str(exc))
                if adapter.provider_id == "terabox" or is_terabox_url(url):
                    raise
                if exc.code in {ErrorCode.INVALID_URL, ErrorCode.UNSAFE_DESTINATION}:
                    raise
                if exc.code == ErrorCode.ACCESS_RESTRICTED and not (
                    is_pinterest_url(url) or is_instagram_url(url)
                ):
                    raise
                last_error = exc
            except OSError as exc:
                if self._circuit_breaker is not None:
                    self._circuit_breaker.record_failure(adapter.provider_id, error=str(exc))
                last_error = MediaSaveoError(ErrorCode.SOURCE_UNAVAILABLE, str(exc))

        if last_error is None or last_error.code in {
            ErrorCode.SOURCE_UNSUPPORTED,
            ErrorCode.SOURCE_UNAVAILABLE,
            ErrorCode.FORMAT_UNAVAILABLE,
            ErrorCode.NO_MEDIA_FOUND,
            ErrorCode.ACCESS_RESTRICTED,
        }:
            with contextlib.suppress(MediaSaveoError):
                fallback = await discover_webpage_fallback(
                    url,
                    max_redirect_hops=self._max_redirect_hops,
                    allow_non_standard_ports=self._allow_non_standard_ports,
                    http_client=self._http_client,
                )
                if fallback is not None and fallback.count_kind != DiscoveryCountKind.ZERO:
                    return fallback

        if last_error is not None:
            raise last_error
        raise MediaSaveoError(ErrorCode.NO_MEDIA_FOUND, "No downloadable media found.")

    def get_by_id(self, provider_id: str) -> BaseProviderAdapter:
        """Return an adapter by its provider_id."""
        for adapter in self._adapters:
            if adapter.provider_id == provider_id:
                return adapter
        raise MediaSaveoError(
            ErrorCode.SOURCE_UNSUPPORTED,
            f"Unknown provider_id: {provider_id}",
        )
