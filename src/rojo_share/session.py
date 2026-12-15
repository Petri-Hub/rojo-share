"""Own the Rojo server, proxy, and temporary tunnel as one session."""

import asyncio
import os
import shutil
import signal
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout, web

from rojo_share.proxy import create_app
from rojo_share.tunnels import (
    DEFAULT_TUNNEL,
    PROVIDERS,
    TunnelProvider,
    alternative_hint,
)

DOH_URL = "https://1.1.1.1/dns-query"
STARTUP_SECONDS = 45
DNS_SECONDS = 20
READY_SECONDS = 120
PROGRESS_SECONDS = 10
STOP_SECONDS = 5


class SessionError(Exception):
    """A session could not start or stopped unexpectedly."""


class TunnelError(SessionError):
    """A tunnel provider failed to start or stay connected."""


async def _start_process(
    *command: str,
    cwd: Path,
    error_cls: type[SessionError] = SessionError,
) -> asyncio.subprocess.Process:
    if shutil.which(command[0]) is None:
        raise error_cls(f"{command[0]} is not on PATH; install it or add it to PATH")
    return await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )


async def _read_output(
    process: asyncio.subprocess.Process,
    name: str,
    provider: TunnelProvider | None = None,
    url_found: asyncio.Future[str] | None = None,
) -> None:
    assert process.stdout is not None
    recent = ""
    async for raw_line in process.stdout:
        line = raw_line.decode(errors="replace").rstrip()
        if line:
            recent = line
        if provider is not None and url_found is not None and not url_found.done():
            url = provider.parse_url(line)
            if url is not None:
                url_found.set_result(url)
        if "ERR" in line or "ERROR" in line:
            print(f"[{name}] {line}", flush=True)
    if url_found is not None and not url_found.done():
        detail = (
            provider.diagnose_exit(recent, process.returncode)
            if provider is not None
            else (f": {recent}" if recent else "")
        )
        url_found.set_exception(
            TunnelError(f"{name} exited before reporting a URL{detail}")
        )


async def _stop_process(process: asyncio.subprocess.Process | None) -> None:
    if process is None or process.returncode is not None:
        return
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), STOP_SECONDS)
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


async def _cleanup_attempt(
    rojo: asyncio.subprocess.Process | None,
    tunnel: asyncio.subprocess.Process | None,
    readers: list[asyncio.Task[None]],
) -> None:
    await _stop_process(rojo)
    await _stop_process(tunnel)
    for reader in readers:
        with suppress(asyncio.CancelledError):
            await reader


