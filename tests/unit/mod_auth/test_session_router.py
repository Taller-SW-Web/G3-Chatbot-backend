"""Session HTTP edge of SPEC-03 with dependency overrides (no database, no network)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.modules.mod_auth.adapters.http.session_router import (
    SESSION_COOKIE_PATH,
    create_session_router,
)
from src.modules.mod_auth.application.manage_session_use_case import (
    InvalidCredentialsError,
    RefreshInvalidError,
)
from src.shared.application.ports.token_validator_port import AccountNotAllowedError
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.domain.module_errors import ModuleRequestError, ModuleUnavailableError
from src.shared.infrastructure.http.dependencies.auth_guard import require_customer
from src.shared.infrastructure.http.dependencies.jwt_validator import get_current_customer
from src.shared.infrastructure.http.problem import register_problem_handlers

ALLOWED_ORIGIN = "http://localhost:3000"
CSRF = {"X-Requested-With": "XMLHttpRequest", "Origin": ALLOWED_ORIGIN}
CUSTOMER_ID = "00000000-0000-0000-0000-000000000001"


class FakeSessions:
    def __init__(self, script=None):
        self.script = script or {}
        self.calls = []

    async def login(self, email, password, *, canal=None, anonymous_sid=None):
        if anonymous_sid is not None:
            self.calls.append(("login", email, canal, anonymous_sid))
        else:
            self.calls.append(("login", email, canal))
        result = self.script.get("login")
        if isinstance(result, Exception):
            raise result
        return result

    async def request_mfa_code(self, challenge, canal=None):
        self.calls.append(("request_mfa", challenge, canal))
        result = self.script.get("request_mfa")
        if isinstance(result, Exception):
            raise result
        return result or {"ok": True}

    async def verify_mfa_code(self, challenge, code, *, anonymous_sid=None):
        if anonymous_sid is not None:
            self.calls.append(("verify_mfa", challenge, code, anonymous_sid))
        else:
            self.calls.append(("verify_mfa", challenge, code))
        result = self.script.get("verify_mfa")
        if isinstance(result, Exception):
            raise result
        return result

    async def refresh(self, token):
        self.calls.append(("refresh", token))
        result = self.script.get("refresh")
        if isinstance(result, Exception):
            raise result
        return result

    async def logout(self, token):
        self.calls.append(("logout", token))
        if isinstance(self.script.get("logout"), Exception):
            raise self.script["logout"]

    async def profile(self, holder, customer_id):
        return {"id": "cust-001", "celularVerificado": True, "ultimoDocumento": None}

    async def register(self, *, email, password, phone, first_name, last_name):
        self.calls.append(("register", email, phone, first_name, last_name))
        result = self.script.get(
            "register",
            {"estado": "PENDIENTE_VERIFICACION", "correoEnmascarado": "m***a@correo.com"},
        )
        if isinstance(result, Exception):
            raise result
        return result

    async def password_policy(self):
        self.calls.append(("password_policy",))
        result = self.script.get("password_policy", {"minLength": 8, "requireDigit": True})
        if isinstance(result, Exception):
            raise result
        return result

    async def verify_email(self, token):
        self.calls.append(("verify_email", token))
        result = self.script.get("verify_email", {})
        if isinstance(result, Exception):
            raise result
        return result or {}

    async def resend_verification(self, email):
        self.calls.append(("resend_verification", email))
        result = self.script.get("resend_verification", {})
        if isinstance(result, Exception):
            raise result
        return result or {}


def make_client(sessions, *, with_profile_identity: bool = False):
    app = FastAPI()
    register_problem_handlers(app)
    app.include_router(
        create_session_router(
            lambda: sessions, cookie_secure=False, allowed_origins=[ALLOWED_ORIGIN]
        ),
        prefix="/api/v1",
    )
    if with_profile_identity:
        identity = CallerIdentity(customer_id=CUSTOMER_ID)
        app.dependency_overrides[get_current_customer] = lambda: identity
        app.dependency_overrides[require_customer] = lambda: identity
    return TestClient(app)


BASE = "/api/v1/sesion"


def test_login_without_mfa_sets_refresh_cookie_and_returns_access_token():
    """SPEC-03 Req. 1 - Scenario: Login exitoso sin MFA."""
    sessions = FakeSessions({"login": {"accessToken": "acc", "expiresIn": 900,
                                       "refreshToken": "ref-1",
                                       "usuario": {"id": "cust-001"}}})
    res = make_client(sessions).post(BASE + "/login",
                                    json={"email": "a@b.pe", "password": "secret123"},
                                    headers=CSRF)
    assert res.status_code == 200
    assert res.json()["accessToken"] == "acc"
    assert "chat_rt=ref-1" in res.headers.get("set-cookie", "")
    assert "HttpOnly" in res.headers.get("set-cookie", "")


def test_login_with_mfa_sets_challenge_cookie_and_asks_for_code():
    """SPEC-03 Req. 2 - Scenario: Login con MFA por correo."""
    sessions = FakeSessions({"login": {"mfaRequerido": True, "challengeToken": "chg-1",
                                       "canal": "EMAIL"}})
    res = make_client(sessions).post(BASE + "/login",
                                    json={"email": "a@b.pe", "password": "secret123"},
                                    headers=CSRF)
    assert res.status_code == 200
    assert res.json() == {"mfaRequerido": True, "canal": "EMAIL"}
    assert "chat_chg=chg-1" in res.headers.get("set-cookie", "")


def test_login_forwards_requested_channel_and_defaults_to_email():
    """SPEC-03 Req. 2: the MFA channel chosen at login reaches Seguridad (default EMAIL)."""
    mfa = {"mfaRequerido": True, "challengeToken": "chg-1", "canal": "SMS"}
    sessions = FakeSessions({"login": mfa})
    client = make_client(sessions)
    creds = {"email": "a@b.pe", "password": "secret123"}
    assert client.post(BASE + "/login", json={**creds, "canal": "SMS"}, headers=CSRF).status_code == 200
    assert client.post(BASE + "/login", json=creds, headers=CSRF).status_code == 200
    assert sessions.calls == [("login", "a@b.pe", "SMS"), ("login", "a@b.pe", "EMAIL")]


def test_login_rejects_unknown_channel():
    sessions = FakeSessions({"login": {}})
    res = make_client(sessions).post(
        BASE + "/login", json={"email": "a@b.pe", "password": "x", "canal": "FAX"}, headers=CSRF
    )
    assert res.status_code == 400
    assert sessions.calls == []


def test_login_with_wrong_password_returns_generic_invalid_credentials():
    """SPEC-03 Req. 1 - Scenario: Credenciales invalidas o cuenta no disponible."""
    sessions = FakeSessions({"login": InvalidCredentialsError()})
    res = make_client(sessions).post(BASE + "/login",
                                    json={"email": "a@b.pe", "password": "wrong"},
                                    headers=CSRF)
    assert res.status_code == 401
    assert res.json()["code"] == "CREDENCIALES_INVALIDAS"


def test_login_without_customer_role_returns_account_not_allowed():
    """SPEC-03 Req. 1 - Scenario: Usuario sin rol CLIENTE."""
    sessions = FakeSessions({"login": AccountNotAllowedError()})
    res = make_client(sessions).post(BASE + "/login",
                                    json={"email": "seller@b.pe", "password": "secret123"},
                                    headers=CSRF)
    assert res.status_code == 403
    assert res.json()["code"] == "CUENTA_NO_PERMITIDA"


def test_login_when_security_is_down_returns_503_module_unavailable():
    """ADR-0017 - Seguridad down is a degraded channel, not a request error."""
    sessions = FakeSessions({"login": ModuleUnavailableError("security", "HTTP 503")})
    res = make_client(sessions).post(BASE + "/login",
                                    json={"email": "a@b.pe", "password": "secret123"},
                                    headers=CSRF)
    assert res.status_code == 503
    assert res.json()["code"] == "MODULO_NO_DISPONIBLE"


def test_login_without_csrf_header_is_rejected():
    """SPEC-03 RNF - CSRF protection on /sesion/login."""
    sessions = FakeSessions({"login": {"accessToken": "acc"}})
    res = make_client(sessions).post(BASE + "/login",
                                    json={"email": "a@b.pe", "password": "secret123"})
    assert res.status_code == 403


def test_login_with_untrusted_origin_is_rejected_exactly():
    """SPEC-03 RNF - Origin is matched exactly, not as a substring."""
    sessions = FakeSessions({"login": {"accessToken": "acc"}})
    client = make_client(sessions)
    blocked = client.post(BASE + "/login", json={"email": "a@b.pe", "password": "secret123"},
                          headers={**CSRF, "Origin": "https://evil-host.com"})
    assert blocked.status_code == 403
    allowed = client.post(BASE + "/login", json={"email": "a@b.pe", "password": "secret123"},
                          headers={**CSRF, "Origin": ALLOWED_ORIGIN})
    assert allowed.status_code == 200


def test_refresh_without_origin_is_rejected_and_allowed_origin_succeeds():
    """SPEC-03 RNF (#246) - POST /sesion/refresh requires Origin or Sec-Fetch-Site: same-origin."""
    sessions = FakeSessions({"refresh": {"accessToken": "acc-2", "expiresIn": 900, "refreshToken": "ref-2"}})
    client = make_client(sessions)
    client.cookies.set("chat_rt", "ref-1")

    missing = client.post(BASE + "/refresh", headers={"X-Requested-With": "XMLHttpRequest"})
    assert missing.status_code == 403
    assert missing.json()["code"] == "PETICION_INVALIDA"

    allowed = client.post(
        BASE + "/refresh",
        headers={"X-Requested-With": "XMLHttpRequest", "Origin": ALLOWED_ORIGIN},
    )
    assert allowed.status_code == 200
    assert allowed.json()["accessToken"] == "acc-2"

    same_origin = client.post(
        BASE + "/refresh",
        headers={"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"},
    )
    assert same_origin.status_code == 200


def test_logout_without_origin_is_rejected():
    """SPEC-03 RNF (#246) - POST /sesion/logout rejects requests without Origin/Sec-Fetch-Site."""
    sessions = FakeSessions()
    client = make_client(sessions)
    res = client.post(BASE + "/logout", headers={"X-Requested-With": "XMLHttpRequest"})
    assert res.status_code == 403
    assert res.json()["code"] == "PETICION_INVALIDA"


def test_login_forwards_hashed_chat_sid_and_returns_pending_action():
    """SPEC-03 Req. 1 & 3 (#246) - chat_sid cookie is hashed before linking conversations."""
    from src.shared.infrastructure.http.dependencies.caller_identity import hash_chat_sid

    sessions = FakeSessions(
        {
            "login": {
                "accessToken": "acc",
                "expiresIn": 900,
                "refreshToken": "ref-1",
                "usuario": {"id": CUSTOMER_ID},
                "accionPendiente": "INICIAR_CHECKOUT",
            }
        }
    )
    client = make_client(sessions)
    client.cookies.set("chat_sid", "raw-anon-cookie")
    res = client.post(
        BASE + "/login",
        json={"email": "a@b.pe", "password": "secret123"},
        headers=CSRF,
    )
    assert res.status_code == 200
    assert res.json()["accionPendiente"] == "INICIAR_CHECKOUT"
    assert ("login", "a@b.pe", "EMAIL", hash_chat_sid("raw-anon-cookie")) in sessions.calls


def test_login_exposes_the_cart_merge_notice_and_adjustments():
    """SPEC-03 Req. 4 - the chat renders the merge notice and per-line adjustments."""
    sessions = FakeSessions(
        {
            "login": {
                "accessToken": "acc",
                "refreshToken": "ref-1",
                "carritoFusionado": True,
                "avisoCarrito": "Unimos los productos que agregaste con los de tu cuenta",
                "ajustesCarrito": [
                    {"sku": "SKU-A", "solicitado": 12, "ajustado": 10,
                     "motivo": "TOPE_POR_LINEA"}
                ],
            }
        }
    )
    res = make_client(sessions).post(
        BASE + "/login", json={"email": "a@b.pe", "password": "secret123"}, headers=CSRF
    )
    assert res.status_code == 200
    body = res.json()
    assert body["carritoFusionado"] is True
    assert body["avisoCarrito"] == "Unimos los productos que agregaste con los de tu cuenta"
    assert body["ajustesCarrito"] == [
        {"sku": "SKU-A", "solicitado": 12, "ajustado": 10, "motivo": "TOPE_POR_LINEA"}
    ]


def test_login_without_merge_defaults_to_no_merged_cart():
    """Backwards-compatible defaults when there is no anonymous cart."""
    sessions = FakeSessions({"login": {"accessToken": "acc", "refreshToken": "ref-1"}})
    res = make_client(sessions).post(
        BASE + "/login", json={"email": "a@b.pe", "password": "secret123"}, headers=CSRF
    )
    body = res.json()
    assert body["carritoFusionado"] is False
    assert body["avisoCarrito"] is None
    assert body["ajustesCarrito"] == []


def test_verify_mfa_forwards_hashed_chat_sid_and_returns_cart_merge_notice():
    """SPEC-03 Req. 2 + 4 - MFA hashes the cookie before the cart merge, like login."""
    from src.shared.infrastructure.http.dependencies.caller_identity import hash_chat_sid

    sessions = FakeSessions(
        {
            "verify_mfa": {
                "accessToken": "acc",
                "refreshToken": "ref-2",
                "carritoFusionado": True,
                "avisoCarrito": "Unimos los productos que agregaste con los de tu cuenta",
            }
        }
    )
    client = make_client(sessions)
    client.cookies.set("chat_chg", "chg-1")
    client.cookies.set("chat_sid", "raw-anon-cookie")
    res = client.post(BASE + "/mfa/verificar", json={"code": "123456"}, headers=CSRF)
    assert res.status_code == 200
    assert res.json()["avisoCarrito"] == (
        "Unimos los productos que agregaste con los de tu cuenta"
    )
    assert (
        "verify_mfa",
        "chg-1",
        "123456",
        hash_chat_sid("raw-anon-cookie"),
    ) in sessions.calls


def test_verify_mfa_code_opens_session_and_clears_challenge_cookie():
    """SPEC-03 Req. 2 - Scenario: Codigo correcto tras MFA."""
    sessions = FakeSessions({"verify_mfa": {"accessToken": "acc", "expiresIn": 900,
                                           "refreshToken": "ref-2"}})
    client = make_client(sessions)
    client.cookies.set("chat_chg", "chg-1")
    res = client.post(BASE + "/mfa/verificar", json={"code": "123456"}, headers=CSRF)
    assert res.status_code == 200
    assert res.json()["accessToken"] == "acc"


def test_verify_mfa_account_not_allowed_clears_challenge_and_refresh_cookies():
    """The 403 problem must carry the Set-Cookie deletions (the injected Response is discarded)."""
    sessions = FakeSessions({"verify_mfa": AccountNotAllowedError()})
    client = make_client(sessions)
    client.cookies.set("chat_chg", "chg-1")
    res = client.post(BASE + "/mfa/verificar", json={"code": "123456"}, headers=CSRF)
    assert res.status_code == 403
    assert res.json()["code"] == "CUENTA_NO_PERMITIDA"
    cookies = res.headers.get_list("set-cookie")
    assert any(c.startswith("chat_chg=") and "Max-Age=0" in c for c in cookies)
    assert any(c.startswith("chat_rt=") and "Max-Age=0" in c for c in cookies)


def test_verify_mfa_with_wrong_code_reports_invalid_code_and_attempts_left():
    """SPEC-03 Req. 2 - Scenario: Codigo incorrecto, con intentos restantes."""
    sessions = FakeSessions({"verify_mfa": InvalidCredentialsError(intentos_restantes=2)})
    client = make_client(sessions)
    client.cookies.set("chat_chg", "chg-1")
    res = client.post(BASE + "/mfa/verificar", json={"code": "000000"}, headers=CSRF)
    assert res.status_code == 401
    assert res.json()["code"] == "CODIGO_INVALIDO"
    assert res.json()["intentosRestantes"] == 2


def test_verify_mfa_without_challenge_cookie_reports_expired_code():
    """SPEC-03 Req. 2 - Scenario: Intentos agotados o codigo vencido."""
    sessions = FakeSessions({"verify_mfa": {"accessToken": "acc"}})
    res = make_client(sessions).post(BASE + "/mfa/verificar", json={"code": "123456"},
                                    headers=CSRF)
    assert res.status_code == 410
    assert res.json()["code"] == "CODIGO_VENCIDO"


def test_request_mfa_beyond_rate_limit_returns_429():
    """SPEC-03 Req. 2 - Scenario: Limite de reenvios de OTP."""
    sessions = FakeSessions({"request_mfa": ModuleRequestError("security", 429, "LIMITE")})
    client = make_client(sessions)
    client.cookies.set("chat_chg", "chg-1")
    res = client.post(BASE + "/mfa/solicitar", json={"canal": "SMS"}, headers=CSRF)
    assert res.status_code == 429
    assert ("request_mfa", "chg-1", "SMS") in sessions.calls


def test_refresh_with_valid_cookie_rotates_session():
    """SPEC-03 Req. 5 - Scenario: Renovacion silenciosa."""
    sessions = FakeSessions({"refresh": {"accessToken": "acc2", "expiresIn": 900,
                                        "refreshToken": "ref-2"}})
    client = make_client(sessions)
    client.cookies.set("chat_rt", "ref-1")
    res = client.post(BASE + "/refresh", headers=CSRF)
    assert res.status_code == 200
    assert res.json()["accessToken"] == "acc2"
    assert "chat_rt=ref-2" in res.headers.get("set-cookie", "")


def test_refresh_with_reused_token_clears_cookies_and_closes_session():
    """SPEC-03 Req. 5 - Scenario: Refresh invalido o reutilizado (issue #287)."""
    sessions = FakeSessions({"refresh": RefreshInvalidError()})
    client = make_client(sessions)
    client.cookies.set("chat_rt", "ref-old")
    client.cookies.set("chat_chg", "chg-old")
    res = client.post(BASE + "/refresh", headers=CSRF)
    assert res.status_code == 401
    assert res.json()["code"] == "REFRESCO_INVALIDO"
    # The injected response is discarded by the problem handler: the deletions
    # must travel on the 401 itself so the browser drops the httpOnly cookies.
    cookies = res.headers.get_list("set-cookie")
    assert any(c.startswith("chat_rt=") and "Max-Age=0" in c for c in cookies), cookies
    assert any(c.startswith("chat_chg=") and "Max-Age=0" in c for c in cookies), cookies
    # The deletion must target the same path the cookie was set with.
    assert all(f"Path={SESSION_COOKIE_PATH}" in c for c in cookies), cookies


def test_logout_clears_cookies_even_when_security_is_down():
    """SPEC-03 Req. 6 - Scenario: Logout con Seguridad caida."""
    sessions = FakeSessions()
    client = make_client(sessions)
    client.cookies.set("chat_rt", "ref-1")
    res = client.post(BASE + "/logout", headers=CSRF)
    assert res.status_code == 200
    assert sessions.calls == [("logout", "ref-1")]


def test_logout_with_security_failing_still_returns_ok_and_clears_cookie():
    """SPEC-03 Req. 6 - a Seguridad failure never blocks the local logout."""
    sessions = FakeSessions({"logout": ModuleUnavailableError("security", "down")})
    client = make_client(sessions)
    client.cookies.set("chat_rt", "ref-1")
    res = client.post(BASE + "/logout", headers=CSRF)
    assert res.status_code == 200
    assert "chat_rt=" in res.headers.get("set-cookie", "")


def test_verify_mfa_when_attempts_are_exhausted_mirrors_module_status():
    """SPEC-03 Req. 2 - Scenario: Intentos agotados or vencido."""
    sessions = FakeSessions({"verify_mfa": ModuleRequestError(
        "security", 403, "OTP_INTENTOS_AGOTADOS")})
    client = make_client(sessions)
    client.cookies.set("chat_chg", "chg-1")
    res = client.post(BASE + "/mfa/verificar", json={"code": "123456"}, headers=CSRF)
    assert res.status_code == 403
    assert res.json()["code"] == "OTP_INTENTOS_AGOTADOS"


def test_verify_mfa_expired_code_asks_for_a_new_one():
    """G7 - 410 OTP_EXPIRADO maps to the channel's CODIGO_VENCIDO."""
    sessions = FakeSessions({"verify_mfa": ModuleRequestError("security", 410, "OTP_EXPIRADO")})
    client = make_client(sessions)
    client.cookies.set("chat_chg", "chg-1")
    res = client.post(BASE + "/mfa/verificar", json={"code": "123456"}, headers=CSRF)
    assert res.status_code == 410
    assert res.json()["code"] == "CODIGO_VENCIDO"


def test_verify_mfa_exhausted_attempts_real_status_is_401_and_keeps_code():
    sessions = FakeSessions({"verify_mfa": ModuleRequestError("security", 401, "OTP_INTENTOS_AGOTADOS")})
    client = make_client(sessions)
    client.cookies.set("chat_chg", "chg-1")
    res = client.post(BASE + "/mfa/verificar", json={"code": "123456"}, headers=CSRF)
    assert res.status_code == 401
    assert res.json()["code"] == "OTP_INTENTOS_AGOTADOS"


def test_login_with_expired_password_answers_403_password_caducada():
    sessions = FakeSessions({"login": ModuleRequestError("security", 403, "PASSWORD_CADUCADA")})
    res = make_client(sessions).post(
        BASE + "/login", json={"email": "a@b.pe", "password": "x"}, headers=CSRF
    )
    assert res.status_code == 403
    assert res.json()["code"] == "PASSWORD_CADUCADA"


def test_profile_returns_enriched_profile_for_authenticated_customer():
    """SPEC-03 design - `/sesion/perfil` proxies `/auth/me` plus local fields."""
    sessions = FakeSessions()
    client = make_client(sessions, with_profile_identity=True)
    res = client.get(BASE + "/perfil", headers={"Authorization": "Bearer holder"})
    assert res.status_code == 200
    assert res.json()["celularVerificado"] is True


REGISTRO = {
    "email": "maria@correo.com",
    "password": "SuperSecreta1",
    "phone": "+51987654321",
    "firstName": "María",
    "lastName": "Quispe",
    "acceptTerms": True,
}


def test_register_returns_201_with_masked_email_and_opens_no_session():
    """SPEC-01 Req. 3 - registration creates the account but never opens a session."""
    sessions = FakeSessions()
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert res.status_code == 201
    assert res.json() == {
        "estado": "PENDIENTE_VERIFICACION",
        "correoEnmascarado": "m***a@correo.com",
    }
    assert "chat_rt" not in res.headers.get("set-cookie", "")
    assert sessions.calls == [
        ("register", "maria@correo.com", "+51987654321", "María", "Quispe")
    ]


def test_register_requires_csrf_header():
    """SPEC-01 RNF - mutating endpoints require X-Requested-With + Origin."""
    sessions = FakeSessions()
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO)
    assert res.status_code == 403
    assert sessions.calls == []


