import json

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.signals import __main__ as cli
from app.signals import feed as feed_module
from app.signals.sources import SourceError
from tests.test_signals_pipeline import _signal


@pytest.fixture
def client():
    return TestClient(main_module.app)


def test_signals_endpoint_requires_api_key(client):
    assert client.post("/signals/run", json={"cities": ["Austin"]}).status_code == 401


def test_signals_endpoint_returns_feed(client, auth_headers, monkeypatch):
    async def fake_build_feed(cities, days, min_score, store, http, **kwargs):
        assert (cities, days, min_score) == (["Austin"], 14, 60)
        return [_signal("k1")]
    monkeypatch.setattr(main_module, "build_feed", fake_build_feed)
    response = client.post("/signals/run", json={"cities": ["Austin"], "days": 14, "min_score": 60}, headers=auth_headers)
    assert response.status_code == 200
    assert response.json()[0]["key"] == "k1"


def test_signals_endpoint_rejects_injected_city(client, auth_headers):
    response = client.post("/signals/run", json={"cities": ["Austin') OR (1=1"]}, headers=auth_headers)
    assert response.status_code == 422


def test_signals_endpoint_reports_source_outage_as_502(client, auth_headers, monkeypatch):
    async def failing(*args, **kwargs):
        raise SourceError("down")
    monkeypatch.setattr(main_module, "build_feed", failing)
    assert client.post("/signals/run", json={"cities": ["Austin"]}, headers=auth_headers).status_code == 502


def test_cli_sample_writes_csv(tmp_path, monkeypatch, capsys):
    async def fake_build_feed(cities, days, min_score, store, http, **kwargs):
        return [_signal("k1", business_name="Synthetic Tacos")]
    monkeypatch.setattr(cli, "build_feed", fake_build_feed)
    assert cli.main(["sample", "--city", "Austin", "--out", str(tmp_path)]) == 0
    assert "Synthetic Tacos" in capsys.readouterr().out
    assert len(list(tmp_path.glob("sample-austin-*.csv"))) == 1


def test_cli_run_unknown_client_exits_2(tmp_path, monkeypatch):
    path = tmp_path / "clients.json"
    path.write_text(json.dumps([{"id": "acme", "name": "Acme", "cities": ["Austin"]}]))
    monkeypatch.setattr(cli.settings, "SIGNALS_CLIENTS_FILE", path)
    assert cli.main(["run", "--client", "nobody"]) == 2


def test_cli_run_missing_clients_file_exits_2(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.settings, "SIGNALS_CLIENTS_FILE", tmp_path / "missing.json")
    assert cli.main(["run", "--all"]) == 2


def test_cli_run_all_prints_one_result_per_client(tmp_path, monkeypatch, capsys):
    path = tmp_path / "clients.json"
    path.write_text(json.dumps([
        {"id": "a", "name": "A", "cities": ["Austin"]},
        {"id": "b", "name": "B", "cities": ["Dallas"], "active": False},
    ]))
    monkeypatch.setattr(cli.settings, "SIGNALS_CLIENTS_FILE", path)

    async def fake_run_client(client, store, http, out_dir):
        return {"client": client.id, "total": 1, "new": 1, "errors": []}
    monkeypatch.setattr(cli, "run_client", fake_run_client)
    assert cli.main(["run", "--all", "--out", str(tmp_path)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert [json.loads(line)["client"] for line in lines] == ["a"]


def test_cli_run_all_continues_after_one_client_crashes(tmp_path, monkeypatch, capsys):
    path = tmp_path / "clients.json"
    path.write_text(json.dumps([{"id": "a", "name": "A", "cities": ["Austin"]}, {"id": "b", "name": "B", "cities": ["Dallas"]}]))
    monkeypatch.setattr(cli.settings, "SIGNALS_CLIENTS_FILE", path)

    async def flaky(client, store, http, out_dir):
        if client.id == "a":
            raise OSError("disk full")
        return {"client": client.id, "total": 1, "new": 1, "errors": []}
    monkeypatch.setattr(cli, "run_client", flaky)
    assert cli.main(["run", "--all", "--out", str(tmp_path)]) == 1
    results = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert [r["client"] for r in results] == ["a", "b"]
    assert "disk full" in results[0]["error"]
