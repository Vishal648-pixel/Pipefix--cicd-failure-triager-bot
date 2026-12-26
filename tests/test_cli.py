import json

from app.cli import main


def test_cli_text_output(capsys):
    assert main(["demo/sample_logs/test_failure.log"]) == 0
    out = capsys.readouterr().out
    assert "test_failure" in out
    assert "AssertionError" in out


def test_cli_json_output(capsys):
    assert main(["demo/sample_logs/config.log", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["diagnosis"]["category"] == "config"


def test_cli_missing_file(capsys):
    assert main(["demo/sample_logs/nope.log"]) == 2