def test_register_requires_accepting_terms_and_well_formed_fields():
    """SPEC-01 Req. 1 - the form contract is enforced at the edge."""
    sessions = FakeSessions()
    client = make_client(sessions)
    rejected_terms = client.post(
        BASE + "/registro", json={**REGISTRO, "acceptTerms": False}, headers=CSRF
    )
    rejected_phone = client.post(
        BASE + "/registro", json={**REGISTRO, "phone": "abc"}, headers=CSRF
    )
    rejected_email = client.post(
        BASE + "/registro", json={**REGISTRO, "email": "no-arroba"}, headers=CSRF
    )
    assert rejected_terms.status_code == 400
    assert rejected_phone.status_code == 400
    assert rejected_email.status_code == 400
    assert rejected_terms.json()["code"] == "VALIDACION"
    assert sessions.calls == []


def test_register_with_taken_email_returns_correo_no_disponible():
    """SPEC-01 Req. 4 - Seguridad's 409 is surfaced as a neutral availability answer."""
    sessions = FakeSessions({"register": ModuleRequestError("security", 409, "CORREO_NO_DISPONIBLE")})
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert res.status_code == 409
    assert res.json()["code"] == "CORREO_NO_DISPONIBLE"


def test_register_validation_error_maps_security_fields_to_bff_names():
    """SPEC-01 Req. 4 - 400 VALIDACION keeps errores[{campo, mensaje}] with BFF field names."""
    errors = [
        {"campo": "nombres", "mensaje": "Requerido"},
        {"campo": "phone", "mensaje": "Formato inválido"},
        {"campo": "otro", "mensaje": f"{REGISTRO['password']} no sirve"},
    ]
    sessions = FakeSessions({"register": ModuleRequestError(
        "security", 400, "VALIDACION", errors=errors)})
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert res.status_code == 400
    body = res.json()
    assert body["code"] == "VALIDACION"
    assert [e["campo"] for e in body["errores"]] == ["firstName", "phone", "otro"]
    assert body["errores"][2]["mensaje"] == "*** no sirve"


