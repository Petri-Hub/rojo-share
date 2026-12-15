import pytest

from rojo_share.tunnels import (
    CloudflareTunnel,
    ZrokTunnel,
    alternative_hint,
    resolve_tunnels,
)


def test_cloudflare_tunnel_parses_url_and_diagnoses_429():
    provider = CloudflareTunnel()

    assert provider.command(4567) == (
        "cloudflared",
        "tunnel",
        "--url",
        "http://127.0.0.1:4567",
    )
    assert provider.wait_for_public_dns is True
    assert (
        provider.parse_url(
            "Your quick Tunnel has been created! Visit it at https://three-words.trycloudflare.com"
        )
        == "https://three-words.trycloudflare.com"
    )
    assert provider.parse_url("INF Requesting new quick Tunnel") is None
    assert "error 1015" in provider.diagnose_exit(
        "quick tunnel provisioning failed with status 429"
    )


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (" zqnvvwa7s9bg.shares.zrok.io", "https://zqnvvwa7s9bg.shares.zrok.io"),
        (
            "access your zrok share at https://abc123.shares.zrok.io",
            "https://abc123.shares.zrok.io",
        ),
        ("https://legacy123.share.zrok.io", "https://legacy123.share.zrok.io"),
        ("connecting to https://api-v2.zrok.io", None),
        ("[   8.559]    INFO access your zrok share at the following endpoints:", None),
    ],
)
def test_zrok_tunnel_parses_urls(line, expected):
    provider = ZrokTunnel()

    assert provider.command(4567) == (
        "zrok2",
        "share",
        "public",
        "--headless",
        "--force-local",
        "http://127.0.0.1:4567",
    )
    assert provider.wait_for_public_dns is False
    assert provider.parse_url(line) == expected


def test_zrok_tunnel_diagnoses_unenabled_and_limits():
    provider = ZrokTunnel()

    unenabled = provider.diagnose_exit(
        "[ERROR]: unable to create share"
        " (unable to load environment; did you 'zrok2 enable'?)"
    )
    assert "zrok2 enable <token>" in unenabled
    assert "https://myzrok.io" in unenabled

    limited = provider.diagnose_exit(
        "[ERROR]: controller returned 429 too many requests"
    )
    assert "rate limiting" in limited


def test_resolve_tunnels_supports_single_auto_and_order():
    assert [p.name for p in resolve_tunnels("cloudflare")] == ["cloudflare"]
    assert [p.name for p in resolve_tunnels("zrok")] == ["zrok"]
    assert [p.name for p in resolve_tunnels("auto")] == ["cloudflare", "zrok"]
    assert [p.name for p in resolve_tunnels("zrok, cloudflare")] == [
        "zrok",
        "cloudflare",
    ]
    assert [p.name for p in resolve_tunnels("zrok,auto")] == ["zrok", "cloudflare"]


@pytest.mark.parametrize("spec", ["", " , ", "ngrok", "zrok,unknown"])
def test_resolve_tunnels_rejects_invalid_specs(spec):
    with pytest.raises(ValueError, match="cloudflare, zrok, auto"):
        resolve_tunnels(spec)


def test_alternative_hint_names_untried_or_all_providers():
    assert alternative_hint(["cloudflare"]) == "; try another tunnel with --tunnel zrok"
    assert alternative_hint(["zrok"]) == "; try another tunnel with --tunnel cloudflare"
    assert (
        alternative_hint(["cloudflare", "zrok"])
        == "; available tunnels: cloudflare, zrok"
    )
