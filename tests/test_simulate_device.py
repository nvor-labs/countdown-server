"""scripts/simulate_device.py registers as a screen would, against the broker."""

import runpy
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import requests

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "simulate_device.py"


def test_the_simulated_screen_registers(anonymous_client, monkeypatch, capsys):
    def post(url, json, timeout):
        answer = anonymous_client.post(url.removeprefix("http://broker"), json=json)
        failed = requests.HTTPError(answer.status_code) if answer.status_code >= 400 else None
        return Mock(
            status_code=answer.status_code,
            headers=answer.headers,
            json=answer.get_json,
            raise_for_status=Mock(side_effect=failed),
        )

    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "http://broker"])
    with patch("requests.post", post):
        runpy.run_path(str(SCRIPT), run_name="__main__")

    assert "device_id:" in capsys.readouterr().out
