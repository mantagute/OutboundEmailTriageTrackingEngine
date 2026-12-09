"""Configuração e carregamento de variáveis de ambiente (.env local ou GitHub Secrets).

Escrito com biblioteca padrão do Python (sem `pydantic-settings` ou `python-dotenv` direto),
mantendo o controle de validação e precedência do ambiente dentro de casa.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from src.connectors.gemini_connector import DEFAULT_GEMINI_MODEL
from src.connectors.gmail_connector import DEFAULT_MAX_THREADS
from src.repositories.sheets_repository import DEFAULT_WORKSHEET_NAME


class ConfigurationError(Exception):
    """Erro de configuração obrigatória ausente ou com formato inválido."""


def _parse_dotenv_file(dotenv_path: Path) -> dict[str, str]:
    """Lê um arquivo `.env` simples suportando comentários `#`, prefixo `export` e aspas."""
    if not dotenv_path.is_file():
        return {}

    parsed: dict[str, str] = {}
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue

        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue

        value = raw_value.strip()
        if value and value[0] in ('"', "'"):
            quote_char = value[0]
            closing_idx = value.find(quote_char, 1)
            if closing_idx != -1:
                value = value[1:closing_idx]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()

        parsed[key] = value

    return parsed


@dataclass(frozen=True, slots=True)
class Settings:
    """Configurações imutáveis necessárias para executar o ciclo de sincronização."""

    gemini_api_key: str
    spreadsheet_id: str
    google_service_account_json: str
    gmail_oauth_token_json: str
    gemini_model: str = DEFAULT_GEMINI_MODEL
    worksheet_name: str = DEFAULT_WORKSHEET_NAME
    gmail_lookback_days: int = 30
    gmail_max_threads: int = DEFAULT_MAX_THREADS
    gmail_query_filter: str = ""

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        dotenv_path: Path | None = None,
    ) -> "Settings":
        """Carrega configurações validando variáveis obrigatórias e tipos numéricos.

        Quando `env` não é informado, lê o `.env` local (se existir) e sobrescreve com
        `os.environ`, garantindo que segredos injetados no CI sempre tenham prioridade.
        """
        if env is None:
            merged_env: dict[str, str] = _parse_dotenv_file(dotenv_path or Path(".env"))
            merged_env.update(os.environ)
            source: Mapping[str, str] = merged_env
        else:
            source = env

        required_vars = (
            "GEMINI_API_KEY",
            "SPREADSHEET_ID",
            "GOOGLE_SERVICE_ACCOUNT_JSON",
            "GMAIL_OAUTH_TOKEN_JSON",
        )
        missing = [name for name in required_vars if not str(source.get(name, "")).strip()]
        if missing:
            raise ConfigurationError(
                f"Variáveis de ambiente obrigatórias ausentes: {', '.join(missing)}"
            )

        raw_lookback = str(source.get("GMAIL_LOOKBACK_DAYS", "30")).strip() or "30"
        try:
            lookback_days = int(raw_lookback)
        except ValueError as exc:
            raise ConfigurationError(
                f"GMAIL_LOOKBACK_DAYS deve ser um inteiro positivo (recebido '{raw_lookback}')."
            ) from exc

        if lookback_days < 1:
            raise ConfigurationError(
                f"GMAIL_LOOKBACK_DAYS deve ser >= 1 (recebido {lookback_days})."
            )

        raw_max_threads = str(source.get("GMAIL_MAX_THREADS", str(DEFAULT_MAX_THREADS))).strip()
        raw_max_threads = raw_max_threads or str(DEFAULT_MAX_THREADS)
        try:
            max_threads = int(raw_max_threads)
        except ValueError as exc:
            raise ConfigurationError(
                f"GMAIL_MAX_THREADS deve ser um inteiro positivo (recebido '{raw_max_threads}')."
            ) from exc

        if max_threads < 1:
            raise ConfigurationError(
                f"GMAIL_MAX_THREADS deve ser >= 1 (recebido {max_threads})."
            )

        gemini_model = str(source.get("GEMINI_MODEL", "")).strip() or DEFAULT_GEMINI_MODEL
        worksheet_name = str(source.get("WORKSHEET_NAME", "")).strip() or DEFAULT_WORKSHEET_NAME
        gmail_query_filter = str(source.get("GMAIL_QUERY_FILTER", "")).strip()

        return cls(
            gemini_api_key=str(source["GEMINI_API_KEY"]).strip(),
            gemini_model=gemini_model,
            spreadsheet_id=str(source["SPREADSHEET_ID"]).strip(),
            worksheet_name=worksheet_name,
            google_service_account_json=str(source["GOOGLE_SERVICE_ACCOUNT_JSON"]).strip(),
            gmail_oauth_token_json=str(source["GMAIL_OAUTH_TOKEN_JSON"]).strip(),
            gmail_lookback_days=lookback_days,
            gmail_max_threads=max_threads,
            gmail_query_filter=gmail_query_filter,
        )
