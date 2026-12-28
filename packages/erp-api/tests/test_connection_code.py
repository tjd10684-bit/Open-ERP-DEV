"""Connection codes: a new PC checks the shop server's certificate authority before signing in."""

import hashlib
import re
import socket
import ssl

import pytest

from erp_api import accounts, server_pilot
from erp_api.app import create_app
from erp_api.client import ApiClient, ApiError
from erp_api.connection_code import (
    NEWER_CODE, NOT_A_CODE, ConnectionCheckFailed, ConnectionCode, authority_fingerprint, connection_code_for,
    fetch_authority, parse_connection_code,
)

from erp_api_testkit import OWNER_PASSWORD, make_certificates, raw_request, serving

ROUTE = "/v1/connection/certificate-authority"
FINGERPRINT = "0a8ae20c4af66264832bb1f3df5485249251a88b227878ce8966f771ed41c50a"


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    return make_certificates(tmp_path_factory.mktemp("tls"))


def fingerprint_of(path):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(path.read_text(encoding="ascii"))).hexdigest()


@pytest.fixture
def shop_server(auth_database, certificates, monkeypatch):
    monkeypatch.setenv("OPEN_ERP_CA_CERTIFICATE", str(certificates.authority))
    with serving(create_app(None), certificate=certificates.server) as url:
        yield url


def test_a_code_reads_as_pasted_and_prints_the_same_way():
    # Email and chat programs wrap long lines, add angle brackets or change the case.
    pasted = f" <open-erp://192.168.1.50:8443?ca-sha256={FINGERPRINT[:40].upper()}\n  {FINGERPRINT[40:]}> "
    code = parse_connection_code(pasted)
    assert code == ConnectionCode("https://192.168.1.50:8443", FINGERPRINT)
    assert parse_connection_code(str(code)) == code
    assert str(parse_connection_code(f"open-erp://10.0.0.7:443?ca-sha256={FINGERPRINT}")) == (
        f"open-erp://10.0.0.7?ca-sha256={FINGERPRINT}"
    )


@pytest.mark.parametrize(("text", "message"), [
    (f"https://192.168.1.50:8443?ca-sha256={FINGERPRINT}", NOT_A_CODE),
    ("open-erp://192.168.1.50:8443", NOT_A_CODE),
    (f"open-erp://192.168.1.50:8443?ca-sha256={FINGERPRINT[:-1]}", NOT_A_CODE),
    (f"open-erp://192.168.1.50:8443?ca-sha256={FINGERPRINT}&ca-sha256={FINGERPRINT}", NOT_A_CODE),
    (f"open-erp://owner:secret@192.168.1.50:8443?ca-sha256={FINGERPRINT}", NOT_A_CODE),
    (f"open-erp://192.168.1.50:8443/sign-in?ca-sha256={FINGERPRINT}", NOT_A_CODE),
    (f"open-erp://192.168.1.50:8443?ca-sha256={FINGERPRINT}&expires=2030", NEWER_CODE),
])
def test_anything_else_is_refused_before_contacting_a_server(text, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_connection_code(text)


def test_the_server_hands_out_only_its_authority_certificate_before_sign_in(
    auth_api_url, certificates, tmp_path, monkeypatch,
):
    authority = certificates.authority.read_text(encoding="ascii")
    # A key saved into the same file by mistake must never be sent.
    mixed = tmp_path / "shop-ca.crt"
    mixed.write_text("-----BEGIN PRIVATE KEY-----\nc2VjcmV0\n-----END PRIVATE KEY-----\n" + authority, encoding="ascii")
    monkeypatch.setenv("OPEN_ERP_CA_CERTIFICATE", str(mixed))
    status, body, _ = raw_request(auth_api_url, "GET", ROUTE)
    assert status == 200
    assert body == {"certificate_authority": ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(authority))}
    assert raw_request(auth_api_url, "GET", "/health")[0] == 401, "Everything else still needs sign-in."

    monkeypatch.setenv("OPEN_ERP_CA_CERTIFICATE", str(tmp_path / "missing.crt"))
    status, body, _ = raw_request(auth_api_url, "GET", ROUTE)
    assert status == 503 and "OPEN_ERP_CA_CERTIFICATE" in body["detail"]


def test_a_new_pc_trusts_the_server_through_its_code_alone(shop_server, certificates):
    code = ConnectionCode(shop_server, fingerprint_of(certificates.authority))
    # The computer's own trusted certificates don't include the shop's.
    with pytest.raises(ApiError, match="connection code"):
        ApiClient.for_server(shop_server).certificate_authority()

    authority = fetch_authority(code)
    assert authority_fingerprint(authority) == code.authority_sha256
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient.for_server(shop_server, authority=authority)
    owner.login("owner", OWNER_PASSWORD)
    assert connection_code_for(owner) == code, "The administrator hands out the same code, checked the same way."

    with pytest.raises(ConnectionCheckFailed, match="doesn't match the connection code") as refused:
        fetch_authority(ConnectionCode(shop_server, fingerprint_of(certificates.other_authority)))
    assert refused.value.step == "certificate"
    with pytest.raises(ApiError, match="damaged. Add the server again"):
        ApiClient.for_server(shop_server, authority="not a certificate")


def test_a_copied_authority_does_not_make_an_impostor_trusted(auth_database, certificates, monkeypatch):
    # The authority is public, so an impostor can hand it out too, but can't show a certificate from it.
    monkeypatch.setenv("OPEN_ERP_CA_CERTIFICATE", str(certificates.authority))
    with serving(create_app(None), certificate=certificates.other_server) as impostor:
        with pytest.raises(ConnectionCheckFailed, match="doesn't match the connection code") as refused:
            fetch_authority(ConnectionCode(impostor, fingerprint_of(certificates.authority)))
    assert refused.value.step == "certificate"


def test_an_unreachable_or_older_server_says_what_to_do(auth_database, certificates, monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = f"https://127.0.0.1:{probe.getsockname()[1]}"
    with pytest.raises(ConnectionCheckFailed, match="Tailscale") as refused:
        fetch_authority(ConnectionCode(closed, FINGERPRINT), timeout=5)
    assert refused.value.step == "reach"

    monkeypatch.setattr(server_pilot, "register_connection", lambda app: None)  # As before connection codes
    with serving(create_app(None), certificate=certificates.server) as older:
        with pytest.raises(ConnectionCheckFailed, match="update Open ERP on the server") as refused:
            fetch_authority(ConnectionCode(older, fingerprint_of(certificates.authority)))
        assert refused.value.step == "reach"
        accounts.create_first_admin("owner", OWNER_PASSWORD)
        owner = ApiClient.for_server(older, authority=certificates.authority.read_text(encoding="ascii"))
        owner.login("owner", OWNER_PASSWORD)
        with pytest.raises(ApiError, match="Update Open ERP on the server"):
            connection_code_for(owner)
