"""Unit tests for Odoo XML-RPC timeout, retry policy, and latency logging.

These tests mock the XML-RPC layer and never call live Odoo.
"""
import logging
import xmlrpc.client
from unittest.mock import Mock, patch

import pytest

from app.config import Settings, settings
from app.odoo_client import (
    OdooClient,
    TimeoutSafeTransport,
    TimeoutTransport,
    classify_rpc,
    make_transport,
)


def _client_with_mock_models(execute_kw):
    """Return a client whose XML-RPC models proxy is mocked.

    After a transient failure the client resets cached proxies. Re-attach the
    mock so a read retry cannot open a live Odoo connection.
    """
    client = OdooClient()
    models = Mock()
    models.execute_kw = execute_kw

    def attach_mocks():
        client._uid = 7
        client._models = models
        client._common_transport = None
        client._object_transport = None

    attach_mocks()
    client._reset_connection = attach_mocks
    return client, models


def test_default_timeout_is_60_seconds():
    assert settings.odoo_timeout == 60.0
    client = OdooClient()
    assert client.timeout == 60.0


def test_timeout_configurable_via_env(monkeypatch):
    monkeypatch.setenv("DRIVER_API_ODOO_TIMEOUT", "12.5")
    configured = Settings(_env_file=None)
    assert configured.odoo_timeout == 12.5


def test_client_uses_configured_timeout(monkeypatch):
    monkeypatch.setattr(settings, "odoo_timeout", 15.0)
    client = OdooClient()
    assert client.timeout == 15.0
    proxy = client.models
    assert client._object_transport is not None
    assert client._object_transport.timeout == 15.0
    # ServerProxy is constructed locally; no network call is made here.
    assert proxy is client._models


def test_https_transport_applies_timeout_without_connecting():
    transport = TimeoutSafeTransport(9.0)
    conn = transport.make_connection("example.invalid")
    try:
        assert conn.timeout == 9.0
    finally:
        conn.close()


def test_http_transport_applies_timeout_without_connecting():
    transport = TimeoutTransport(8.0)
    conn = transport.make_connection("example.invalid")
    try:
        assert conn.timeout == 8.0
    finally:
        conn.close()


def test_make_transport_selects_https_for_odoo_url():
    transport = make_transport("https://hlm260321.odoo.com", 60.0)
    assert isinstance(transport, TimeoutSafeTransport)
    assert transport.timeout == 60.0


def test_classify_read_and_write_methods():
    assert classify_rpc("search_read") == "read"
    assert classify_rpc("read") == "read"
    assert classify_rpc("search_count") == "read"
    assert classify_rpc("authenticate") == "read"
    assert classify_rpc("write") == "write"
    assert classify_rpc("create") == "write"
    assert classify_rpc("button_validate") == "write"
    assert classify_rpc("action_assign") == "write"


def test_read_retries_once_on_connection_error():
    execute_kw = Mock(side_effect=[ConnectionError("reset"), [{"id": 1}]])
    client, models = _client_with_mock_models(execute_kw)

    result = client.execute("stock.picking", "search_read", [])

    assert result == [{"id": 1}]
    assert models.execute_kw.call_count == 2


def test_read_retries_once_on_protocol_error():
    protocol_error = xmlrpc.client.ProtocolError(
        "https://example.invalid/xmlrpc/2/object", 504, "Gateway Timeout", {}
    )
    execute_kw = Mock(side_effect=[protocol_error, [{"id": 1}]])
    client, models = _client_with_mock_models(execute_kw)

    result = client.execute("stock.picking", "read", [1], fields=["name"])

    assert result == [{"id": 1}]
    assert models.execute_kw.call_count == 2


def test_write_is_not_retried_on_connection_error():
    execute_kw = Mock(side_effect=ConnectionError("reset after commit"))
    client, models = _client_with_mock_models(execute_kw)

    with pytest.raises(ConnectionError):
        client.execute("stock.picking", "write", [1], {"x_studio_driver_status": "arrived"})

    assert models.execute_kw.call_count == 1


def test_write_is_not_retried_on_protocol_error():
    protocol_error = xmlrpc.client.ProtocolError(
        "https://example.invalid/xmlrpc/2/object", 502, "Bad Gateway", {}
    )
    execute_kw = Mock(side_effect=protocol_error)
    client, models = _client_with_mock_models(execute_kw)

    with pytest.raises(xmlrpc.client.ProtocolError):
        client.write("stock.picking", [1], {"signature": "abc"})

    assert models.execute_kw.call_count == 1


def test_create_is_not_retried_on_oserror():
    execute_kw = Mock(side_effect=OSError("timed out"))
    client, models = _client_with_mock_models(execute_kw)

    with pytest.raises(OSError):
        client.create("ir.attachment", {"name": "pod.jpg"})

    assert models.execute_kw.call_count == 1


def test_read_raises_after_retry_exhausted():
    execute_kw = Mock(side_effect=ConnectionError("still down"))
    client, models = _client_with_mock_models(execute_kw)

    with pytest.raises(ConnectionError):
        client.execute("res.partner", "read", [1], fields=["phone"])

    assert models.execute_kw.call_count == 2


