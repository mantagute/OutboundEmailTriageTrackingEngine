"""Testes de configuração (Settings) e fluxo completo do TriageController."""

import base64
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from src.config import ConfigurationError, Settings
from src.connectors import GeminiConnector, GeminiConnectorError, GmailConnector
from src.controllers import TriageController, build_gmail_thread_url
from src.domain import (
    EmailMessage,
    EmailThread,
    ReplyIntent,
    ThreadStatus,
    TrackingRow,
)
from src.repositories import SheetsTrackingRepository
from tests.test_gemini_connector import FakeGenAIModelsClient
from tests.test_gmail_connector import FakeGmailService
from tests.test_sheets_repository import FakeWorksheet

OUR_SENDER = "Equipe Operacional <operacoes@organizacao.org.br>"


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _make_message(
    msg_id: str,
    sender: str,
    recipient: str = "contato@empresa.com.br",
    subject: str = "[PS 2026] Entrevista",
    body: str = "Olá!",
    sent_day: int = 1,
    content_type: str = "text/plain",
    auto_submitted: str | None = None,
) -> EmailMessage:
    return EmailMessage(
        message_id=msg_id,
        sender=sender,
        recipient=recipient,
        subject=subject,
        sent_at=datetime(2026, 11, sent_day, 10, 0, tzinfo=UTC),
        content_type=content_type,
        auto_submitted=auto_submitted,
        body_text=body,
    )


class FakeMailboxConnector:
    """Stub de MailboxConnectorPort em memória para testes do controller."""

    def __init__(self, owner_email: str, threads: list[EmailThread]) -> None:
        self._owner_email = owner_email
        self._threads = threads
        self.requested_lookback_days: list[int] = []

    def get_authenticated_address(self) -> str:
        return self._owner_email

    def fetch_recent_outbound_threads(self, lookback_days: int) -> list[EmailThread]:
        self.requested_lookback_days.append(lookback_days)
        return list(self._threads)


class FakeSemanticConnector:
    """Stub de SemanticConnectorPort em memória com suporte a falhas seletivas."""

    def __init__(self, responses_by_substring: dict[str, dict[str, Any] | Exception]) -> None:
        self._responses = responses_by_substring
        self.calls: list[str] = []

    def analyze_transcript(self, transcript: str) -> dict[str, Any]:
        self.calls.append(transcript)
        for token, outcome in self._responses.items():
            if token in transcript:
                if isinstance(outcome, Exception):
                    raise outcome
                return dict(outcome)
        raise AssertionError(f"Nenhuma resposta mockada encontrada para: {transcript[:80]}")


class FakeTrackingRepository:
    """Stub de TrackingRepositoryPort em memória."""

    def __init__(self, initial_cursors: dict[str, str] | None = None) -> None:
        self._cursors = dict(initial_cursors or {})
        self.saved_batches: list[list[TrackingRow]] = []

    def load_processed_cursors(self) -> dict[str, str]:
        return dict(self._cursors)

    def save_tracking_rows(self, rows: list[TrackingRow]) -> None:
        self.saved_batches.append(list(rows))


