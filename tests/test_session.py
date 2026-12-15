import asyncio
import sys

import pytest

from rojo_share import session
from rojo_share.tunnels import CloudflareTunnel, ZrokTunnel


@pytest.mark.asyncio
async def test_duration_stops_both_children(monkeypatch, tmp_path):
    project = tmp_path / "default.project.json"
    project.write_text("{}")
    children = []

    async def start_process(*command, cwd, error_cls=session.SessionError):
        output = (
            "print('https://example.trycloudflare.com', flush=True); "
            "import time; time.sleep(60)"
            if command[0] == "cloudflared"
            else "import time; time.sleep(60)"
        )
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            output,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        children.append(child)
        return child

    async def healthy(url, rojo, tunnel=None):
        assert url == "https://example.trycloudflare.com"

    async def published(hostname):
        assert hostname == "example.trycloudflare.com"
        return True

    monkeypatch.setattr(session, "_start_process", start_process)
    monkeypatch.setattr(session, "_wait_for_public_dns", published)
    monkeypatch.setattr(session, "_wait_for_rojo", healthy)
    await session.serve(project, 34872, 0.05, 30)
    assert len(children) == 2
    assert all(child.returncode is not None for child in children)


@pytest.mark.asyncio
async def test_zrok_session_skips_public_dns_and_normalizes_url(monkeypatch, tmp_path):
    project = tmp_path / "default.project.json"
    project.write_text("{}")
    commands = []
    children = []

    async def start_process(*command, cwd, error_cls=session.SessionError):
        commands.append(command)
        output = (
            "print(' zqnvvwa7s9bg.shares.zrok.io', flush=True); "
            "import time; time.sleep(60)"
            if command[0] == "zrok2"
            else "import time; time.sleep(60)"
        )
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            output,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        children.append(child)
        return child

    async def healthy(url, rojo, tunnel=None):
        assert url == "https://zqnvvwa7s9bg.shares.zrok.io"

    async def fail_if_dns_called(hostname):
        raise AssertionError("zrok should not wait on Cloudflare DoH")

    monkeypatch.setattr(session, "_start_process", start_process)
    monkeypatch.setattr(session, "_wait_for_public_dns", fail_if_dns_called)
    monkeypatch.setattr(session, "_wait_for_rojo", healthy)
    await session.serve(project, 34872, 0.05, 30, [ZrokTunnel()])
    assert commands[0][:4] == ("zrok2", "share", "public", "--headless")
    assert "--allowed-hosts" in commands[1]
    assert "zqnvvwa7s9bg.shares.zrok.io" in commands[1]
    assert all(child.returncode is not None for child in children)


@pytest.mark.asyncio
async def test_single_tunnel_error_suggests_alternatives(monkeypatch, tmp_path):
    project = tmp_path / "default.project.json"
    project.write_text("{}")

    async def start_process(*command, cwd, error_cls=session.SessionError):
        output = "print('quick tunnel provisioning failed with status 429', flush=True)"
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            output,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )

    monkeypatch.setattr(session, "_start_process", start_process)
    with pytest.raises(
        session.TunnelError,
        match=r"error 1015.*try another tunnel with --tunnel zrok",
    ):
        await session.serve(project, 34872, 0.05, 30, [CloudflareTunnel()])


@pytest.mark.asyncio
async def test_fallback_switches_to_next_tunnel_on_startup_error(
    monkeypatch, tmp_path, capsys
):
    project = tmp_path / "default.project.json"
    project.write_text("{}")
    children = []

    async def start_process(*command, cwd, error_cls=session.SessionError):
        if command[0] == "cloudflared":
            output = (
                "print('quick tunnel provisioning failed with status 429', flush=True)"
            )
        elif command[0] == "zrok2":
            output = (
                "print(' fallback123.shares.zrok.io', flush=True); "
                "import time; time.sleep(60)"
            )
        else:
            output = "import time; time.sleep(60)"
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            output,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        children.append(child)
        return child

    async def healthy(url, rojo, tunnel=None):
        assert url == "https://fallback123.shares.zrok.io"

    monkeypatch.setattr(session, "_start_process", start_process)
    monkeypatch.setattr(session, "_wait_for_rojo", healthy)
    await session.serve(project, 34872, 0.05, 30, [CloudflareTunnel(), ZrokTunnel()])

    out = capsys.readouterr().out
    assert "Tunnel cloudflare failed" in out
    assert "trying zrok..." in out
    assert "Studio URL: https://fallback123.shares.zrok.io (port 443)" in out
    assert all(child.returncode is not None for child in children)


@pytest.mark.asyncio
async def test_all_fallback_tunnels_failing_reports_both_and_available(
    monkeypatch, tmp_path
):
    project = tmp_path / "default.project.json"
    project.write_text("{}")

    async def start_process(*command, cwd, error_cls=session.SessionError):
        if command[0] == "cloudflared":
            output = (
                "print('quick tunnel provisioning failed with status 429', flush=True)"
            )
        else:
            output = (
                "print('[ERROR]: unable to create share"
                " (unable to load environment)', flush=True)"
            )
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            output,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )

    monkeypatch.setattr(session, "_start_process", start_process)
    with pytest.raises(
        session.TunnelError,
        match=(
            r"all tunnels failed \(cloudflare: .*error 1015.*; "
            r"zrok: .*zrok2 enable <token>.*\); available tunnels: cloudflare, zrok"
        ),
    ):
        await session.serve(
            project, 34872, 0.05, 30, [CloudflareTunnel(), ZrokTunnel()]
        )


