"""Unit tests for gateway/entrypoint.sh (dbless & Kong Konnect hybrid modes, #323)."""
from __future__ import annotations

import base64
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = REPO_ROOT / "gateway" / "entrypoint.sh"
TEMPLATE = REPO_ROOT / "gateway" / "kong.yml.template"
SH_BIN = shutil.which("sh")

pytestmark = pytest.mark.skipif(
    SH_BIN is None or os.name == "nt",
    reason="POSIX /bin/sh entrypoint tests run on Linux/CI",
)


def _make_stub_entrypoint(tmp_path: Path) -> tuple[Path, Path]:
    env_dump = tmp_path / "env_dump.txt"
    stub = tmp_path / "stub-docker-entrypoint.sh"
    stub.write_text(
        f"#!/bin/sh\nenv > '{env_dump}'\necho \"$@\" > '{tmp_path}/args.txt'\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub, env_dump


def _run_entrypoint(
    tmp_path: Path, extra_env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    stub, env_dump = _make_stub_entrypoint(tmp_path)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "KONG_RUNTIME_DIR": str(tmp_path),
        "KONG_TEMPLATE_PATH": str(TEMPLATE),
        "KONG_DOCKER_ENTRYPOINT": str(stub),
        **extra_env,
    }
    proc = subprocess.run(
        [SH_BIN or "sh", str(ENTRYPOINT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    exported: dict[str, str] = {}
    if env_dump.exists():
        for line in env_dump.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                exported[k] = v
    return proc, exported


def test_dbless_mode_renders_config_and_injects_gateway_secret(tmp_path: Path) -> None:
    proc, exported = _run_entrypoint(
        tmp_path,
        {
            "BACKEND_UPSTREAM_URL": "http://backend.railway.internal:8000",
            "GATEWAY_SHARED_SECRET": "secret-123",
            "PORT": "9000",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert exported["KONG_DATABASE"] == "off"
    assert exported["KONG_ADMIN_LISTEN"] == "off"
    assert exported["KONG_PROXY_LISTEN"] == "0.0.0.0:9000"
    assert exported["KONG_DECLARATIVE_CONFIG"] == str(tmp_path / "kong.yml")
    rendered = (tmp_path / "kong.yml").read_text(encoding="utf-8")
    rendered_lines = [line.strip() for line in rendered.splitlines()]
    assert "url: http://backend.railway.internal:8000" in rendered_lines
    assert "- 'X-Gateway-Secret:secret-123'" in rendered_lines


def test_dbless_mode_fails_closed_without_upstream_url(tmp_path: Path) -> None:
    proc, _ = _run_entrypoint(tmp_path, {"GATEWAY_MODE": "dbless"})
    assert proc.returncode != 0
    assert "BACKEND_UPSTREAM_URL" in proc.stderr


def test_konnect_mode_configures_hybrid_data_plane_from_base64_certs(tmp_path: Path) -> None:
    cert_pem = "-----BEGIN CERTIFICATE-----\nTESTCERT\n-----END CERTIFICATE-----\n"
    key_pem = "-----BEGIN PRIVATE KEY-----\nTESTKEY\n-----END PRIVATE KEY-----\n"
    proc, exported = _run_entrypoint(
        tmp_path,
        {
            "GATEWAY_MODE": "konnect",
            "KONG_CLUSTER_CONTROL_PLANE": "abc123.us.cp0.konghq.com:443",
            "KONG_CLUSTER_TELEMETRY_ENDPOINT": "abc123.us.tp0.konghq.com:443",
            "KONG_CLUSTER_CERT_B64": base64.b64encode(cert_pem.encode()).decode(),
            "KONG_CLUSTER_CERT_KEY_B64": base64.b64encode(key_pem.encode()).decode(),
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert exported["KONG_ROLE"] == "data_plane"
    assert exported["KONG_KONNECT_MODE"] == "on"
    assert exported["KONG_VITALS"] == "off"
    assert exported["KONG_CLUSTER_MTLS"] == "pki"
    assert exported["KONG_CLUSTER_SERVER_NAME"] == "abc123.us.cp0.konghq.com"
    assert exported["KONG_CLUSTER_TELEMETRY_SERVER_NAME"] == "abc123.us.tp0.konghq.com"
    assert "KONG_DECLARATIVE_CONFIG" not in exported

    cert_file = tmp_path / "cluster.crt"
    key_file = tmp_path / "cluster.key"
    assert cert_file.read_text(encoding="utf-8") == cert_pem
    assert key_file.read_text(encoding="utf-8") == key_pem
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("missing_env", "expected_error"),
    [
        ({}, "KONG_CLUSTER_CONTROL_PLANE"),
        ({"KONG_CLUSTER_CONTROL_PLANE": "cp.example:443"}, "KONG_CLUSTER_TELEMETRY_ENDPOINT"),
        (
            {
                "KONG_CLUSTER_CONTROL_PLANE": "cp.example:443",
                "KONG_CLUSTER_TELEMETRY_ENDPOINT": "tp.example:443",
            },
            "KONG_CLUSTER_CERT",
        ),
        (
            {
                "KONG_CLUSTER_CONTROL_PLANE": "cp.example:443",
                "KONG_CLUSTER_TELEMETRY_ENDPOINT": "tp.example:443",
                "KONG_CLUSTER_CERT": "CERT",
            },
            "KONG_CLUSTER_CERT_KEY",
        ),
    ],
)
def test_konnect_mode_fails_closed_when_required_vars_missing(
    tmp_path: Path, missing_env: dict[str, str], expected_error: str
) -> None:
    proc, _ = _run_entrypoint(tmp_path, {"GATEWAY_MODE": "konnect", **missing_env})
    assert proc.returncode != 0
    assert expected_error in proc.stderr


def test_invalid_gateway_mode_fails_closed(tmp_path: Path) -> None:
    proc, _ = _run_entrypoint(tmp_path, {"GATEWAY_MODE": "unknown"})
    assert proc.returncode != 0
    assert "GATEWAY_MODE" in proc.stderr