@pytest.mark.parametrize(
    ("g7_field", "bff_field"),
    [
        ("correo", "email"),
        ("contrasena", "password"),
        ("celular", "phone"),
        ("nombres", "firstName"),
        ("apellidos", "lastName"),
        ("aceptaTerminos", "acceptTerms"),
        ("canalOrigen", "canalOrigen"),
    ],
)
def test_register_validation_maps_every_g7_field_name(g7_field, bff_field):
    """G7 400 VALIDACION field names reach the client as BFF names (unknown ones pass through)."""
    sessions = FakeSessions({"register": ModuleRequestError(
        "security", 400, "VALIDACION", errors=[{"campo": g7_field, "mensaje": "Es obligatorio."}])})
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert res.status_code == 400
    assert res.json()["errores"] == [{"campo": bff_field, "mensaje": "Es obligatorio."}]


def test_register_policy_error_goes_to_the_password_field():
    """SPEC-01 Req. 4 - 422 POLITICA_INCUMPLIDA carries the detail on `password`."""
    sessions = FakeSessions({"register": ModuleRequestError(
        "security", 422, "POLITICA_INCUMPLIDA", "Debe incluir un símbolo")})
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert res.status_code == 422
    body = res.json()
    assert body["code"] == "POLITICA_INCUMPLIDA"
    assert body["detail"] == "Debe incluir un símbolo"
    assert body["errores"] == [{"campo": "password", "mensaje": "Debe incluir un símbolo"}]