async def _wait_for_public_dns(hostname: str) -> bool | None:
    """Wait until the hostname has an A record, without using the local resolver.

    A brand-new quick tunnel hostname is missing from DNS for a few seconds.
    Asking the local resolver during that window caches the failure for about
    a minute, and that negative entry then blocks this health check and Roblox
    Studio alike. Cloudflare's resolver is asked over HTTPS instead, which
    leaves the local cache clean so Studio resolves as soon as the record
    exists.

    Returns True once the record exists, False if it never showed up in time,
    and None when the public resolver could not be reached.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + DNS_SECONDS
    async with ClientSession(timeout=ClientTimeout(total=3)) as client:
        while loop.time() < deadline:
            try:
                async with client.get(
                    DOH_URL,
                    params={"name": hostname, "type": "A"},
                    headers={"accept": "application/dns-json"},
                ) as response:
                    if response.status == 200:
                        answer = await response.json(content_type=None)
                        if answer.get("Answer"):
                            return True
            except (OSError, TimeoutError, ValueError):
                return None
            await asyncio.sleep(0.5)
    return False


async def _wait_for_rojo(
    url: str,
    rojo: asyncio.subprocess.Process,
    tunnel: asyncio.subprocess.Process | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + READY_SECONDS
    next_report = PROGRESS_SECONDS
    last_error = "no response yet"
    async with ClientSession(timeout=ClientTimeout(total=5)) as client:
        while loop.time() < deadline:
            if rojo.returncode is not None:
                raise SessionError(f"Rojo exited with status {rojo.returncode}")
            if tunnel is not None and tunnel.returncode is not None:
                raise TunnelError(
                    f"the tunnel exited before reaching Rojo"
                    f" (status {tunnel.returncode})"
                )
            try:
                async with client.get(f"{url}/api/rojo") as response:
                    if (
                        response.status == 200
                        and response.headers.get("Content-Type")
                        == "application/msgpack"
                    ):
                        return
                    last_error = f"Rojo answered HTTP {response.status}"
            except (OSError, TimeoutError) as error:
                last_error = str(error) or type(error).__name__
            waited = READY_SECONDS - (deadline - loop.time())
            if waited >= next_report:
                print(
                    f"Still waiting for the tunnel ({waited:.0f}s): {last_error}",
                    flush=True,
                )
                next_report += PROGRESS_SECONDS
            await asyncio.sleep(0.5)
    raise TunnelError(
        f"the tunnel did not reach Rojo within {READY_SECONDS}s: {last_error}"
    )


async def _start_provider_session(
    provider: TunnelProvider,
    project: Path,
    rojo_port: int,
    proxy_port: int,
) -> tuple[
    str,
    asyncio.subprocess.Process,
    asyncio.subprocess.Process,
    list[asyncio.Task[None]],
]:
    tunnel = None
    rojo = None
    readers: list[asyncio.Task[None]] = []
    try:
        loop = asyncio.get_running_loop()
        url_found: asyncio.Future[str] = loop.create_future()
        tunnel = await _start_process(
            *provider.command(proxy_port),
            cwd=project.parent,
            error_cls=TunnelError,
        )
        readers.append(
            asyncio.create_task(
                _read_output(tunnel, provider.binary, provider, url_found)
            )
        )
        try:
            url = await asyncio.wait_for(url_found, STARTUP_SECONDS)
        except TimeoutError as error:
            raise TunnelError(
                f"{provider.binary} did not report a URL within {STARTUP_SECONDS}s"
            ) from error

        print(f"Tunnel provider: {provider.name}", flush=True)
        print(f"Tunnel URL: {url}", flush=True)
        hostname = urlsplit(url).hostname
        assert hostname is not None
        rojo = await _start_process(
            "rojo",
            "serve",
            project.name,
            "--address",
            "127.0.0.1",
            "--port",
            str(rojo_port),
            "--allowed-hosts",
            hostname,
            cwd=project.parent,
        )
        readers.append(asyncio.create_task(_read_output(rojo, "rojo")))
        if provider.wait_for_public_dns:
            published = await _wait_for_public_dns(hostname)
            if published is False:
                print(
                    f"The hostname was not in DNS after {DNS_SECONDS}s;"
                    " checking anyway",
                    flush=True,
                )
        await _wait_for_rojo(url, rojo, tunnel)
        return url, tunnel, rojo, readers
    except BaseException:
        await _cleanup_attempt(rojo, tunnel, readers)
        raise


async def serve(
    project: Path,
    rojo_port: int,
    duration: float,
    heartbeat: float,
    tunnels: Sequence[TunnelProvider] | None = None,
) -> None:
    providers = list(tunnels) if tunnels is not None else [PROVIDERS[DEFAULT_TUNNEL]]
    runner = web.AppRunner(create_app(rojo_port, heartbeat))
    active_provider: TunnelProvider | None = None
    tunnel = None
    rojo = None
    readers: list[asyncio.Task[None]] = []
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    try:
        await site.start()
        proxy_port = runner.addresses[0][1]
        failures: list[tuple[str, str]] = []
        for index, provider in enumerate(providers):
            try:
                url, tunnel, rojo, readers = await _start_provider_session(
                    provider, project, rojo_port, proxy_port
                )
                active_provider = provider
                break
            except TunnelError as error:
                failures.append((provider.name, str(error)))
                if index + 1 < len(providers):
                    next_provider = providers[index + 1]
                    print(
                        f"Tunnel {provider.name} failed ({error});"
                        f" trying {next_provider.name}...",
                        flush=True,
                    )
                    continue
                if len(failures) == 1:
                    raise TunnelError(
                        f"{error}{alternative_hint([provider.name])}"
                    ) from error
                summary = "; ".join(f"{name}: {msg}" for name, msg in failures)
                tried = [name for name, _ in failures]
                raise TunnelError(
                    f"all tunnels failed ({summary}){alternative_hint(tried)}"
                ) from error

        assert active_provider is not None
        assert tunnel is not None
        assert rojo is not None
        print(f"Studio URL: {url} (port 443)", flush=True)
        print(f"Session expires in {duration:g} seconds", flush=True)

        done, pending = await asyncio.wait(
            [asyncio.create_task(tunnel.wait()), asyncio.create_task(rojo.wait())],
            timeout=duration,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in pending:
            with suppress(asyncio.CancelledError):
                await task
        if done:
            if tunnel.returncode is not None:
                hint = alternative_hint([active_provider.name])
                raise TunnelError(
                    f"{active_provider.binary} stopped unexpectedly{hint}"
                )
            raise SessionError("Rojo stopped unexpectedly")
        print("Session duration elapsed", flush=True)
    finally:
        await _cleanup_attempt(rojo, tunnel, readers)
        await runner.cleanup()
