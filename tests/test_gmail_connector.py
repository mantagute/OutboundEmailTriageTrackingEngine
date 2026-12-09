"""Testes unitários do GmailConnector, parser MIME/RFC 5322 e credenciais OAuth 2.0."""

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from src.connectors import GmailConnector, GmailConnectorError
from src.connectors.gmail_connector import (
    _load_oauth_token_info,
    _parse_message_timestamp,
    parse_gmail_message,
)
from src.domain import ProtocolTriageInspector, ReplyIntent, ThreadStatus


def _b64url(text: str) -> str:
    """Codifica texto UTF-8 em base64url sem padding, como devolvido pela Gmail API."""
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


class _FakeExecuteRequest:
    """Simula um objeto HttpRequest do google-api-python-client com `.execute()`."""

    def __init__(self, result: dict[str, Any] | None = None, error: Exception | None = None):
        self._result = result or {}
        self._error = error

    def execute(self) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        return self._result


class _FakeThreadsResource:
    """Stub de `users().threads()` com suporte a paginação por nextPageToken e format=full."""

    def __init__(
        self,
        pages: list[dict[str, Any]],
        threads_by_id: dict[str, dict[str, Any]],
        fail_on_list: Exception | None = None,
        fail_on_get: Exception | None = None,
    ) -> None:
        self._pages = pages
        self._threads_by_id = threads_by_id
        self._fail_on_list = fail_on_list
        self._fail_on_get = fail_on_get
        self.list_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> _FakeExecuteRequest:
        self.list_calls.append(dict(kwargs))
        if self._fail_on_list is not None:
            return _FakeExecuteRequest(error=self._fail_on_list)

        page_token = kwargs.get("pageToken")
        page_idx = int(page_token) if page_token is not None else 0
        return _FakeExecuteRequest(result=self._pages[page_idx])

    def get(self, **kwargs: Any) -> _FakeExecuteRequest:
        self.get_calls.append(dict(kwargs))
        if self._fail_on_get is not None:
            return _FakeExecuteRequest(error=self._fail_on_get)

        tid = kwargs["id"]
        return _FakeExecuteRequest(result=self._threads_by_id[tid])


class _FakeUsersResource:
    """Stub de `users()`."""

    def __init__(
        self,
        profile_email: str,
        threads_resource: _FakeThreadsResource,
        fail_on_profile: Exception | None = None,
    ) -> None:
        self._profile_email = profile_email
        self._threads_resource = threads_resource
        self._fail_on_profile = fail_on_profile

    def getProfile(self, **kwargs: Any) -> _FakeExecuteRequest:  # noqa: N802 (API Gmail)
        if self._fail_on_profile is not None:
            return _FakeExecuteRequest(error=self._fail_on_profile)
        return _FakeExecuteRequest(result={"emailAddress": self._profile_email})

    def threads(self) -> _FakeThreadsResource:
        return self._threads_resource


class FakeGmailService:
    """Stub em memória do cliente `googleapiclient` da Gmail API."""

    def __init__(
        self,
        profile_email: str = "Equipe <Operacoes@Organizacao.org.br>",
        pages: list[dict[str, Any]] | None = None,
        threads_by_id: dict[str, dict[str, Any]] | None = None,
        fail_on_profile: Exception | None = None,
        fail_on_list: Exception | None = None,
        fail_on_get: Exception | None = None,
    ) -> None:
        self.threads_resource = _FakeThreadsResource(
            pages=pages or [{"threads": []}],
            threads_by_id=threads_by_id or {},
            fail_on_list=fail_on_list,
            fail_on_get=fail_on_get,
        )
        self._users_resource = _FakeUsersResource(
            profile_email=profile_email,
            threads_resource=self.threads_resource,
            fail_on_profile=fail_on_profile,
        )

    def users(self) -> _FakeUsersResource:
        return self._users_resource