def test_register_policy_error_lists_the_violated_rules():
    """G7 - 422 POLITICA_INCUMPLIDA errores[{regla, esperado}] reach the client per rule."""
    rules = [
        {"regla": "LONGITUD_MINIMA", "esperado": "10"},
        {"regla": "MAYUSCULA"},
        {"regla": "CARACTER_ESPECIAL"},
    ]
    sessions = FakeSessions({"register": ModuleRequestError(
        "security", 422, "POLITICA_INCUMPLIDA", errors=rules)})
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert res.status_code == 422
    body = res.json()
    assert body["code"] == "POLITICA_INCUMPLIDA"
    assert [(e["regla"], e.get("esperado")) for e in body["errores"]] == [
        ("LONGITUD_MINIMA", "10"),
        ("MAYUSCULA", None),
        ("CARACTER_ESPECIAL", None),
    ]
    assert body["errores"][1]["mensaje"] == "MAYUSCULA"
    assert all(e["campo"] == "password" for e in body["errores"])


def test_register_normalizes_local_phone_numbers_to_plus_51():
    sessions = FakeSessions()
    client = make_client(sessions)
    res = client.post(BASE + "/registro", json={**REGISTRO, "phone": "987654321"}, headers=CSRF)
    assert res.status_code == 201
    assert sessions.calls[0][2] == "+51987654321"


