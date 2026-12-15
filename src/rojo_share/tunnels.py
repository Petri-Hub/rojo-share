"""Tunnel providers that expose the local Rojo proxy on a public HTTPS URL."""

import re
from abc import ABC, abstractmethod
from collections.abc import Iterable

CLOUDFLARE_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com\b")
ZROK_HOST = re.compile(r"(?:https://)?([a-z0-9-]+\.shares?\.zrok\.io)\b")
DEFAULT_TUNNEL = "cloudflare"
AUTO_TUNNEL = "auto"


class TunnelProvider(ABC):
    """Contract for a tunnel CLI process managed by a Rojo Share session."""

    name: str
    binary: str
    wait_for_public_dns: bool = False

    @abstractmethod
    def command(self, proxy_port: int) -> tuple[str, ...]:
        """Return the subprocess arguments that expose proxy_port."""

    @abstractmethod
    def parse_url(self, line: str) -> str | None:
        """Extract the public https:// URL from one line of process output."""

    def diagnose_exit(self, recent: str, returncode: int | None = None) -> str:
        """Return diagnostic detail when the tunnel exits before reporting a URL."""
        return f": {recent}" if recent else ""


class CloudflareTunnel(TunnelProvider):
    """Temporary Cloudflare Quick Tunnel opened via cloudflared."""

    name = "cloudflare"
    binary = "cloudflared"
    wait_for_public_dns = True

    def command(self, proxy_port: int) -> tuple[str, ...]:
        return (
            self.binary,
            "tunnel",
            "--url",
            f"http://127.0.0.1:{proxy_port}",
        )

    def parse_url(self, line: str) -> str | None:
        match = CLOUDFLARE_URL.search(line)
        return match.group() if match else None

    def diagnose_exit(self, recent: str, returncode: int | None = None) -> str:
        detail = super().diagnose_exit(recent, returncode)
        if "status 429" in detail:
            detail += (
                "; Cloudflare is rate limiting new tunnels for this network"
                " (error 1015), so wait up to an hour before retrying"
            )
        return detail


class ZrokTunnel(TunnelProvider):
    """Temporary public HTTP/WebSocket share opened via zrok2."""

    name = "zrok"
    binary = "zrok2"
    wait_for_public_dns = False

    def command(self, proxy_port: int) -> tuple[str, ...]:
        return (
            self.binary,
            "share",
            "public",
            "--headless",
            "--force-local",
            f"http://127.0.0.1:{proxy_port}",
        )

    def parse_url(self, line: str) -> str | None:
        match = ZROK_HOST.search(line)
        return f"https://{match.group(1)}" if match else None

    def diagnose_exit(self, recent: str, returncode: int | None = None) -> str:
        detail = super().diagnose_exit(recent, returncode)
        lowered = recent.lower()
        if "unable to load environment" in lowered or "not enabled" in lowered:
            detail += (
                "; enable this machine first with 'zrok2 enable <token>'"
                " (get your token at https://myzrok.io)"
            )
        elif any(term in lowered for term in ("429", "503", "limit", "quota", "busy")):
            detail += "; zrok is rate limiting or temporarily unavailable"
        return detail


PROVIDERS: dict[str, TunnelProvider] = {
    "cloudflare": CloudflareTunnel(),
    "zrok": ZrokTunnel(),
}


def resolve_tunnels(spec: str) -> list[TunnelProvider]:
    """Resolve a --tunnel option ('cloudflare', 'zrok', 'auto', or comma list)."""
    raw_names = [part.strip().lower() for part in spec.split(",") if part.strip()]
    if not raw_names:
        choices = ", ".join((*PROVIDERS, AUTO_TUNNEL))
        raise ValueError(f"choose a tunnel from {choices}")

    resolved: list[TunnelProvider] = []
    seen: set[str] = set()
    for name in raw_names:
        if name == AUTO_TUNNEL:
            candidates = list(PROVIDERS)
        elif name in PROVIDERS:
            candidates = [name]
        else:
            choices = ", ".join((*PROVIDERS, AUTO_TUNNEL))
            raise ValueError(f"unknown tunnel '{name}'; choose from {choices}")
        for candidate in candidates:
            if candidate not in seen:
                seen.add(candidate)
                resolved.append(PROVIDERS[candidate])
    return resolved


def alternative_hint(tried: Iterable[str]) -> str:
    """Return a suffix suggesting alternative tunnels to try."""
    tried_set = set(tried)
    alternatives = [name for name in PROVIDERS if name not in tried_set]
    if alternatives:
        flags = " or ".join(f"--tunnel {name}" for name in alternatives)
        return f"; try another tunnel with {flags}"
    all_names = ", ".join(PROVIDERS)
    return f"; available tunnels: {all_names}"
