"""Ponto de entrada do motor de triagem e rastreamento de e-mails outbound."""

import logging

from src.config import ConfigurationError, Settings
from src.connectors import (
    GeminiConnector,
    GmailConnector,
    GmailConnectorError,
)
from src.controllers import SyncSummary, TriageController
from src.repositories import SheetsRepositoryError, SheetsTrackingRepository

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    """Configura formato padrão de logs operacionais sem vazar conteúdo sensível."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def run_application() -> SyncSummary:
    """Carrega configurações, instancia connectors/repository e executa um ciclo de triagem."""
    settings = Settings.from_env()

    mailbox_connector = GmailConnector(
        token_json=settings.gmail_oauth_token_json,
        max_threads=settings.gmail_max_threads,
        query_filter=settings.gmail_query_filter,
    )
    semantic_connector = GeminiConnector(
        api_key=settings.gemini_api_key,
        model_name=settings.gemini_model,
    )
    tracking_repository = SheetsTrackingRepository(
        spreadsheet_id=settings.spreadsheet_id,
        service_account_json=settings.google_service_account_json,
        worksheet_name=settings.worksheet_name,
    )

    controller = TriageController(
        mailbox_connector=mailbox_connector,
        semantic_connector=semantic_connector,
        tracking_repository=tracking_repository,
        lookback_days=settings.gmail_lookback_days,
    )
    return controller.run_sync()


def main() -> int:
    """Entrypoint CLI retornando código de saída compatível com GitHub Actions."""
    configure_logging()
    try:
        run_application()
    except (ConfigurationError, GmailConnectorError, SheetsRepositoryError) as exc:
        logger.error("Execução interrompida por erro fatal de configuração/infraestrutura: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