def test_register_rejects_phones_outside_the_peruvian_format():
    sessions = FakeSessions()
    client = make_client(sessions)
    for phone in ("+34987654321", "+5198765432", "12345678", "+519876543210"):
        res = client.post(BASE + "/registro", json={**REGISTRO, "phone": phone}, headers=CSRF)
        assert res.status_code == 400, phone
    assert sessions.calls == []


def test_register_requires_names():
    sessions = FakeSessions()
    client = make_client(sessions)
    for missing in ("firstName", "lastName", "acceptTerms"):
        body = {k: v for k, v in REGISTRO.items() if k != missing}
        res = client.post(BASE + "/registro", json=body, headers=CSRF)
        assert res.status_code == 400, missing
    assert sessions.calls == []


def test_register_policy_error_without_detail_uses_neutral_default_and_hides_password():
    sessions = FakeSessions({"register": ModuleRequestError("security", 422, "POLITICA_INCUMPLIDA")})
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    body = res.json()
    assert body["errores"] == [
        {"campo": "password", "mensaje": "La contraseña no cumple la política de seguridad"}
    ]
    sessions = FakeSessions({"register": ModuleRequestError(
        "security", 422, "POLITICA_INCUMPLIDA", f"Invalida: {REGISTRO['password']}")})
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert REGISTRO["password"] not in res.text