@pytest.mark.asyncio
async def test_rojo_error_does_not_fallback_or_blame_tunnel(monkeypatch, tmp_path):
    project = tmp_path / "default.project.json"
    project.write_text("{}")
    started = []

    async def start_process(*command, cwd, error_cls=session.SessionError):
        started.append(command[0])
        if command[0] == "rojo":
            raise error_cls("rojo is not on PATH; install it or add it to PATH")
        output = (
            "print('https://example.trycloudflare.com', flush=True); "
            "import time; time.sleep(60)"
        )
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            output,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )

    monkeypatch.setattr(session, "_start_process", start_process)
    with pytest.raises(session.SessionError, match=r"^rojo is not on PATH"):
        await session.serve(
            project, 34872, 0.05, 30, [CloudflareTunnel(), ZrokTunnel()]
        )
    assert started == ["cloudflared", "rojo"]


@pytest.mark.asyncio
async def test_mid_session_tunnel_crash_suggests_alternative(monkeypatch, tmp_path):
    project = tmp_path / "default.project.json"
    project.write_text("{}")

    async def start_process(*command, cwd, error_cls=session.SessionError):
        output = (
            "print('https://example.trycloudflare.com', flush=True); "
            "import time; time.sleep(0.05)"
            if command[0] == "cloudflared"
            else "import time; time.sleep(60)"
        )
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            output,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )

    async def healthy(url, rojo, tunnel=None):
        return None

    async def published(hostname):
        return True

    monkeypatch.setattr(session, "_start_process", start_process)
    monkeypatch.setattr(session, "_wait_for_public_dns", published)
    monkeypatch.setattr(session, "_wait_for_rojo", healthy)
    with pytest.raises(
        session.TunnelError,
        match=(
            r"cloudflared stopped unexpectedly;"
            r" try another tunnel with --tunnel zrok"
        ),
    ):
        await session.serve(project, 34872, 5, 30, [CloudflareTunnel()])


@pytest.mark.asyncio
async def test_missing_binary_names_the_path_requirement(monkeypatch, tmp_path):
    monkeypatch.setattr(session.shutil, "which", lambda name: None)

    with pytest.raises(session.SessionError, match="cloudflared is not on PATH"):
        await session._start_process("cloudflared", "tunnel", cwd=tmp_path)


@pytest.mark.asyncio
async def test_unreachable_tunnel_reports_the_timeout(monkeypatch):
    monkeypatch.setattr(session, "READY_SECONDS", 0)
    fake_rojo = type("Process", (), {"returncode": None})()

    with pytest.raises(session.TunnelError, match="did not reach Rojo within 0s"):
        await session._wait_for_rojo("https://example.trycloudflare.com", fake_rojo)


class FakeResponse:
    status = 200

    def __init__(self, payload):
        self.payload = payload

    async def json(self, content_type=None):
        return self.payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error

    def get(self, url, **kwargs):
        if self.error is not None:
            raise self.error
        assert kwargs["params"]["type"] == "A"
        return FakeResponse(self.payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_public_dns_returns_once_the_record_exists(monkeypatch):
    payload = {"Answer": [{"type": 1, "data": "104.16.231.132"}]}
    monkeypatch.setattr(session, "ClientSession", lambda **kwargs: FakeSession(payload))

    assert await session._wait_for_public_dns("example.trycloudflare.com") is True


@pytest.mark.asyncio
async def test_public_dns_falls_back_when_the_resolver_is_unreachable(monkeypatch):
    session_stub = FakeSession(error=OSError("no route to host"))
    monkeypatch.setattr(session, "ClientSession", lambda **kwargs: session_stub)

    assert await session._wait_for_public_dns("example.trycloudflare.com") is None


@pytest.mark.asyncio
async def test_public_dns_gives_up_after_its_budget(monkeypatch):
    monkeypatch.setattr(session, "DNS_SECONDS", 0)

    assert await session._wait_for_public_dns("example.trycloudflare.com") is False


@pytest.mark.asyncio
async def test_cloudflared_last_line_reaches_the_error():
    stdout = asyncio.StreamReader()
    stdout.feed_data(b"INF Requesting new quick Tunnel\n")
    stdout.feed_data(b"quick tunnel provisioning failed with status 429\n")
    stdout.feed_eof()
    process = type("Process", (), {"stdout": stdout, "returncode": 1})()
    url_found = asyncio.get_running_loop().create_future()

    await session._read_output(process, "cloudflared", CloudflareTunnel(), url_found)

    with pytest.raises(session.TunnelError, match="status 429.*error 1015"):
        url_found.result()