def test_latency_logging_includes_metrics_without_secrets_or_payload(caplog):
    execute_kw = Mock(return_value=True)
    client, _models = _client_with_mock_models(execute_kw)
    client.api_key = "super-secret-api-key"
    client.username = "driver@example.com"
    payload = {"x_studio_cash_reference": "SECRET-REF-999", "datas": "BASE64PAYLOAD"}

    with caplog.at_level(logging.INFO, logger="app.odoo_client"):
        client.write("stock.picking", [120723], payload)

    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "odoo_rpc" in message
    assert "timestamp_hkt=" in message
    assert "+08:00" in message
    assert "model=stock.picking" in message
    assert "method=write" in message
    assert "kind=write" in message
    assert "duration_ms=" in message
    assert "retries=0" in message
    assert "status=200" in message
    assert "super-secret-api-key" not in message
    assert "driver@example.com" not in message
    assert "SECRET-REF-999" not in message
    assert "BASE64PAYLOAD" not in message
    assert "120723" not in message


def test_latency_logging_records_retry_and_protocol_status(caplog):
    protocol_error = xmlrpc.client.ProtocolError(
        "https://example.invalid/xmlrpc/2/object", 504, "Gateway Timeout", {}
    )
    execute_kw = Mock(side_effect=[protocol_error, [{"id": 1}]])
    client, _models = _client_with_mock_models(execute_kw)

    with caplog.at_level(logging.INFO, logger="app.odoo_client"):
        client.execute("stock.picking", "search_read", [("id", "=", 1)])

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    assert "kind=read" in messages[0]
    assert "retries=0" in messages[0]
    assert "status=504" in messages[0]
    assert "kind=read" in messages[1]
    assert "retries=1" in messages[1]
    assert "status=200" in messages[1]
    assert "method=search_read" in messages[1]


def test_authenticate_uses_timeout_transport_and_is_logged(caplog):
    client = OdooClient()
    client.username = "driver@example.com"
    client.api_key = "super-secret-api-key"

    fake_common = Mock()
    fake_common.authenticate.return_value = 11

    with patch("app.odoo_client.xmlrpc.client.ServerProxy", return_value=fake_common) as proxy_cls:
        with caplog.at_level(logging.INFO, logger="app.odoo_client"):
            uid = client.uid

    assert uid == 11
    assert proxy_cls.call_count == 1
    _args, kwargs = proxy_cls.call_args
    transport = kwargs["transport"]
    assert transport.timeout == client.timeout
    fake_common.authenticate.assert_called_once()
    message = caplog.records[0].getMessage()
    assert "model=common" in message
    assert "method=authenticate" in message
    assert "kind=read" in message
    assert "super-secret-api-key" not in message
    assert "driver@example.com" not in message


def test_mark_delivered_wizard_without_res_id_passes_record_id_list():
    """When button_validate returns a wizard without res_id, process gets [[wizard_id]]."""
    wizard_id = 55
    calls = []

    def execute_kw(db, uid, api_key, model, method, args, kwargs):
        calls.append({"model": model, "method": method, "args": args, "kwargs": kwargs})
        if method == "read":
            return [{"id": 99, "state": "assigned"}]
        if method == "button_validate":
            return {
                "res_model": "stock.immediate.transfer",
                "context": {"active_id": 99},
            }
        if method == "create":
            return wizard_id
        if method == "process":
            return True
        if method == "write":
            return True
        raise AssertionError(f"unexpected method {method}")

    client, _models = _client_with_mock_models(execute_kw)
    client.mark_delivered(99)

    process_calls = [call for call in calls if call["method"] == "process"]
    assert len(process_calls) == 1
    assert process_calls[0]["model"] == "stock.immediate.transfer"
    # execute() wraps *args, so execute_kw must receive [[wizard_id]].
    assert process_calls[0]["args"] == [[wizard_id]]
    create_calls = [call for call in calls if call["method"] == "create"]
    assert create_calls[0]["args"] == [{}]


def test_startup_logging_emits_rendered_info_output():
    """Importing app.main must emit rendered INFO latency logs without secrets."""
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    script = textwrap.dedent(
        """
        import logging
        from unittest.mock import Mock

        # Match uvicorn's default: root logger stays at WARNING.
        logging.getLogger().setLevel(logging.WARNING)

        from app.main import app  # noqa: F401  — startup configures logging
        from app.odoo_client import OdooClient

        client = OdooClient()
        client._uid = 7
        models = Mock()
        models.execute_kw = Mock(return_value=True)
        client._models = models
        client.api_key = "super-secret-api-key"
        client.username = "driver@example.com"
        client.write(
            "stock.picking",
            [120723],
            {"x_studio_cash_reference": "SECRET-REF-999", "datas": "BASE64PAYLOAD"},
        )
        """
    )
    api_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=api_root,
        capture_output=True,
        text=True,
        check=False,
    )
    rendered = result.stderr + result.stdout
    assert result.returncode == 0, rendered
    assert "INFO:app.odoo_client:odoo_rpc" in rendered
    assert "method=write" in rendered
    assert "kind=write" in rendered
    assert "super-secret-api-key" not in rendered
    assert "driver@example.com" not in rendered
    assert "SECRET-REF-999" not in rendered
    assert "BASE64PAYLOAD" not in rendered
    assert "120723" not in rendered