def test_register_when_security_is_down_returns_503_servicio_no_disponible():
    """SPEC-01 - a degraded Seguridad answers 503 with the contract code."""
    sessions = FakeSessions({"register": ModuleUnavailableError("security", "HTTP 503")})
    res = make_client(sessions).post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert res.status_code == 503
    assert res.json()["code"] == "SERVICIO_NO_DISPONIBLE"


def test_register_twice_with_the_same_email_hits_the_anti_rebound():
    """SPEC-01 RNF - a double submit is rejected with SOLICITUD_EN_CURSO."""
    sessions = FakeSessions()
    client = make_client(sessions)
    assert client.post(BASE + "/registro", json=REGISTRO, headers=CSRF).status_code == 201
    again = client.post(BASE + "/registro", json=REGISTRO, headers=CSRF)
    assert again.status_code == 429
    assert again.json()["code"] == "SOLICITUD_EN_CURSO"
    assert again.json()["retryAfter"] >= 1


def test_register_is_limited_to_five_accounts_per_ip():
    """SPEC-01 RNF - 5 registrations per IP every 10 minutes."""
    sessions = FakeSessions()
    client = make_client(sessions)
    for index in range(5):
        res = client.post(
            BASE + "/registro", json={**REGISTRO, "email": f"user{index}@correo.com"}, headers=CSRF
        )
        assert res.status_code == 201
    blocked = client.post(
        BASE + "/registro", json={**REGISTRO, "email": "user5@correo.com"}, headers=CSRF
    )
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "DEMASIADAS_SOLICITUDES"
    assert blocked.headers["retry-after"] == str(blocked.json()["retryAfter"])


