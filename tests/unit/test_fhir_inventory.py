"""count-resources must report exact counts by pagination, never Bundle.total, and fail loudly."""

import importlib.util
import pathlib

import pytest
import requests
import yaml
from click.testing import CliRunner

ROOT = pathlib.Path(__file__).resolve().parents[2]
BASE = "http://testserver/"


def load(path):
    spec = importlib.util.spec_from_file_location(f"inv_{path.parent.name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCRIPTS = [ROOT / "scripts" / "fhir-inventory.py", ROOT / "fhir_aggregator_submission" / "fhir-inventory.py"]


class Resp:
    def __init__(self, url, status=200, body=None):
        self.url, self.status_code, self._body = url, status, body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code}", response=self)


def bundle(rtype, ids, next_url=None, total=None):
    b = {"resourceType": "Bundle", "entry": [{"resource": {"resourceType": rtype, "id": i}} for i in ids]}
    if next_url:
        b["link"] = [{"relation": "next", "url": next_url}]
    if total is not None:
        b["total"] = total
    return b


def server(pages, estimates=None, failing=()):
    """pages: {resource_type: [[ids page1], [ids page2], ...]}"""

    def get(url, headers=None, timeout=None):
        path, _, query = url[len(BASE):].partition("?")
        if path in failing:
            return Resp(url, 404)
        if "_count=0" in query:
            return Resp(url, body={"resourceType": "Bundle", "total": (estimates or {}).get(path)})
        n = int(query.split("page=")[1]) if "page=" in query else 0
        p = pages[path]
        nxt = f"{BASE}{path}?_elements=id&_count=1000&page={n + 1}" if n + 1 < len(p) else None
        # the first page carries a wrong (estimated) total, as the Google API does
        return Resp(url, body=bundle(path, p[n], nxt, total=1 if n == 0 else None))

    return get


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.parent.name)
def test_exact_count_follows_every_page_and_ignores_total(script, monkeypatch):
    inv = load(script)
    monkeypatch.setattr(inv.requests, "get", server({"Patient": [["a", "b"], ["c", "b"], ["d"]]}))
    result = CliRunner().invoke(inv.cli, ["count-resources", "-u", BASE, "-r", "Patient"])
    assert result.exit_code == 0, result.output
    out = yaml.safe_load(result.stdout)
    assert out["resources"]["Patient"] == {"count": 4, "pages": 3}  # unique ids; total=1 ignored
    assert "estimated_total" not in out["resources"]["Patient"]
    assert out["total_resources"] == 4


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.parent.name)
def test_estimates_only_when_asked_and_labelled(script, monkeypatch):
    inv = load(script)
    monkeypatch.setattr(inv.requests, "get", server({"Patient": [["a", "b"]]}, estimates={"Patient": 7}))
    result = CliRunner().invoke(inv.cli, ["count-resources", "-u", BASE, "-r", "Patient", "--include-estimates"])
    assert result.exit_code == 0, result.output
    out = yaml.safe_load(result.stdout)
    assert out["resources"]["Patient"]["count"] == 2
    assert out["resources"]["Patient"]["estimated_total"] == 7
    assert "estimate" in out["estimated_total_note"]


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.parent.name)
def test_failed_type_exits_nonzero(script, monkeypatch):
    inv = load(script)
    monkeypatch.setattr(inv.requests, "get", server({"Patient": [["a"]]}, failing={"Specimen"}))
    result = CliRunner().invoke(inv.cli, ["count-resources", "-u", BASE, "-r", "Patient", "-r", "Specimen"])
    assert result.exit_code == 1
    assert "incomplete" in result.output