class TestSettings:
    """Valida carregamento de .env, precedência de ambiente e erros de configuração."""

    def test_from_env_reads_dotenv_and_prioritizes_real_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dotenv_file = tmp_path / ".env"
        dotenv_file.write_text(
            "\n".join(
                [
                    "# Comentário inicial",
                    'GEMINI_API_KEY="key-do-dotenv"',
                    'SPREADSHEET_ID="sheet-123"',
                    "export GOOGLE_SERVICE_ACCOUNT_JSON='sa.json'",
                    'GMAIL_OAUTH_TOKEN_JSON="token.json" # inline comment',
                    "GMAIL_LOOKBACK_DAYS=15",
                ]
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("GEMINI_API_KEY", "key-do-secret-ci")
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
        monkeypatch.delenv("WORKSHEET_NAME", raising=False)
        monkeypatch.delenv("GMAIL_LOOKBACK_DAYS", raising=False)
        monkeypatch.delenv("GMAIL_MAX_THREADS", raising=False)
        monkeypatch.delenv("GMAIL_QUERY_FILTER", raising=False)

        settings = Settings.from_env(dotenv_path=dotenv_file)

        assert settings.gemini_api_key == "key-do-secret-ci"
        assert settings.gemini_model == "gemini-2.5-flash"
        assert settings.spreadsheet_id == "sheet-123"
        assert settings.worksheet_name == "Rastreamento"
        assert settings.google_service_account_json == "sa.json"
        assert settings.gmail_oauth_token_json == "token.json"
        assert settings.gmail_lookback_days == 15
        assert settings.gmail_max_threads == 50
        assert settings.gmail_query_filter == ""

    def test_from_env_rejects_missing_required_vars_and_invalid_lookback(self) -> None:
        with pytest.raises(ConfigurationError, match="GEMINI_API_KEY.*GMAIL_OAUTH_TOKEN_JSON"):
            Settings.from_env(env={"SPREADSHEET_ID": "abc", "GOOGLE_SERVICE_ACCOUNT_JSON": "sa"})

        valid_base = {
            "GEMINI_API_KEY": "k",
            "SPREADSHEET_ID": "s",
            "GOOGLE_SERVICE_ACCOUNT_JSON": "sa",
            "GMAIL_OAUTH_TOKEN_JSON": "tok",
        }
        with pytest.raises(ConfigurationError, match="inteiro positivo"):
            Settings.from_env(env={**valid_base, "GMAIL_LOOKBACK_DAYS": "abc"})

        with pytest.raises(ConfigurationError, match=">= 1"):
            Settings.from_env(env={**valid_base, "GMAIL_LOOKBACK_DAYS": "0"})

        with pytest.raises(ConfigurationError, match="GMAIL_MAX_THREADS.*inteiro positivo"):
            Settings.from_env(env={**valid_base, "GMAIL_MAX_THREADS": "xyz"})

        with pytest.raises(ConfigurationError, match="GMAIL_MAX_THREADS.*>= 1"):
            Settings.from_env(env={**valid_base, "GMAIL_MAX_THREADS": "0"})

        custom = Settings.from_env(
            env={
                **valid_base,
                "GMAIL_MAX_THREADS": "25",
                "GMAIL_QUERY_FILTER": 'subject:"Convite"',
            }
        )
        assert custom.gmail_max_threads == 25
        assert custom.gmail_query_filter == 'subject:"Convite"'


class TestTriageController:
    """Valida o fluxo feliz, caminhos alternativos e isolamento de erros por thread."""

    def test_run_sync_processes_mixed_batch_with_delta_sync_and_hybrid_funnel(self) -> None:
        threads = [
            # 1. Inalterada -> ignorada pelo Delta Sync
            EmailThread(
                thread_id="t-skip",
                messages=[_make_message("m-skip-1", sender=OUR_SENDER)],
            ),
            # 2. Sem resposta -> resolvida localmente no Estágio 1
            EmailThread(
                thread_id="t-noreply",
                messages=[
                    _make_message(
                        "m-nr-1",
                        sender=OUR_SENDER,
                        recipient="espera@empresa.com",
                        sent_day=1,
                    )
                ],
            ),
            # 3. Bounce SMTP 5xx -> resolvida localmente no Estágio 1
            EmailThread(
                thread_id="t-bounce",
                messages=[
                    _make_message("m-b-1", sender=OUR_SENDER, recipient="errado@empresa.com"),
                    _make_message(
                        "m-b-2",
                        sender="Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
                        recipient=OUR_SENDER,
                        subject="Delivery Status Notification (Failure)",
                        content_type="multipart/report; report-type=delivery-status",
                        body="550 5.1.1 User unknown",
                    ),
                ],
            ),
            # 4. Resposta humana -> Estágio 2 (RESPONDIDO zera Dias_Vacuo)
            EmailThread(
                thread_id="t-reply",
                messages=[
                    _make_message(
                        "m-r-1",
                        sender=OUR_SENDER,
                        recipient="candidata@empresa.com",
                        sent_day=1,
                    ),
                    _make_message(
                        "m-r-2",
                        sender="Candidata <candidata@empresa.com>",
                        recipient=OUR_SENDER,
                        body="TOKEN_REPLY_CONFIRMADO: Confirmo presença quinta às 14h!",
                        sent_day=2,
                    ),
                ],
            ),
            # 5. Redirecionamento -> Estágio 2 (PIVOTAR_REDIRECIONADO extrai contato)
            EmailThread(
                thread_id="t-pivot",
                messages=[
                    _make_message(
                        "m-p-1",
                        sender=OUR_SENDER,
                        recipient="diretor@empresa.com",
                        sent_day=2,
                    ),
                    _make_message(
                        "m-p-2",
                        sender="Diretor <diretor@empresa.com>",
                        recipient=OUR_SENDER,
                        body="TOKEN_PIVOT: Fale com financeiro@empresa.com por favor.",
                        sent_day=3,
                    ),
                ],
            ),
        ]

        mailbox = FakeMailboxConnector(OUR_SENDER, threads)
        semantic = FakeSemanticConnector(
            {
                "TOKEN_REPLY_CONFIRMADO": {
                    "status": "RESPONDIDO",
                    "intent": "POSITIVO_CONFIRMADO",
                    "alternative_email": None,
                    "summary_context": "Confirmou presença para quinta-feira às 14h.",
                },
                "TOKEN_PIVOT": {
                    "status": "PIVOTAR_REDIRECIONADO",
                    "intent": "INDICOU_OUTRO_CONTATO",
                    "alternative_email": "Financeiro <financeiro@empresa.com>",
                    "summary_context": "Direcionou atendimento para o setor financeiro.",
                },
            }
        )
        repo = FakeTrackingRepository(initial_cursors={"t-skip": "m-skip-1"})

        controller = TriageController(
            mailbox_connector=mailbox,
            semantic_connector=semantic,
            tracking_repository=repo,
            lookback_days=30,
            reference_date=date(2026, 11, 6),
        )
        summary = controller.run_sync()

        assert summary.total_threads_fetched == 5
        assert summary.skipped_unchanged == 1
        assert summary.processed_protocol == 2
        assert summary.processed_semantic == 2
        assert summary.failed_threads == 0
        assert summary.rows_saved == 4
        assert mailbox.requested_lookback_days == [30]
        assert len(semantic.calls) == 2  # Gemini nunca foi chamado para t-skip, t-noreply, t-bounce

        assert len(repo.saved_batches) == 1
        saved_by_id = {row.thread_id: row for row in repo.saved_batches[0]}
        assert saved_by_id["t-noreply"].status == ThreadStatus.NO_REPLY
        assert saved_by_id["t-noreply"].days_without_reply == 5
        assert saved_by_id["t-bounce"].status == ThreadStatus.INVALID_BOUNCE
        assert saved_by_id["t-bounce"].intent == ReplyIntent.HARD_BOUNCE
        assert saved_by_id["t-reply"].status == ThreadStatus.REPLIED
        assert saved_by_id["t-reply"].days_without_reply == 0
        assert saved_by_id["t-reply"].direct_link == build_gmail_thread_url("t-reply")
        assert saved_by_id["t-pivot"].status == ThreadStatus.PIVOT_REDIRECTED
        assert saved_by_id["t-pivot"].alternative_email == "financeiro@empresa.com"

    def test_run_sync_isolates_gemini_error_and_contract_violation_per_thread(self) -> None:
        threads = [
            EmailThread(
                thread_id="t-timeout",
                messages=[
                    _make_message("m1", sender=OUR_SENDER),
                    _make_message(
                        "m2",
                        sender="a@b.com",
                        recipient=OUR_SENDER,
                        body="CASE_TIMEOUT",
                    ),
                ],
            ),
            EmailThread(
                thread_id="t-bad-contract",
                messages=[
                    _make_message("m3", sender=OUR_SENDER),
                    _make_message(
                        "m4",
                        sender="c@d.com",
                        recipient=OUR_SENDER,
                        body="CASE_BAD_CONTRACT",
                    ),
                ],
            ),
            EmailThread(
                thread_id="t-ok",
                messages=[
                    _make_message("m5", sender=OUR_SENDER),
                    _make_message("m6", sender="e@f.com", recipient=OUR_SENDER, body="CASE_OK"),
                ],
            ),
        ]

        mailbox = FakeMailboxConnector(OUR_SENDER, threads)
        semantic = FakeSemanticConnector(
            {
                "CASE_TIMEOUT": GeminiConnectorError("Timeout 15s"),
                "CASE_BAD_CONTRACT": {
                    "status": "PIVOTAR_REDIRECIONADO",
                    "intent": "INDICOU_OUTRO_CONTATO",
                    "alternative_email": None,  # Viola contrato
                    "summary_context": "Redirecionou sem e-mail.",
                },
                "CASE_OK": {
                    "status": "RESPONDIDO",
                    "intent": "RECUSADO",
                    "alternative_email": None,
                    "summary_context": "Agradeceu mas recusou o convite.",
                },
            }
        )
        repo = FakeTrackingRepository()

        controller = TriageController(
            mailbox_connector=mailbox,
            semantic_connector=semantic,
            tracking_repository=repo,
            reference_date=date(2026, 11, 6),
        )
        summary = controller.run_sync()

        assert summary.failed_threads == 2
        assert summary.processed_semantic == 1
        assert summary.rows_saved == 1
        assert len(repo.saved_batches) == 1
        assert [row.thread_id for row in repo.saved_batches[0]] == ["t-ok"]

    def test_run_sync_does_not_call_save_when_all_threads_are_unchanged(self) -> None:
        thread = EmailThread(
            thread_id="t-same",
            messages=[_make_message("m-last", sender=OUR_SENDER)],
        )
        repo = FakeTrackingRepository(initial_cursors={"t-same": "m-last"})
        controller = TriageController(
            mailbox_connector=FakeMailboxConnector(OUR_SENDER, [thread]),
            semantic_connector=FakeSemanticConnector({}),
            tracking_repository=repo,
        )

        summary = controller.run_sync()

        assert summary.skipped_unchanged == 1
        assert summary.rows_saved == 0
        assert repo.saved_batches == []

    def test_end_to_end_offline_wiring_preserves_manual_columns_in_sheets(self) -> None:
        """Liga GmailConnector, GeminiConnector e SheetsTrackingRepository reais com stubs I/O."""
        msg1_ms = str(int(datetime(2026, 11, 1, 9, 0, tzinfo=UTC).timestamp() * 1000))
        msg2_ms = str(int(datetime(2026, 11, 2, 11, 0, tzinfo=UTC).timestamp() * 1000))

        fake_gmail = FakeGmailService(
            profile_email="operacoes@organizacao.org.br",
            pages=[{"threads": [{"id": "t-e2e"}]}],
            threads_by_id={
                "t-e2e": {
                    "id": "t-e2e",
                    "messages": [
                        {
                            "id": "m-orig",
                            "internalDate": msg1_ms,
                            "payload": {
                                "mimeType": "text/plain",
                                "headers": [
                                    {"name": "From", "value": "operacoes@organizacao.org.br"},
                                    {"name": "To", "value": "parceiro@empresa.com.br"},
                                    {"name": "Subject", "value": "Parceria 2026"},
                                ],
                                "body": {"data": _b64url("Olá, topam conversar sobre parceria?")},
                            },
                        },
                        {
                            "id": "m-resp",
                            "internalDate": msg2_ms,
                            "payload": {
                                "mimeType": "text/plain",
                                "headers": [
                                    {"name": "From", "value": "Parceiro <parceiro@empresa.com.br>"},
                                    {"name": "To", "value": "operacoes@organizacao.org.br"},
                                    {"name": "Subject", "value": "Re: Parceria 2026"},
                                ],
                                "body": {"data": _b64url("Podemos falar terça às 10h!")},
                            },
                        },
                    ],
                }
            },
        )
        fake_gemini = FakeGenAIModelsClient(
            response_payload={
                "status": "RESPONDIDO",
                "intent": "DUVIDA_OU_REAGENDAR",
                "alternative_email": None,
                "summary_context": "Propôs conversar na terça-feira às 10h.",
            }
        )
        fake_worksheet = FakeWorksheet(
            initial_rows=[
                [
                    "t-e2e",
                    "parceiro@empresa.com.br",
                    "Parceria 2026",
                    "2026-11-01",
                    1,
                    "SEM_RESPOSTA",
                    "N/A",
                    "",
                    "Nenhuma resposta",
                    "https://mail.google.com/mail/u/0/#all/t-e2e",
                    "Gabriel",
                    "Acompanhar esta semana",
                    "m-orig",
                ]
            ]
        )

        controller = TriageController(
            mailbox_connector=GmailConnector(service=fake_gmail),
            semantic_connector=GeminiConnector(models_client=fake_gemini),
            tracking_repository=SheetsTrackingRepository(worksheet=fake_worksheet),
            lookback_days=30,
            reference_date=date(2026, 11, 6),
        )

        summary = controller.run_sync()

        assert summary.processed_semantic == 1
        assert summary.rows_saved == 1
        assert fake_worksheet.grid[1][4] == 0  # Dias_Vacuo zerado após RESPONDIDO
        assert fake_worksheet.grid[1][5] == "RESPONDIDO"
        assert fake_worksheet.grid[1][6] == "DUVIDA_OU_REAGENDAR"
        assert fake_worksheet.grid[1][10] == "Gabriel"  # K preservada
        assert fake_worksheet.grid[1][11] == "Acompanhar esta semana"  # L preservada
        assert fake_worksheet.grid[1][12] == json.loads('["m-resp"]')[0]
