"""Verificación post-despliegue y monitoreo de producción, sin secretos nuevos (#285, #297, #298).

Dos modos, un mismo reporte JSON:

- ``gate``: es la verificación post-despliegue. Solo los checks propios del
  despliegue (liveness, OpenAPI, readiness con la base de datos, guardia del
  gateway) fallan el run. Un fallo de una dependencia externa (catálogo/G6,
  frontend) queda como ``warn``: alerta, pero no bloquea el despliegue ni
  envenena los check suites del commit.
- ``monitor``: es el smoke/keep-alive programado. Ningún check falla el run;
  todo se reporta en el job summary y en la issue de alerta, para que Railway
  ("Wait for CI") no confunda monitoreo con CI (#298).

El subcomando ``alert`` abre/actualiza una única issue con ``GITHUB_TOKEN``
(no requiere secretos nuevos) y la cierra cuando la producción se recupera.
Nunca falla el workflow: una alerta rota no puede tumbar el gate.

Solo biblioteca estándar: el keep-alive corre cada 5 minutos y no instala
dependencias. ``verify`` sale con 1 únicamente en modo ``gate`` y solo por
checks bloqueantes.

Uso::

    python3 scripts/ci/production_checks.py verify --mode gate \\
        --backend-url https://backend --gateway-url https://gateway \\
        --report "$RUNNER_TEMP/production.json"
    python3 scripts/ci/production_checks.py alert --report "$RUNNER_TEMP/production.json"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

ALERT_MARKER = "<!-- g3-production-alert -->"
ALERT_LABEL = "monitoreo-produccion"
ALERT_TITLE = "[monitoreo] Producción del canal Chatbot degradada"
MAX_ISSUE_PAGES = 3
USER_AGENT = "g3-chatbot-production-checks"

OK = "ok"
WARN = "warn"
FAILED = "failed"
BAD_STATES = {WARN, FAILED}

GATEWAY_REQUIRED = "GATEWAY_REQUIRED"
GATEWAY_API_KEY_ENV = "GATEWAY_API_KEY"
GATEWAY_API_KEY_HEADER = "apikey"
CATALOG_PATH = "/api/v1/catalogo/productos?pagina=1&tamanio=1"
GATEWAY_PROBE_PATH = "/api/v1/sesion/perfil"
CHECK_NAMES = ("deployment", "liveness", "openapi", "readiness", "catalog", "gateway_guard", "gateway_key_auth", "frontend")


@dataclass(frozen=True)
class Check:
    """Resultado de un chequeo.

    ``blocking`` marca los checks propios del despliegue: en modo ``gate`` un
    ``failed`` bloqueante devuelve exit code 1. Una dependencia externa
    (``blocking=False``) solo alerta.
    """

    name: str
    status: str
    detail: str
    blocking: bool = True

    @property
    def failed(self) -> bool:
        return self.status == FAILED


@dataclass
class Report:
    mode: str
    verdict: str
    correlation_id: str
    generated_at: str
    checks: list[Check] = field(default_factory=list)
    run_url: str = ""
    commit: str = ""
    deployment_state: str = ""

    @property
    def problems(self) -> list[Check]:
        return [check for check in self.checks if check.status in BAD_STATES]

    @property
    def blocking_failures(self) -> list[Check]:
        return [check for check in self.checks if check.failed and check.blocking]


@dataclass(frozen=True)
class Response:
    """Respuesta HTTP mínima: status, cuerpo y cabeceras."""

    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except (ValueError, TypeError):
            return None


def fetch(
    url: str, correlation_id: str, timeout: float = 20.0, *, api_key: str = ""
) -> Response:
    """GET sin redirecciones; un 4xx/5xx se devuelve, un fallo de red se propaga.

    ``api_key`` se envía como cabecera ``apikey`` (key-auth del gateway, #364);
    solo se pasa en las peticiones al gateway y nunca se registra.
    """
    headers = {
        "X-Correlation-Id": correlation_id,
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    }
    if api_key:
        headers[GATEWAY_API_KEY_HEADER] = api_key
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return Response(response.status, response.read(), dict(response.headers))
    except urllib.error.HTTPError as error:
        return Response(error.code, error.read(), dict(error.headers or {}))


def verdict_of(checks: list[Check], mode: str) -> str:
    if any(check.failed and check.blocking for check in checks):
        return "fallido" if mode == "gate" else "degradado"
    if any(check.status in BAD_STATES for check in checks):
        return "degradado"
    return "ok"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip(url: str | None) -> str:
    return (url or "").rstrip("/")


def _code(response: Response) -> str:
    body = response.json()
    return str(body.get("code", "")) if isinstance(body, dict) else ""


def _detail(response: Response) -> str:
    text = response.text.strip().replace("\n", " ")
    return f"HTTP {response.status}" + (f": {text[:180]}" if text else "")


def _check_liveness(backend: str, correlation_id: str) -> Check:
    response = fetch(f"{backend}/health", correlation_id)
    body = response.json()
    status = body.get("status") if isinstance(body, dict) else None
    if response.status != 200:
        return Check("liveness", FAILED, _detail(response))
    if status != "ok":
        return Check("liveness", FAILED, f"status={status or 'desconocido'} (degradado)")
    return Check("liveness", OK, "GET /health -> 200 status=ok")


def _check_openapi(backend: str, gateway: str, correlation_id: str) -> Check:
    # Con `GATEWAY_SHARED_SECRET` activo (#283), `/openapi.json` directo es 403;
    # el gateway publica la misma ruta y la guardia no se relaja (#308).
    response = _public_read(backend, gateway, "/openapi.json", correlation_id)
    body = response.json()
    paths = len(body.get("paths", {})) if isinstance(body, dict) else 0
    if response.status != 200 or paths == 0:
        return Check("openapi", FAILED, f"{_detail(response)} paths={paths}")
    return Check("openapi", OK, f"{paths} paths publicados")


def _public_read(backend: str, gateway: str, path: str, correlation_id: str) -> Response:
    """Lectura pública: directa al backend y, si la guardia la cierra, por Kong.

    Con ``GATEWAY_SHARED_SECRET`` activo (#283) el backend directo responde
    ``403 GATEWAY_REQUIRED``; la ruta pública es el gateway. Así la verificación
    funciona antes y después de cerrar el acceso directo.
    """
    response = fetch(f"{backend}{path}", correlation_id)
    if response.status == 403 and _code(response) == GATEWAY_REQUIRED and gateway:
        # key-auth del gateway (#364): la clave solo viaja hacia Kong.
        return fetch(
            f"{gateway}{path}", correlation_id, api_key=os.getenv(GATEWAY_API_KEY_ENV, "")
        )
    return response


def _check_readiness(backend: str, gateway: str, correlation_id: str) -> Check:
    response = _public_read(backend, gateway, "/health/ready", correlation_id)
    body = response.json()
    if response.status != 200:
        detail = _detail(response)
        if isinstance(body, dict) and body.get("database"):
            detail = f"{detail} database={body['database']}"
        return Check("readiness", FAILED, detail)
    status = body.get("status") if isinstance(body, dict) else None
    database = body.get("database") if isinstance(body, dict) else None
    if status != "ok" or database != "up":
        return Check("readiness", FAILED, f"status={status} database={database}")
    return Check("readiness", OK, "GET /health/ready -> 200 database=up")


def _check_catalog(backend: str, gateway: str, frontend: str, correlation_id: str) -> Check:
    response = _public_read(backend, gateway, CATALOG_PATH, correlation_id)
    if response.status in (401, 403) and frontend:
        # Sin GATEWAY_API_KEY el proxy del frontend ya tiene la key y mantiene
        # G6 caliente sin debilitar el check de key-auth (#355).
        response = fetch(f"{frontend}{CATALOG_PATH}", correlation_id)
    body = response.json()
    items = body.get("items") if isinstance(body, dict) else None
    if response.status != 200 or not isinstance(items, list):
        # G6 es una dependencia externa: alerta, nunca bloquea el despliegue (#298).
        return Check("catalog", FAILED, _detail(response), blocking=False)
    return Check("catalog", OK, f"{len(items)} producto(s) en la primera página", blocking=False)


def _check_gateway_key_auth(gateway: str, correlation_id: str) -> Check:
    """Key-auth presente sin necesitar la clave: sin ``apikey`` debe ser 401 (#364)."""
    if not gateway:
        return Check("gateway_key_auth", FAILED, "gateway no configurado", blocking=False)
    response = fetch(f"{gateway}{CATALOG_PATH}", correlation_id)
    if response.status == 401:
        return Check("gateway_key_auth", OK, "sin apikey -> 401 (key-auth activo)", blocking=False)
    return Check(
        "gateway_key_auth",
        FAILED,
        f"sin apikey debería ser 401; {_detail(response)}",
        blocking=False,
    )


def _check_gateway_guard(backend: str, correlation_id: str) -> Check:
    response = fetch(f"{backend}{GATEWAY_PROBE_PATH}", correlation_id)
    if response.status == 403 and _code(response) == GATEWAY_REQUIRED:
        return Check("gateway_guard", OK, "el backend directo responde 403 GATEWAY_REQUIRED")
    if response.status == 401:
        # #283 aún no está configurado en Railway: el acceso directo sigue
        # abierto, pero la ruta exige sesión. Se avisa, no se bloquea.
        return Check(
            "gateway_guard",
            WARN,
            "el backend directo responde 401: guardia del gateway sin configurar (#283)",
        )
    return Check("gateway_guard", FAILED, _detail(response))


def _check_frontend(frontend: str, correlation_id: str) -> Check:
    response = fetch(f"{frontend}/", correlation_id)
    if response.status != 200:
        return Check("frontend", FAILED, _detail(response), blocking=False)
    return Check("frontend", OK, "GET / -> 200", blocking=False)


def _check_deployment(state: str) -> Check | None:
    if not state or state == "success":
        return None
    return Check("deployment", FAILED, f"Railway terminó el despliegue en '{state}'")


_SAFE_ERRORS = (urllib.error.URLError, TimeoutError, OSError)


def run_checks(
    *,
    backend_url: str,
    gateway_url: str = "",
    frontend_url: str = "",
    deployment_state: str = "",
    mode: str = "gate",
    correlation_id: str | None = None,
    names: set[str] | None = None,
) -> Report:
    """Ejecuta los chequeos y devuelve el reporte; nunca lanza por fallos remotos."""
    backend, gateway, frontend = _strip(backend_url), _strip(gateway_url), _strip(frontend_url)
    correlation_id = correlation_id or str(uuid.uuid4())

    def wanted(name: str) -> bool:
        return names is None or name in names

    def guarded(name: str, probe, *, blocking: bool = True) -> Check:
        try:
            return probe()
        except _SAFE_ERRORS as error:
            return Check(name, FAILED, f"sin respuesta: {type(error).__name__}", blocking=blocking)

    checks: list[Check] = []
    deployment = _check_deployment(deployment_state) if wanted("deployment") else None
    if deployment is not None:
        checks.append(deployment)
    else:
        probes = {
            "liveness": lambda: _check_liveness(backend, correlation_id),
            "openapi": lambda: _check_openapi(backend, gateway, correlation_id),
            "readiness": lambda: _check_readiness(backend, gateway, correlation_id),
            "catalog": lambda: _check_catalog(backend, gateway, frontend, correlation_id),
            "gateway_guard": lambda: _check_gateway_guard(backend, correlation_id),
            "gateway_key_auth": lambda: _check_gateway_key_auth(gateway, correlation_id),
            "frontend": lambda: _check_frontend(frontend, correlation_id),
        }
        for name, probe in probes.items():
            if not wanted(name) or (name == "frontend" and not frontend):
                continue
            checks.append(guarded(name, probe, blocking=name not in {"catalog", "frontend"}))
    return Report(
        mode=mode,
        verdict=verdict_of(checks, mode),
        correlation_id=correlation_id,
        generated_at=_now(),
        checks=checks,
        run_url=_run_url(),
        commit=os.getenv("GITHUB_SHA", "")[:7],
        deployment_state=deployment_state,
    )


def _run_url() -> str:
    server = os.getenv("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    run_id = os.getenv("GITHUB_RUN_ID", "")
    return f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else ""


# -- Presentación ---------------------------------------------------------------

def render_markdown(report: Report) -> str:
    icon = {OK: "✅", WARN: "⚠️", FAILED: "❌"}
    lines = [
        f"## Verificación de producción — {report.verdict}",
        "",
        f"**Modo:** `{report.mode}` · **Correlation ID:** `{report.correlation_id}` · "
        f"**Hora:** {report.generated_at}",
    ]
    if report.run_url:
        lines.append(f"**Run:** {report.run_url}")
    if report.commit:
        lines.append(f"**Commit:** `{report.commit}`")
    lines.extend(["", "| Check | Estado | Detalle |", "|---|---|---|"])
    for check in report.checks:
        detail = check.detail.replace("|", "\\|")
        suffix = "" if check.blocking else " (dependencia)"
        lines.append(f"| `{check.name}`{suffix} | {icon.get(check.status, check.status)} {check.status} | {detail} |")
    if report.verdict != "ok":
        lines.extend([
            "",
            "Un fallo de dependencia externa (catálogo/G6, frontend) no bloquea el despliegue: "
            "abre o actualiza la issue de monitoreo (#298).",
        ])
    return "\n".join(lines) + "\n"


def render_issue(report: Report) -> str:
    lines = [
        ALERT_MARKER,
        f"## Producción degradada — {report.verdict}",
        "",
        f"**Hora:** {report.generated_at}",
        f"**Correlation ID:** `{report.correlation_id}`",
    ]
    if report.run_url:
        lines.append(f"**Run:** {report.run_url}")
    if report.commit:
        lines.append(f"**Commit:** `{report.commit}`")
    lines.extend(["", "| Check | Estado | Detalle |", "|---|---|---|"])
    for check in report.problems:
        detail = check.detail.replace("|", "\\|")
        lines.append(f"| `{check.name}` | {check.status} | {detail} |")
    if not report.problems:
        lines.append("| — | — | sin fallos registrados |")
    lines.extend([
        "",
        "Los checks de dependencia (catálogo/G6, frontend) no bloquean el despliegue; "
        "esta issue es la alerta operativa. El smoke diario la cierra cuando la verificación vuelve a `ok`.",
        "",
        "_Actualizado por `scripts/ci/production_checks.py`; no editar el marcador._",
    ])
    return "\n".join(lines) + "\n"


def write_report(report: Report, path: Path) -> None:
    payload = {**asdict(report), "checks": [asdict(check) for check in report.checks]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_report(path: Path) -> Report:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return Report(
        mode=str(payload.get("mode", "gate")),
        verdict=str(payload.get("verdict", "degradado")),
        correlation_id=str(payload.get("correlation_id", "")),
        generated_at=str(payload.get("generated_at", "")),
        checks=[Check(**check) for check in payload.get("checks", [])],
        run_url=str(payload.get("run_url", "")),
        commit=str(payload.get("commit", "")),
        deployment_state=str(payload.get("deployment_state", "")),
    )


def annotate(report: Report) -> None:
    for check in report.problems:
        blocking = check.failed and check.blocking and report.mode == "gate"
        print(f"::{'error' if blocking else 'warning'}::{check.name}: {check.detail}")


def append_summary(markdown: str) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with Path(path).open("a", encoding="utf-8") as summary:
            summary.write(markdown)
    except OSError as error:  # pragma: no cover - filesystem issue only
        print(f"::warning::No se pudo escribir el job summary: {error}")


# -- GitHub issues (sin secretos nuevos) ----------------------------------------

def _api_base() -> str:
    server = os.getenv("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    return "https://api.github.com" if server == "https://github.com" else f"{server}/api/v3"


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }


def _request_json(method: str, url: str, token: str, payload: Mapping[str, Any] | None = None) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=_headers(token))
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError) as error:
        return 0, str(error)


def find_open_alert(repo: str, token: str) -> dict[str, Any] | None:
    for page in range(1, MAX_ISSUE_PAGES + 1):
        status, payload = _request_json(
            "GET",
            f"{_api_base()}/repos/{repo}/issues?state=open&per_page=50"
            f"&labels={ALERT_LABEL}&page={page}",
            token,
        )
        if status != 200 or not isinstance(payload, list):
            return None
        for issue in payload:
            if "pull_request" in issue:
                continue
            if ALERT_MARKER in str(issue.get("body", "")):
                return issue
        if len(payload) < 50:
            return None
    return None


def upsert_alert(repo: str, token: str, body: str) -> bool:
    existing = find_open_alert(repo, token)
    if existing is not None:
        status, _ = _request_json(
            "PATCH", f"{_api_base()}/repos/{repo}/issues/{existing['number']}", token, {"body": body}
        )
        return status in {200, 201}
    create = f"{_api_base()}/repos/{repo}/issues"
    status, _ = _request_json(
        "POST", create, token, {"title": ALERT_TITLE, "body": body, "labels": [ALERT_LABEL]}
    )
    if status in {200, 201}:
        return True
    # La etiqueta puede no existir todavía: la issue importa más que la etiqueta.
    status, _ = _request_json("POST", create, token, {"title": ALERT_TITLE, "body": body})
    return status in {200, 201}


def close_alert(repo: str, token: str, run_url: str) -> bool:
    existing = find_open_alert(repo, token)
    if existing is None:
        return True
    number = existing["number"]
    comment = (
        f"{ALERT_MARKER}\n## Producción recuperada\n\n"
        "La verificación volvió a `ok`" + (f" en {run_url}." if run_url else ".")
    )
    _request_json("POST", f"{_api_base()}/repos/{repo}/issues/{number}/comments", token, {"body": comment})
    status, _ = _request_json(
        "PATCH",
        f"{_api_base()}/repos/{repo}/issues/{number}",
        token,
        {"state": "closed", "state_reason": "completed"},
    )
    return status in {200, 201}


def alert(report: Report, *, repo: str, token: str, close_on_ok: bool = True) -> bool:
    """Abre/actualiza la issue si hay problemas y la cierra si todo está ok."""
    if not repo or not token:
        print("::warning::Sin GITHUB_TOKEN o repositorio: la alerta queda en el job summary.")
        return False
    try:
        if report.verdict == "ok":
            return close_alert(repo, token, report.run_url) if close_on_ok else True
        return upsert_alert(repo, token, render_issue(report))
    except Exception as error:  # noqa: BLE001 - una alerta rota no puede tumbar el gate
        print(f"::warning::No se pudo publicar la alerta de producción: {type(error).__name__}")
        return False


# -- CLI ------------------------------------------------------------------------

def _verify(args: argparse.Namespace) -> int:
    report = run_checks(
        backend_url=args.backend_url,
        gateway_url=args.gateway_url,
        frontend_url=args.frontend_url,
        deployment_state=args.deployment_state,
        mode=args.mode,
        names=args.checks,
    )
    markdown = render_markdown(report)
    print(markdown)
    append_summary(markdown)
    annotate(report)
    if args.report:
        write_report(report, Path(args.report))
    return 1 if args.mode == "gate" and report.blocking_failures else 0


def _alert(args: argparse.Namespace) -> int:
    path = Path(args.report)
    if not path.exists():
        print(f"::notice::Sin reporte en {path}: no se toca la issue de monitoreo.")
        return 0
    alert(
        load_report(path),
        repo=args.repo or os.getenv("GITHUB_REPOSITORY", ""),
        token=os.getenv("GITHUB_TOKEN", ""),
        close_on_ok=not args.no_close_on_ok,
    )
    return 0


def _parse_checks(value: str) -> set[str] | None:
    names = {name.strip() for name in value.split(",") if name.strip()}
    unknown = names - set(CHECK_NAMES)
    if unknown:
        raise argparse.ArgumentTypeError(f"checks desconocidos: {', '.join(sorted(unknown))}")
    return names or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    verify = sub.add_parser("verify", help="ejecuta los chequeos de producción")
    verify.add_argument("--backend-url", required=True)
    verify.add_argument("--gateway-url", default="")
    verify.add_argument("--frontend-url", default="")
    verify.add_argument("--deployment-state", default="")
    verify.add_argument("--mode", choices=["gate", "monitor"], default="gate")
    verify.add_argument("--report", default="")
    verify.add_argument(
        "--checks", type=_parse_checks, default=None,
        help=f"subconjunto de {', '.join(CHECK_NAMES)}",
    )
    verify.set_defaults(handler=_verify)

    alert_parser = sub.add_parser("alert", help="abre/actualiza/cierra la issue de monitoreo")
    alert_parser.add_argument("--report", required=True)
    alert_parser.add_argument("--repo", default="")
    alert_parser.add_argument("--no-close-on-ok", action="store_true")
    alert_parser.set_defaults(handler=_alert)

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
