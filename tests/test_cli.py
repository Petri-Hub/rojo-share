import pytest
import typer
from typer.testing import CliRunner

from rojo_share.cli import app, duration_seconds
from rojo_share.tunnels import PROVIDERS

runner = CliRunner()


@pytest.mark.parametrize(
    ("value", "expected"), [("30s", 30), ("5m", 300), ("1h", 3600)]
)
def test_duration(value, expected):
    assert duration_seconds(value) == expected


@pytest.mark.parametrize("value", ["0s", "-1s", "2", "5minutes", "1.5h"])
def test_invalid_duration(value):
    with pytest.raises(typer.BadParameter):
        duration_seconds(value)


def test_serve_options(monkeypatch, tmp_path):
    project = tmp_path / "default.project.json"
    project.touch()
    calls = []

    async def fake_serve(*args):
        calls.append(args)

    monkeypatch.setattr("rojo_share.cli.serve", fake_serve)
    result = runner.invoke(
        app,
        [
            "serve",
            str(project),
            "--rojo-port",
            "1234",
            "--duration",
            "5m",
            "--heartbeat",
            "20s",
            "--tunnel",
            "zrok,cloudflare",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == [
        (
            project.resolve(),
            1234,
            300,
            20,
            [PROVIDERS["zrok"], PROVIDERS["cloudflare"]],
        )
    ]


def test_serve_uses_tunnel_envvar(monkeypatch, tmp_path):
    project = tmp_path / "default.project.json"
    project.touch()
    calls = []

    async def fake_serve(*args):
        calls.append(args)

    monkeypatch.setattr("rojo_share.cli.serve", fake_serve)
    result = runner.invoke(
        app,
        ["serve", str(project)],
        env={"ROJO_SHARE_TUNNEL": "zrok"},
    )

    assert result.exit_code == 0, result.output
    assert calls == [(project.resolve(), 34872, 3600, 30, [PROVIDERS["zrok"]])]


@pytest.mark.parametrize("option", ["--duration", "--heartbeat"])
def test_invalid_duration_option(tmp_path, option):
    project = tmp_path / "default.project.json"
    project.touch()

    result = runner.invoke(app, ["serve", str(project), option, "0s"])

    assert result.exit_code == 2
    assert "use a positive duration" in result.output


def test_invalid_tunnel_option(tmp_path):
    project = tmp_path / "default.project.json"
    project.touch()

    result = runner.invoke(app, ["serve", str(project), "--tunnel", "bogus"])

    assert result.exit_code == 2
    assert "unknown tunnel 'bogus'" in result.output
