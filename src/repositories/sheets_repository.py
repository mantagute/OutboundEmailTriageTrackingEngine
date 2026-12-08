"""Repository de persistência no Google Sheets (aba `Rastreamento`).

A única camada que fala com a planilha operacional. Lê o mapa de cursores (`Thread_ID` ->
`Last_Message_ID`) e grava linhas novas ou atualizadas em lote sem decidir regra de negócio.
As colunas manuais `K` (`Responsavel`) e `L` (`Notas_Equipe`) nunca são sobrescritas nas
atualizações de linhas existentes.
"""

import json
from pathlib import Path
from typing import Any, Protocol

import gspread

from src.domain.entities import TrackingRow

DEFAULT_WORKSHEET_NAME = "Rastreamento"

HEADER_ROW: list[str] = [
    "Thread_ID",
    "Destinatario",
    "Assunto",
    "Data_Envio",
    "Dias_Vacuo",
    "Status",
    "Intencao",
    "Contato_Alternativo",
    "Resumo_Contexto",
    "Link_Direto",
    "Responsavel",
    "Notas_Equipe",
    "Last_Message_ID",
]

CURSOR_RANGES: list[str] = ["A2:A", "M2:M"]


class SheetsRepositoryError(Exception):
    """Falha de credencial, abertura da planilha ou I/O na API do Google Sheets."""


class WorksheetProtocol(Protocol):
    """Contrato mínimo da aba do Google Sheets para permitir testes offline sem rede."""

    def batch_get(self, ranges: list[str]) -> list[list[list[Any]]]:
        """Lê múltiplos intervalos da planilha em uma única chamada."""
        ...

    def batch_update(
        self,
        data: list[dict[str, Any]],
        value_input_option: Any = "RAW",
    ) -> Any:
        """Atualiza múltiplos intervalos em lote na planilha."""
        ...

    def append_rows(
        self,
        values: list[list[Any]],
        value_input_option: Any = "RAW",
        table_range: str | None = None,
    ) -> Any:
        """Anexa novas linhas ao final da tabela especificada."""
        ...


def build_row_update_ranges(row_idx: int, row: TrackingRow) -> list[dict[str, Any]]:
    """Monta os intervalos parciais de atualização para uma linha existente.

    Atualiza estritamente `A{idx}:J{idx}` (dados da triagem) e `M{idx}` (cursor),
    deixando as colunas manuais `K` e `L` intocadas pela automação.
    """
    if row_idx < 2:
        raise ValueError(
            f"row_idx deve ser >= 2 para preservar o cabeçalho da planilha (recebido {row_idx})."
        )

    return [
        {
            "range": f"A{row_idx}:J{row_idx}",
            "values": [row.to_automation_columns()],
        },
        {
            "range": f"M{row_idx}",
            "values": [[row.last_message_id]],
        },
    ]


def _load_service_account_info(source: str) -> dict[str, Any]:
    """Carrega credenciais da Service Account a partir de JSON inline ou caminho de arquivo."""
    cleaned = source.strip() if source else ""
    if not cleaned:
        raise SheetsRepositoryError("Credencial GOOGLE_SERVICE_ACCOUNT_JSON não pode ser vazia.")

    if cleaned.startswith("{"):
        raw_json = cleaned
    else:
        path = Path(cleaned)
        if not path.is_file():
            raise SheetsRepositoryError(
                f"Arquivo de credenciais da Service Account não encontrado: '{cleaned}'."
            )
        try:
            raw_json = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SheetsRepositoryError(
                f"Falha ao ler arquivo de credenciais '{cleaned}': {exc}"
            ) from exc

    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise SheetsRepositoryError(
            f"JSON de credenciais da Service Account inválido: {exc}"
        ) from exc

    if not isinstance(parsed, dict):
        raise SheetsRepositoryError(
            "Credenciais da Service Account devem ser um objeto JSON válido."
        )

    return parsed


