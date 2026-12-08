"""Controller principal de triagem e rastreamento de e-mails outbound (RFC-0001 Seção 03).

Orquestra o ciclo completo sem acoplar às APIs concretas:
1. Lê os cursores salvos no repository (`Last_Message_ID`).
2. Busca as threads recentes no connector do Gmail.
3. Pula threads inalteradas (Delta Sync idempotente).
4. Resolve localmente bounces e ausências de resposta via `ProtocolTriageInspector`.
5. Quando há resposta de terceiro, consulta o connector semântico (Gemini) e valida
   a decisão na matriz de transição do domínio (`TriageDecision.from_raw_dict`).
6. Grava o lote final no repository preservando as colunas manuais K e L.
"""

import logging
from dataclasses import dataclass
from datetime import date

from src.connectors.gemini_connector import GeminiConnectorError
from src.domain import (
    ContractViolationError,
    MailboxConnectorPort,
    ProtocolTriageInspector,
    SemanticConnectorPort,
    TrackingRepositoryPort,
    TrackingRow,
    TriageDecision,
)

logger = logging.getLogger(__name__)


def build_gmail_thread_url(thread_id: str) -> str:
    """Monta o link direto para abrir a conversa exata no Gmail web."""
    return f"https://mail.google.com/mail/u/0/#all/{thread_id}"


@dataclass(frozen=True, slots=True)
class SyncSummary:
    """Resumo numérico da execução de um ciclo de sincronização."""

    total_threads_fetched: int
    skipped_unchanged: int
    processed_protocol: int
    processed_semantic: int
    failed_threads: int
    rows_saved: int


class TriageController:
    """Coordena o funil híbrido de triagem (Estágio 1 determinístico + Estágio 2 semântico)."""

    def __init__(
        self,
        mailbox_connector: MailboxConnectorPort,
        semantic_connector: SemanticConnectorPort,
        tracking_repository: TrackingRepositoryPort,
        lookback_days: int = 30,
        reference_date: date | None = None,
    ) -> None:
        """Recebe as portas injetadas para operar desacoplado de provedores específicos."""
        if lookback_days < 1:
            raise ValueError("lookback_days deve ser >= 1.")
        self._mailbox = mailbox_connector
        self._semantic = semantic_connector
        self._repository = tracking_repository
        self._lookback_days = lookback_days
        self._reference_date = reference_date

    def run_sync(self) -> SyncSummary:
        """Executa uma varredura ponta a ponta e persiste as atualizações em lote único."""
        outbound_email = self._mailbox.get_authenticated_address()
        inspector = ProtocolTriageInspector(outbound_account_email=outbound_email)

        processed_cursors = self._repository.load_processed_cursors()
        threads = self._mailbox.fetch_recent_outbound_threads(lookback_days=self._lookback_days)

        skipped_unchanged = 0
        processed_protocol = 0
        processed_semantic = 0
        failed_threads = 0
        rows_to_save: list[TrackingRow] = []

        for thread in threads:
            if processed_cursors.get(thread.thread_id) == thread.last_message_id:
                skipped_unchanged += 1
                continue

            decision = inspector.inspect(thread)
            if decision is not None:
                processed_protocol += 1
            else:
                try:
                    transcript = thread.format_transcript(outbound_email)
                    raw_payload = self._semantic.analyze_transcript(transcript)
                    decision = TriageDecision.from_raw_dict(raw_payload)
                    processed_semantic += 1
                except (GeminiConnectorError, ContractViolationError) as exc:
                    # Preserva o cursor antigo na planilha para reprocessamento no próximo ciclo
                    logger.warning(
                        "Falha na triagem semântica da thread %s "
                        "(cursor preservado para reprocessamento): %s",
                        thread.thread_id,
                        exc,
                    )
                    failed_threads += 1
                    continue

            initial = thread.initial_message
            days_elapsed = thread.days_elapsed_since_dispatch(
                decision.status,
                reference_date=self._reference_date,
            )

            rows_to_save.append(
                TrackingRow(
                    thread_id=thread.thread_id,
                    recipient=initial.recipient_email,
                    subject=initial.subject,
                    sent_date=initial.sent_at.date(),
                    days_without_reply=days_elapsed,
                    status=decision.status,
                    intent=decision.intent,
                    alternative_email=decision.alternative_email or "",
                    summary_context=decision.summary_context,
                    direct_link=build_gmail_thread_url(thread.thread_id),
                    last_message_id=thread.last_message_id,
                )
            )

        if rows_to_save:
            self._repository.save_tracking_rows(rows_to_save)

        summary = SyncSummary(
            total_threads_fetched=len(threads),
            skipped_unchanged=skipped_unchanged,
            processed_protocol=processed_protocol,
            processed_semantic=processed_semantic,
            failed_threads=failed_threads,
            rows_saved=len(rows_to_save),
        )
        logger.info(
            "Ciclo finalizado: total=%d ignoradas=%d protocolo=%d semantico=%d falhas=%d salvas=%d",
            summary.total_threads_fetched,
            summary.skipped_unchanged,
            summary.processed_protocol,
            summary.processed_semantic,
            summary.failed_threads,
            summary.rows_saved,
        )
        return summary