class TestGmailConnectorAndMimeParser:
    """Valida leitura OAuth, paginação, parsing MIME/RFC 5322 e tratamento de erros."""

    def test_get_authenticated_address_normalizes_profile_email(self) -> None:
        service = FakeGmailService(profile_email="Operacoes <OPERACOES@Org.com.br>")
        connector = GmailConnector(service=service)

        assert connector.get_authenticated_address() == "operacoes@org.com.br"

    def test_get_authenticated_address_raises_on_invalid_profile_or_api_error(self) -> None:
        empty_service = FakeGmailService(profile_email="")
        with pytest.raises(GmailConnectorError, match="endereço de e-mail válido"):
            GmailConnector(service=empty_service).get_authenticated_address()

        err_service = FakeGmailService(fail_on_profile=RuntimeError("401 Unauthorized"))
        with pytest.raises(GmailConnectorError, match="401 Unauthorized"):
            GmailConnector(service=err_service).get_authenticated_address()

    def test_fetch_recent_outbound_threads_paginates_deduplicates_and_parses(self) -> None:
        msg_sent_ms = str(int(datetime(2026, 11, 1, 10, 0, tzinfo=UTC).timestamp() * 1000))
        msg_reply_ms = str(int(datetime(2026, 11, 2, 15, 30, tzinfo=UTC).timestamp() * 1000))

        pages = [
            {"threads": [{"id": "t-1"}, {"id": "t-empty"}], "nextPageToken": "1"},
            {"threads": [{"id": "t-1"}, {"id": "t-2"}]},
        ]
        threads_by_id = {
            "t-empty": {"id": "t-empty", "messages": []},
            "t-1": {
                "id": "t-1",
                "messages": [
                    {
                        "id": "m-2",
                        "internalDate": msg_reply_ms,
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [
                                {"name": "From", "value": "Maria <maria@empresa.com>"},
                                {"name": "To", "value": "operacoes@org.com.br"},
                                {"name": "Subject", "value": "Re: Convite"},
                            ],
                            "body": {"data": _b64url("Confirmado! Estarei presente.")},
                        },
                    },
                    {
                        "id": "m-1",
                        "internalDate": msg_sent_ms,
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [
                                {"name": "From", "value": "operacoes@org.com.br"},
                                {"name": "To", "value": "maria@empresa.com"},
                                {"name": "Subject", "value": "Convite"},
                            ],
                            "body": {"data": _b64url("Olá Maria, segue convite.")},
                        },
                    },
                ],
            },
            "t-2": {
                "id": "t-2",
                "messages": [
                    {
                        "id": "m-20",
                        "internalDate": msg_sent_ms,
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [
                                {"name": "From", "value": "operacoes@org.com.br"},
                                {"name": "To", "value": "carlos@empresa.com"},
                                {"name": "Subject", "value": "Proposta"},
                            ],
                            "body": {"data": _b64url("Olá Carlos!")},
                        },
                    }
                ],
            },
        }
        service = FakeGmailService(pages=pages, threads_by_id=threads_by_id)
        connector = GmailConnector(service=service)

        threads = connector.fetch_recent_outbound_threads(lookback_days=30)

        assert len(service.threads_resource.list_calls) == 2
        assert service.threads_resource.list_calls[0]["q"] == "in:sent newer_than:30d"
        assert service.threads_resource.list_calls[1]["pageToken"] == "1"

        # Garante que t-1 duplicada nas páginas foi buscada apenas uma vez
        fetched_ids = [call["id"] for call in service.threads_resource.get_calls]
        assert fetched_ids == ["t-1", "t-empty", "t-2"]
        assert all(call["format"] == "full" for call in service.threads_resource.get_calls)

        assert [t.thread_id for t in threads] == ["t-1", "t-2"]
        # EmailThread ordenou cronologicamente m-1 antes de m-2
        assert threads[0].initial_message.message_id == "m-1"
        assert threads[0].latest_message.message_id == "m-2"
        assert "Confirmado!" in threads[0].latest_message.body_text

    def test_parse_gmail_message_prefers_plain_text_over_html_in_multipart(self) -> None:
        raw_msg = {
            "id": "msg-multi",
            "internalDate": "1793527200000",
            "payload": {
                "mimeType": "multipart/alternative",
                "headers": [
                    {"name": "From", "value": "Ana <ana@empresa.com>"},
                    {"name": "To", "value": "operacoes@org.com.br"},
                    {"name": "Subject", "value": "Ausência temporária"},
                    {"name": "Auto-Submitted", "value": "auto-replied"},
                ],
                "parts": [
                    {
                        "mimeType": "text/plain",
                        "body": {"data": _b64url("Estou de férias até dia 20.")},
                    },
                    {
                        "mimeType": "text/html",
                        "body": {"data": _b64url("<html><body><p>HTML ignorado</p></body></html>")},
                    },
                ],
            },
        }

        parsed = parse_gmail_message(raw_msg)

        assert parsed.message_id == "msg-multi"
        assert parsed.sender_email == "ana@empresa.com"
        assert parsed.is_auto_replied() is True
        assert parsed.body_text == "Estou de férias até dia 20."

    def test_parse_gmail_message_falls_back_to_stripped_html_when_no_plain_text(self) -> None:
        html_body = (
            "<html><head><style>.x{color:red}</style></head>"
            "<body><script>alert(1)</script><p>Ol&aacute;, confirmo &amp; agrade&ccedil;o!</p>"
            "</body></html>"
        )
        raw_msg = {
            "id": "msg-html",
            "internalDate": "1793527200000",
            "payload": {
                "mimeType": "text/html",
                "headers": [
                    {"name": "From", "value": "contato@empresa.com"},
                    {"name": "To", "value": "operacoes@org.com.br"},
                    {"name": "Subject", "value": "Re: Convite"},
                ],
                "body": {"data": _b64url(html_body)},
            },
        }

        parsed = parse_gmail_message(raw_msg)

        assert "color:red" not in parsed.body_text
        assert "alert(1)" not in parsed.body_text
        assert parsed.body_text == "Olá, confirmo & agradeço!"

    def test_parse_bounce_multipart_report_integrates_with_protocol_inspector(self) -> None:
        raw_bounce_thread = {
            "id": "t-bounce",
            "messages": [
                {
                    "id": "m-orig",
                    "internalDate": "1793527200000",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "operacoes@org.com.br"},
                            {"name": "To", "value": "invalido@dominio-falso.com"},
                            {"name": "Subject", "value": "Convite"},
                        ],
                        "body": {"data": _b64url("Olá")},
                    },
                },
                {
                    "id": "m-dsn",
                    "internalDate": "1793527500000",
                    "payload": {
                        "mimeType": "multipart/report",
                        "headers": [
                            {
                                "name": "From",
                                "value": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
                            },
                            {"name": "To", "value": "operacoes@org.com.br"},
                            {"name": "Subject", "value": "Delivery Status Notification (Failure)"},
                            {
                                "name": "Content-Type",
                                "value": (
                                    "multipart/report; report-type=delivery-status; boundary=abc"
                                ),
                            },
                        ],
                        "parts": [
                            {
                                "mimeType": "text/plain",
                                "body": {"data": _b64url("Address not found.")},
                            },
                            {
                                "mimeType": "message/delivery-status",
                                "body": {
                                    "data": _b64url(
                                        "Status: 5.1.1\n"
                                        "Diagnostic-Code: smtp; 550 5.1.1 User unknown"
                                    )
                                },
                            },
                        ],
                    },
                },
            ],
        }
        service = FakeGmailService(
            pages=[{"threads": [{"id": "t-bounce"}]}],
            threads_by_id={"t-bounce": raw_bounce_thread},
        )
        connector = GmailConnector(service=service)
        threads = connector.fetch_recent_outbound_threads(lookback_days=30)

        inspector = ProtocolTriageInspector(outbound_account_email="operacoes@org.com.br")
        decision = inspector.inspect(threads[0])

        assert decision is not None
        assert decision.status == ThreadStatus.INVALID_BOUNCE
        assert decision.intent == ReplyIntent.HARD_BOUNCE
        assert "5.1.1" in decision.summary_context

    def test_parse_message_timestamp_falls_back_to_rfc2822_date_header(self) -> None:
        dt = _parse_message_timestamp({"id": "m-date"}, "Mon, 02 Nov 2026 12:00:00 -0300")
        assert dt == datetime(2026, 11, 2, 15, 0, tzinfo=UTC)

        with pytest.raises(GmailConnectorError, match="sem timestamp válido"):
            _parse_message_timestamp({"id": "m-none"}, "")

    def test_fetch_recent_outbound_threads_validates_lookback_and_wraps_errors(self) -> None:
        connector = GmailConnector(service=FakeGmailService())
        with pytest.raises(ValueError, match="lookback_days deve ser >= 1"):
            connector.fetch_recent_outbound_threads(lookback_days=0)

        err_list = FakeGmailService(fail_on_list=RuntimeError("HTTP 500 Backend Error"))
        with pytest.raises(GmailConnectorError, match="HTTP 500"):
            GmailConnector(service=err_list).fetch_recent_outbound_threads()

        err_get = FakeGmailService(
            pages=[{"threads": [{"id": "t-1"}]}],
            fail_on_get=TimeoutError("Timed out"),
        )
        with pytest.raises(GmailConnectorError, match="Timed out"):
            GmailConnector(service=err_get).fetch_recent_outbound_threads()

    def test_load_oauth_token_info_supports_inline_json_file_and_errors(
        self, tmp_path: Path
    ) -> None:
        token_payload = {"token": "ya29.abc", "refresh_token": "1//xyz", "client_id": "cid"}
        assert _load_oauth_token_info(json.dumps(token_payload)) == token_payload

        token_file = tmp_path / "token.json"
        token_file.write_text(json.dumps(token_payload), encoding="utf-8")
        assert _load_oauth_token_info(str(token_file)) == token_payload

        with pytest.raises(GmailConnectorError, match="não encontrado"):
            _load_oauth_token_info(str(tmp_path / "missing.json"))

        with pytest.raises(GmailConnectorError, match="inválido"):
            _load_oauth_token_info("{broken-json")

        with pytest.raises(GmailConnectorError, match="não pode ser vazia"):
            _load_oauth_token_info("")

    def test_max_threads_stops_pagination_and_query_filter_appends_to_search(self) -> None:
        msg_ms = str(int(datetime(2026, 11, 1, 10, 0, tzinfo=UTC).timestamp() * 1000))

        def _raw_thread(tid: str) -> dict[str, Any]:
            return {
                "id": tid,
                "messages": [
                    {
                        "id": f"m-{tid}",
                        "internalDate": msg_ms,
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [
                                {"name": "From", "value": "operacoes@org.com.br"},
                                {"name": "To", "value": "a@b.com"},
                                {"name": "Subject", "value": "Teste"},
                            ],
                            "body": {"data": _b64url("Oi")},
                        },
                    }
                ],
            }

        service = FakeGmailService(
            pages=[
                {"threads": [{"id": "t-1"}, {"id": "t-2"}], "nextPageToken": "1"},
                {"threads": [{"id": "t-3"}, {"id": "t-4"}]},
            ],
            threads_by_id={tid: _raw_thread(tid) for tid in ("t-1", "t-2", "t-3", "t-4")},
        )
        connector = GmailConnector(
            service=service,
            max_threads=2,
            query_filter='subject:"[PS 2026]"',
        )

        threads = connector.fetch_recent_outbound_threads(lookback_days=90)

        assert [t.thread_id for t in threads] == ["t-1", "t-2"]
        assert len(service.threads_resource.list_calls) == 1
        assert service.threads_resource.list_calls[0]["maxResults"] == 2
        assert (
            service.threads_resource.list_calls[0]["q"]
            == 'in:sent newer_than:90d subject:"[PS 2026]"'
        )
        assert [c["id"] for c in service.threads_resource.get_calls] == ["t-1", "t-2"]

    def test_rejects_invalid_max_threads(self) -> None:
        with pytest.raises(ValueError, match="max_threads deve ser >= 1"):
            GmailConnector(service=FakeGmailService(), max_threads=0)