class SheetsTrackingRepository:
    """Implementa `TrackingRepositoryPort` usando `gspread` com escrita em lote idempotente."""

    def __init__(
        self,
        spreadsheet_id: str | None = None,
        service_account_json: str | None = None,
        worksheet_name: str = DEFAULT_WORKSHEET_NAME,
        worksheet: WorksheetProtocol | None = None,
    ) -> None:
        """Conecta na aba alvo do Google Sheets ou recebe uma aba injetada para testes offline."""
        if worksheet is not None:
            self._worksheet = worksheet
        else:
            cleaned_id = spreadsheet_id.strip() if spreadsheet_id else ""
            if not cleaned_id:
                raise SheetsRepositoryError(
                    "SPREADSHEET_ID é obrigatório quando worksheet não é injetado."
                )
            info = _load_service_account_info(service_account_json or "")
            try:
                client = gspread.service_account_from_dict(info)
                spreadsheet = client.open_by_key(cleaned_id)
                self._worksheet = spreadsheet.worksheet(worksheet_name)
            except Exception as exc:
                raise SheetsRepositoryError(
                    f"Falha ao abrir aba '{worksheet_name}' da planilha '{cleaned_id}': {exc}"
                ) from exc

        self._row_index_by_thread_id: dict[str, int] = {}
        self._state_loaded: bool = False
        self._next_row_index: int = 2

    def load_processed_cursors(self) -> dict[str, str]:
        """Lê `A2:A` e `M2:M` em uma única chamada e devolve `{thread_id: last_message_id}`."""
        try:
            response = self._worksheet.batch_get(CURSOR_RANGES)
        except Exception as exc:
            raise SheetsRepositoryError(
                f"Falha ao ler cursores de estado na planilha: {exc}"
            ) from exc

        col_a: list[list[Any]] = response[0] if len(response) > 0 else []
        col_m: list[list[Any]] = response[1] if len(response) > 1 else []

        cursors: dict[str, str] = {}
        row_index_map: dict[str, int] = {}

        for offset, cell_row in enumerate(col_a):
            row_idx = offset + 2
            thread_id = str(cell_row[0]).strip() if cell_row else ""
            if not thread_id:
                continue

            last_msg_id = ""
            if offset < len(col_m) and col_m[offset]:
                last_msg_id = str(col_m[offset][0]).strip()

            cursors[thread_id] = last_msg_id
            row_index_map[thread_id] = row_idx

        self._row_index_by_thread_id = row_index_map
        self._next_row_index = max(row_index_map.values(), default=1) + 1
        self._state_loaded = True
        return cursors

    def save_tracking_rows(self, rows: list[TrackingRow]) -> None:
        """Persiste linhas novas e atualizações em lote preservando as colunas manuais K e L."""
        if not rows:
            return

        if not self._state_loaded:
            self.load_processed_cursors()

        # Deduplica mantendo a última versão por thread_id e preservando a ordem do lote
        deduped_by_thread: dict[str, TrackingRow] = {}
        for row in rows:
            deduped_by_thread[row.thread_id] = row

        update_payloads: list[dict[str, Any]] = []
        new_rows_payload: list[list[str | int]] = []
        new_thread_ids: list[str] = []

        for thread_id, row in deduped_by_thread.items():
            existing_idx = self._row_index_by_thread_id.get(thread_id)
            if existing_idx is not None:
                update_payloads.extend(build_row_update_ranges(existing_idx, row))
            else:
                # Linhas novas nascem com K (Responsavel) e L (Notas_Equipe) em branco
                new_rows_payload.append(
                    [*row.to_automation_columns(), "", "", row.last_message_id]
                )
                new_thread_ids.append(thread_id)

        if update_payloads:
            try:
                self._worksheet.batch_update(update_payloads, value_input_option="RAW")
            except Exception as exc:
                raise SheetsRepositoryError(
                    f"Falha ao atualizar linhas existentes em lote na planilha: {exc}"
                ) from exc

        if new_rows_payload:
            try:
                self._worksheet.append_rows(
                    new_rows_payload,
                    value_input_option="RAW",
                    table_range="A1:M1",
                )
            except Exception as exc:
                raise SheetsRepositoryError(
                    f"Falha ao inserir novas linhas em lote na planilha: {exc}"
                ) from exc

            for thread_id in new_thread_ids:
                self._row_index_by_thread_id[thread_id] = self._next_row_index
                self._next_row_index += 1