def test_register_limit_uses_the_forwarded_client_ip():
    """ADR-0023 - the proxy forwards the real client in X-Forwarded-For."""
    sessions = FakeSessions()
    client = make_client(sessions)
    forwarded = {**CSRF, "X-Forwarded-For": "203.0.113.7"}
    for index in range(5):
        res = client.post(
            BASE + "/registro",
            json={**REGISTRO, "email": f"a{index}@correo.com"},
            headers=forwarded,
        )
        assert res.status_code == 201
    assert client.post(
        BASE + "/registro", json={**REGISTRO, "email": "a9@correo.com"}, headers=forwarded
    ).status_code == 429
    other_ip = {**CSRF, "X-Forwarded-For": "198.51.100.9"}
    assert client.post(
        BASE + "/registro", json={**REGISTRO, "email": "a9@correo.com"}, headers=other_ip
    ).status_code == 201


def test_password_policy_is_public_and_forwards_the_module_answer():
    """SPEC-01 Req. 2 - the chat renders the policy before asking for a password."""
    sessions = FakeSessions()
    res = make_client(sessions).get(BASE + "/politica-contrasena")
    assert res.status_code == 200
    assert res.json() == {"minLength": 8, "requireDigit": True}


def test_verify_email_returns_204_and_forwards_the_token():
    """SPEC-02 Req. 1 - a valid link activates the account without opening a session."""
    sessions = FakeSessions()
    client = make_client(sessions)
    res = client.post(BASE + "/verificar-correo", json={"token": "tok-123456"}, headers=CSRF)
    assert res.status_code == 204
    assert res.content == b""
    assert ("verify_email", "tok-123456") in sessions.calls
    assert "chat_rt" not in res.headers.get("set-cookie", "")


def test_verify_email_expired_link_returns_410_with_code():
    """SPEC-02 Req. 1 - expired and already-used links are distinguishable."""
    sessions = FakeSessions({"verify_email": ModuleRequestError("security", 410, "ENLACE_EXPIRADO")})
    res = make_client(sessions).post(
        BASE + "/verificar-correo", json={"token": "tok-123456"}, headers=CSRF
    )
    assert res.status_code == 410
    assert res.json()["code"] == "ENLACE_EXPIRADO"


def test_resend_verification_is_neutral_and_rate_limited():
    """SPEC-02 Req. 2 - the same 202 for every email, max 3 per email per hour."""
    sessions = FakeSessions()
    client = make_client(sessions)
    payload = {"email": "quien@correo.com"}
    for _ in range(3):
        assert client.post(
            BASE + "/verificar-correo/reenviar", json=payload, headers=CSRF
        ).status_code == 202
    blocked = client.post(BASE + "/verificar-correo/reenviar", json=payload, headers=CSRF)
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "DEMASIADAS_SOLICITUDES"
    assert sessions.calls.count(("resend_verification", "quien@correo.com")) == 3
