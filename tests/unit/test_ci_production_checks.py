"""Verificación post-despliegue y alerta de producción (#285, #297, #298).

Sin red: los endpoints se simulan con un `fetch` falso y la API de GitHub con un
`_request_json` falso. Cubre la separación entre el gate del despliegue y el
monitoreo: un fallo de G6 alerta pero no bloquea, y nada del monitoreo deja un
check suite rojo sobre el commit desplegado.
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.error import URLError

import pytest

from scripts.ci import production_checks as pc

BACKEND = "https://backend.test"
GATEWAY = "https://gateway.test"
FRONTEND = "https://frontend.test"
CORRELATION_ID = "0f4b8f0e-9d59-4f0f-9df4-1e3b0a0f7c11"
REPO = "Taller-SW-Web/G3-Chatbot-backend"


def _json(status: int, payload: dict | None = None, text: str = "") -> pc.Response:
    body = json.dumps(payload).encode("utf-8") if payload is not None else text.encode("utf-8")
    return pc.Response(status, body, {"content-type": "application/json"})


class FakeHttp:
    """Rutas exactas -> Response; registra las URLs pedidas."""

    def __init__(self, routes: dict[str, pc.Response] | None = None, error: Exception | None = None):
        self.routes = routes or {}
        self.error = error
        self.calls: list[str] = []
        self.api_keys: dict[str, str] = {}
        self.keyed_calls: list[tuple[str, str]] = []

    def __call__(
        self, url: str, correlation_id: str, timeout: float = 20.0, *, api_key: str = ""
    ) -> pc.Response:
        self.calls.append(url)
        self.api_keys[url] = api_key
        self.keyed_calls.append((url, api_key))
        if self.error is not None:
            raise self.error
        if url in self.routes:
            return self.routes[url]
        raise AssertionError(f"URL inesperada: {url}")


def _healthy(**overrides: pc.Response) -> FakeHttp:
    routes = {
        f"{BACKEND}/health": _json(200, {"status": "ok", "emailMode": "smtp"}),
        f"{BACKEND}/openapi.json": _json(200, {"paths": {"/health": {}}}),
        f"{BACKEND}/health/ready": _json(200, {"status": "ok", "database": "up"}),
        f"{BACKEND}{pc.CATALOG_PATH}": _json(200, {"items": [{"product_id": "p1"}]}),
        f"{BACKEND}{pc.GATEWAY_PROBE_PATH}": _json(403, {"code": "GATEWAY_REQUIRED"}),
        f"{GATEWAY}{pc.CATALOG_PATH}": _json(401, {"message": "No API key found in request"}),
        f"{FRONTEND}{pc.CATALOG_PATH}": _json(200, {"items": [{"product_id": "p1"}]}),
        f"{FRONTEND}/": pc.Response(200, b"<html>ok</html>"),
    }
    routes.update(overrides)
    return FakeHttp(routes)


def _run(http: FakeHttp, **kwargs) -> pc.Report:
    defaults = {
        "backend_url": BACKEND + "/",
        "gateway_url": GATEWAY,
        "frontend_url": FRONTEND,
        "correlation_id": CORRELATION_ID,
    }
    defaults.update(kwargs)
    return pc.run_checks(**defaults)


def _check(report: pc.Report, name: str) -> pc.Check:
    return next(check for check in report.checks if check.name == name)


def test_healthy_production_is_ok(monkeypatch) -> None:
    http = _healthy()
    monkeypatch.setattr(pc, "fetch", http)

    report = _run(http)

    assert report.verdict == "ok", [check.detail for check in report.problems]
    assert {check.name for check in report.checks} == {
        "liveness", "openapi", "readiness", "catalog", "gateway_guard",
        "gateway_key_auth", "frontend",
    }
    assert f"{BACKEND}/health" in http.calls
    assert f"{FRONTEND}/" in http.calls


def test_readiness_503_fails_the_gate(monkeypatch) -> None:
    monkeypatch.setattr(pc, "fetch", _healthy(**{
        f"{BACKEND}/health/ready": _json(503, {"status": "unavailable", "database": "down"}),
    }))

    report = pc.run_checks(backend_url=BACKEND, gateway_url=GATEWAY, mode="gate")

    readiness = _check(report, "readiness")
    assert readiness.status == pc.FAILED and readiness.blocking
    assert "database=down" in readiness.detail
    assert report.verdict == "fallido"
    assert [check.name for check in report.blocking_failures] == ["readiness"]


def test_readiness_is_read_through_the_gateway_when_direct_access_is_closed(monkeypatch) -> None:
    http = _healthy(**{
        f"{BACKEND}/health/ready": _json(403, {"code": "GATEWAY_REQUIRED"}),
        f"{GATEWAY}/health/ready": _json(200, {"status": "ok", "database": "up"}),
    })
    monkeypatch.setattr(pc, "fetch", http)

    report = _run(http)

    assert _check(report, "readiness").status == pc.OK
    assert report.verdict == "ok"


def test_openapi_is_read_through_the_gateway_when_direct_access_is_closed(monkeypatch) -> None:
    """Con la guardia activa (#283), el contrato se lee por Kong (#308)."""
    http = _healthy(**{
        f"{BACKEND}/openapi.json": _json(403, {"code": "GATEWAY_REQUIRED"}),
        f"{GATEWAY}/openapi.json": _json(200, {"paths": {"/health": {}, "/api/v1/pedidos": {}}}),
    })
    monkeypatch.setattr(pc, "fetch", http)

    report = _run(http)

    openapi = _check(report, "openapi")
    assert openapi.status == pc.OK
    assert "2 paths" in openapi.detail
    assert report.verdict == "ok"


DUMMY_API_KEY = "test-key-not-secret"


def _closed_backend() -> FakeHttp:
    """Backend directo cerrado (#283): el catálogo solo se lee por el gateway."""
    return _healthy(**{
        f"{BACKEND}{pc.CATALOG_PATH}": _json(403, {"code": "GATEWAY_REQUIRED"}),
        f"{GATEWAY}{pc.CATALOG_PATH}": _json(200, {"items": [{"product_id": "p1"}]}),
    })


def test_api_key_is_sent_only_to_the_gateway(monkeypatch) -> None:
    monkeypatch.setenv("GATEWAY_API_KEY", DUMMY_API_KEY)
    http = _closed_backend()
    monkeypatch.setattr(pc, "fetch", http)

    report = _run(http)

    assert _check(report, "catalog").status == pc.OK
    assert (f"{GATEWAY}{pc.CATALOG_PATH}", DUMMY_API_KEY) in http.keyed_calls
    for url, key in http.keyed_calls:
        if not url.startswith(GATEWAY):
            assert key == "", url


def test_api_key_is_not_sent_when_unset(monkeypatch) -> None:
    monkeypatch.delenv("GATEWAY_API_KEY", raising=False)
    http = _closed_backend()
    monkeypatch.setattr(pc, "fetch", http)

    _run(http)

    assert set(http.api_keys.values()) == {""}


def test_api_key_never_appears_in_report_or_summary(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("GATEWAY_API_KEY", DUMMY_API_KEY)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(pc, "fetch", _closed_backend())
    report_path = tmp_path / "report.json"

    code = pc.main([
        "verify", "--mode", "monitor", "--backend-url", BACKEND,
        "--gateway-url", GATEWAY, "--frontend-url", FRONTEND, "--report", str(report_path),
    ])

    captured = capsys.readouterr()
    assert code == 0
    for output in (captured.out, captured.err, summary.read_text("utf-8"), report_path.read_text("utf-8")):
        assert DUMMY_API_KEY not in output


def test_fetch_adds_apikey_header_only_when_given(monkeypatch) -> None:
    seen: list[dict[str, str]] = []

    class _Resp:
        status = 200
        headers: dict[str, str] = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(request, timeout):
        seen.append({k.lower(): v for k, v in request.header_items()})
        return _Resp()

    monkeypatch.setattr(pc.urllib.request, "urlopen", fake_urlopen)

    pc.fetch(f"{GATEWAY}/x", CORRELATION_ID, api_key=DUMMY_API_KEY)
    pc.fetch(f"{GATEWAY}/x", CORRELATION_ID)

    assert seen[0]["apikey"] == DUMMY_API_KEY
    assert "apikey" not in seen[1]


def test_catalog_outage_alerts_but_never_blocks_the_deployment(monkeypatch) -> None:
    """Un G6 caído es una dependencia: alerta, no gate (#298)."""
    monkeypatch.setattr(pc, "fetch", _healthy(**{
        f"{BACKEND}{pc.CATALOG_PATH}": _json(503, {"code": "SERVICIO_NO_DISPONIBLE"}),
    }))

    report = pc.run_checks(backend_url=BACKEND, gateway_url=GATEWAY, mode="gate")

    catalog = _check(report, "catalog")
    assert catalog.status == pc.FAILED and not catalog.blocking
    assert report.verdict == "degradado"
    assert report.blocking_failures == []
    assert "catalog" in pc.render_issue(report)


def test_gateway_guard_pending_is_a_warning_not_a_failure(monkeypatch) -> None:
    monkeypatch.setattr(pc, "fetch", _healthy(**{
        f"{BACKEND}{pc.GATEWAY_PROBE_PATH}": _json(401, {"code": "NO_AUTORIZADO"}),
    }))

    report = pc.run_checks(backend_url=BACKEND)

    assert _check(report, "gateway_guard").status == pc.WARN
    assert report.verdict == "degradado"
    assert report.blocking_failures == []


def test_gateway_guard_open_backend_fails_the_gate(monkeypatch) -> None:
    monkeypatch.setattr(pc, "fetch", _healthy(**{
        f"{BACKEND}{pc.GATEWAY_PROBE_PATH}": _json(200, {"clienteId": "x"}),
    }))

    report = pc.run_checks(backend_url=BACKEND)

    assert report.verdict == "fallido"
    assert [check.name for check in report.blocking_failures] == ["gateway_guard"]


def test_unreachable_backend_is_a_blocking_failure(monkeypatch) -> None:
    monkeypatch.setattr(pc, "fetch", FakeHttp(error=URLError("connection refused")))

    report = pc.run_checks(backend_url=BACKEND, gateway_url=GATEWAY, mode="gate")

    assert {check.status for check in report.checks} == {pc.FAILED}
    assert "sin respuesta" in report.checks[0].detail
    assert report.verdict == "fallido"


def test_failed_railway_deployment_is_reported_without_http_probes(monkeypatch) -> None:
    http = FakeHttp()
    monkeypatch.setattr(pc, "fetch", http)

    report = pc.run_checks(backend_url=BACKEND, deployment_state="failure")

    assert [check.name for check in report.checks] == ["deployment"]
    assert report.verdict == "fallido"
    assert http.calls == []


def test_monitor_mode_never_fails_the_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pc, "fetch", _healthy(**{
        f"{BACKEND}/health/ready": _json(503, {"status": "unavailable", "database": "down"}),
    }))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    report_path = tmp_path / "production.json"

    code = pc.main([
        "verify", "--mode", "monitor",
        "--backend-url", BACKEND,
        "--frontend-url", FRONTEND,
        "--report", str(report_path),
    ])

    assert code == 0
    report = pc.load_report(report_path)
    assert report.mode == "monitor"
    assert report.verdict == "degradado"
    assert "Verificación de producción" in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_gate_mode_returns_1_only_for_blocking_failures(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    http = _healthy(**{
        f"{BACKEND}{pc.CATALOG_PATH}": _json(503, {"code": "SERVICIO_NO_DISPONIBLE"}),
    })
    monkeypatch.setattr(pc, "fetch", http)

    catalog_only = pc.main([
        "verify", "--mode", "gate",
        "--backend-url", BACKEND, "--frontend-url", FRONTEND,
        "--report", str(tmp_path / "catalog.json"),
    ])
    assert catalog_only == 0, "un fallo de G6 no puede bloquear el despliegue"

    http.routes[f"{BACKEND}/health/ready"] = _json(503, {"database": "down"})
    readiness = pc.main([
        "verify", "--mode", "gate",
        "--backend-url", BACKEND, "--frontend-url", FRONTEND,
        "--report", str(tmp_path / "readiness.json"),
    ])
    assert readiness == 1


def test_checks_subset_warms_only_the_catalog(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setattr(pc, "fetch", _healthy())
    report_path = tmp_path / "warmup.json"

    code = pc.main([
        "verify", "--mode", "monitor", "--checks", "catalog",
        "--backend-url", BACKEND,
        "--report", str(report_path),
    ])

    assert code == 0
    assert [check.name for check in pc.load_report(report_path).checks] == ["catalog"]


# -- Issue de alerta (idempotente, con GITHUB_TOKEN) ----------------------------

class FakeApi:
    def __init__(self, issues: list[dict] | None = None, create_status: int = 201):
        self.issues = issues or []
        self.create_status = create_status
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, method, url, token, payload=None):
        self.calls.append((method, url, payload))
        if method == "GET" and "/issues?" in url:
            return 200, self.issues
        if method == "POST" and url.endswith("/issues"):
            if "labels" in (payload or {}) and self.create_status != 201:
                return self.create_status, {"message": "label not found"}
            return self.create_status, {"number": 7}
        if method == "PATCH" and "/issues/" in url and "/comments" not in url:
            return 200, {"number": 7}
        if method == "POST" and url.endswith("/comments"):
            return 201, {"id": 1}
        return 404, {}


def _report(tmp_path: Path, *, verdict: str) -> Path:
    checks = [] if verdict == "ok" else [pc.Check("catalog", pc.FAILED, "HTTP 503", blocking=False)]
    report = pc.Report(
        mode="monitor",
        verdict=verdict,
        correlation_id=CORRELATION_ID,
        generated_at="2026-11-29T12:00:00Z",
        checks=checks,
        run_url="https://github.com/o/r/actions/runs/1",
        commit="abc1234",
    )
    path = tmp_path / "production.json"
    pc.write_report(report, path)
    return path


def test_alert_creates_one_issue_with_marker_and_correlation(tmp_path, monkeypatch) -> None:
    api = FakeApi()
    monkeypatch.setattr(pc, "_request_json", api)
    monkeypatch.setenv("GITHUB_TOKEN", "token")

    assert pc.main(["alert", "--repo", REPO, "--report", str(_report(tmp_path, verdict="degradado"))]) == 0

    created = [payload for method, url, payload in api.calls if method == "POST" and url.endswith("/issues")]
    assert created and created[0]["title"] == pc.ALERT_TITLE
    assert pc.ALERT_MARKER in created[0]["body"]
    assert CORRELATION_ID in created[0]["body"]
    assert "HTTP 503" in created[0]["body"]


def test_alert_updates_the_open_issue_instead_of_duplicating(tmp_path, monkeypatch) -> None:
    api = FakeApi(issues=[{"number": 42, "body": f"{pc.ALERT_MARKER}\nprevio"}])
    monkeypatch.setattr(pc, "_request_json", api)
    monkeypatch.setenv("GITHUB_TOKEN", "token")

    pc.main(["alert", "--repo", REPO, "--report", str(_report(tmp_path, verdict="degradado"))])

    assert not [call for call in api.calls if call[0] == "POST" and call[1].endswith("/issues")]
    patch = [payload for method, url, payload in api.calls if method == "PATCH"]
    assert patch and "catalog" in patch[0]["body"]


def test_alert_retries_without_label_when_the_label_does_not_exist(tmp_path, monkeypatch) -> None:
    api = FakeApi(create_status=422)
    monkeypatch.setattr(pc, "_request_json", api)
    monkeypatch.setenv("GITHUB_TOKEN", "token")

    pc.main(["alert", "--repo", REPO, "--report", str(_report(tmp_path, verdict="degradado"))])

    created = [payload for method, url, payload in api.calls if method == "POST" and url.endswith("/issues")]
    assert len(created) == 2 and "labels" not in created[1]
    assert created[0]["title"] == created[1]["title"]


def test_alert_closes_the_issue_when_production_recovers(tmp_path, monkeypatch) -> None:
    api = FakeApi(issues=[{"number": 42, "body": f"{pc.ALERT_MARKER}\nprevio"}])
    monkeypatch.setattr(pc, "_request_json", api)
    monkeypatch.setenv("GITHUB_TOKEN", "token")

    pc.main(["alert", "--repo", REPO, "--report", str(_report(tmp_path, verdict="ok"))])

    patch = [payload for method, url, payload in api.calls if method == "PATCH"]
    assert patch and patch[0]["state"] == "closed"
    assert any(method == "POST" and url.endswith("/comments") for method, url, _ in api.calls)


def test_warmup_never_closes_an_alert_it_did_not_verify(tmp_path, monkeypatch) -> None:
    api = FakeApi(issues=[{"number": 42, "body": f"{pc.ALERT_MARKER}\nprevio"}])
    monkeypatch.setattr(pc, "_request_json", api)
    monkeypatch.setenv("GITHUB_TOKEN", "token")

    pc.main([
        "alert", "--repo", REPO, "--no-close-on-ok",
        "--report", str(_report(tmp_path, verdict="ok")),
    ])

    assert not [call for call in api.calls if call[0] == "PATCH"]


def test_alert_without_token_or_report_never_fails(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert pc.main(["alert", "--report", str(tmp_path / "missing.json")]) == 0
    assert "Sin reporte" in capsys.readouterr().out

    monkeypatch.setenv("GITHUB_TOKEN", "")
    assert pc.main(["alert", "--repo", REPO, "--report", str(_report(tmp_path, verdict="degradado"))]) == 0
    assert "Sin GITHUB_TOKEN" in capsys.readouterr().out


def test_alert_survives_an_api_failure(tmp_path, monkeypatch, capsys) -> None:
    def boom(*_args, **_kwargs):
        raise RuntimeError("API caida")

    monkeypatch.setattr(pc, "_request_json", boom)
    monkeypatch.setenv("GITHUB_TOKEN", "token")

    assert pc.main(["alert", "--repo", REPO, "--report", str(_report(tmp_path, verdict="degradado"))]) == 0
    assert "No se pudo publicar la alerta" in capsys.readouterr().out


def test_report_round_trip_and_unknown_checks(tmp_path) -> None:
    path = _report(tmp_path, verdict="degradado")
    assert pc.load_report(path).verdict == "degradado"
    assert json.loads(path.read_text(encoding="utf-8"))["checks"][0]["name"] == "catalog"

    with pytest.raises(SystemExit):
        pc.main(["verify", "--checks", "health", "--backend-url", BACKEND])
