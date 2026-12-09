import shlex
from pathlib import Path

from raspbpi import cli

ROOT = Path(__file__).resolve().parent.parent


def _capture_run(monkeypatch):
    seen = {}

    async def fake_run(path, **kwargs):
        seen["path"] = path
        seen["kwargs"] = kwargs
        return 0

    monkeypatch.setattr("raspbpi.core.server.run", fake_run)
    return seen


def test_config_option_before_or_after_subcommand(monkeypatch, tmp_path):
    seen = _capture_run(monkeypatch)
    assert cli.main(["serve", "--config", str(tmp_path / "a.yaml")]) == 0
    assert seen["path"] == tmp_path / "a.yaml"
    assert cli.main(["-c", str(tmp_path / "b.yaml"), "serve"]) == 0
    assert seen["path"] == tmp_path / "b.yaml"


def test_systemd_execstart_is_valid(monkeypatch):
    seen = _capture_run(monkeypatch)
    unit = (ROOT / "deploy" / "raspbpi.service").read_text()
    exec_start = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
    args = shlex.split(exec_start.split("=", 1)[1])[1:]  # drop the binary
    assert cli.main(args) == 0
    assert seen["path"] == Path("/etc/raspbpi/config.yaml")


def test_uptime_format():
    assert cli._fmt_uptime(None) == "-"
    assert cli._fmt_uptime(0) == "0m0s"
    assert cli._fmt_uptime(3700) == "1h1m"
    assert cli._fmt_uptime(90000) == "1d1h"


def test_token_command(tmp_path, capsys):
    import shutil

    from raspbpi.core.config import TOKEN_ALPHABET, load_config, set_web_token

    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.example.yaml", cfg)
    assert cli.main(["-c", str(cfg), "token", "alex26"]) == 0
    assert load_config(cfg)["web"]["token"] == "alex26"
    assert load_config(cfg)["modules"]["music"]["token"] == ""  # other tokens untouched
    capsys.readouterr()
    assert cli.main(["-c", str(cfg), "token"]) == 0
    assert capsys.readouterr().out.strip() == "alex26"
    assert cli.main(["-c", str(cfg), "token", "random"]) == 0
    code = load_config(cfg)["web"]["token"]
    assert len(code) == 6 and set(code) <= set(TOKEN_ALPHABET)
    assert cli.main(["-c", str(cfg), "token", "no spaces"]) == 2

    bare = tmp_path / "bare.yaml"
    bare.write_text("web:\n  port: 8080\n")
    set_web_token(bare, "abcd")
    assert load_config(bare)["web"] == {**load_config(bare)["web"], "token": "abcd", "port": 8080}
    empty = tmp_path / "empty.yaml"
    empty.write_text("server:\n  log_level: INFO\n")
    set_web_token(empty, "wxyz")
    assert load_config(empty)["web"]["token"] == "wxyz"


def test_demo_flag_before_or_after_serve_or_from_the_environment(monkeypatch):
    seen = _capture_run(monkeypatch)
    monkeypatch.delenv("RASPBPI_DEMO", raising=False)
    assert cli.main(["serve"]) == 0
    assert seen["kwargs"] == {"demo": False, "port": None}
    assert cli.main(["serve", "--demo", "--port", "9090"]) == 0
    assert seen["kwargs"] == {"demo": True, "port": 9090}
    assert cli.main(["--demo"]) == 0  # no sub-command: serve
    assert seen["kwargs"]["demo"] is True
    monkeypatch.setenv("RASPBPI_DEMO", "1")
    assert cli.main(["serve"]) == 0
    assert seen["kwargs"]["demo"] is True
