"""Testes unitários do SheetsTrackingRepository e do isolamento das colunas manuais K e L."""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from src.domain import ReplyIntent, ThreadStatus, TrackingRow
from src.repositories import SheetsRepositoryError, SheetsTrackingRepository
from src.repositories.sheets_repository import (
    CURSOR_RANGES,
    HEADER_ROW,
    _load_service_account_info,
    build_row_update_ranges,
)

RANGE_COORDS_REGEX = re.compile(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$")


def _make_tracking_row(
    thread_id: str,
    last_message_id: str = "msg-last-1",
    status: ThreadStatus = ThreadStatus.NO_REPLY,
    intent: ReplyIntent = ReplyIntent.NOT_APPLICABLE,
    recipient: str = "contato@empresa.com.br",
    subject: str = "[PS 2026] Entrevista",
    days_without_reply: int = 3,
    alternative_email: str = "",
    summary_context: str = "Nenhuma resposta recebida até o momento.",
) -> TrackingRow:
    return TrackingRow(
        thread_id=thread_id,
        recipient=recipient,
        subject=subject,
        sent_date=date(2026, 11, 1),
        days_without_reply=days_without_reply,
        status=status,
        intent=intent,
        alternative_email=alternative_email,
        summary_context=summary_context,
        direct_link=f"https://mail.google.com/mail/u/0/#sent/{thread_id}",
        last_message_id=last_message_id,
    )


class FakeWorksheet:
    """Planilha em memória que simula batch_get, batch_update e append_rows."""

    def __init__(
        self,
        initial_rows: list[list[Any]] | None = None,
        fail_on_get: Exception | None = None,
        fail_on_update: Exception | None = None,
        fail_on_append: Exception | None = None,
    ) -> None:
        self.grid: list[list[Any]] = [list(HEADER_ROW)]
        if initial_rows:
            for r in initial_rows:
                padded = list(r) + [""] * max(0, 13 - len(r))
                self.grid.append(padded[:13])

        self.fail_on_get = fail_on_get
        self.fail_on_update = fail_on_update
        self.fail_on_append = fail_on_append

        self.batch_get_calls: list[list[str]] = []
        self.batch_update_calls: list[dict[str, Any]] = []
        self.append_rows_calls: list[dict[str, Any]] = []

    def batch_get(self, ranges: list[str]) -> list[list[list[Any]]]:
        self.batch_get_calls.append(list(ranges))
        if self.fail_on_get is not None:
            raise self.fail_on_get

        results: list[list[list[Any]]] = []
        for rng in ranges:
            if rng == "A2:A":
                results.append([[row[0]] if row[0] != "" else [] for row in self.grid[1:]])
            elif rng == "M2:M":
                results.append([[row[12]] if row[12] != "" else [] for row in self.grid[1:]])
            else:
                raise AssertionError(f"Range inesperado no batch_get: {rng}")
        return results

    def batch_update(
        self,
        data: list[dict[str, Any]],
        value_input_option: Any = "RAW",
    ) -> dict[str, Any]:
        self.batch_update_calls.append(
            {"data": list(data), "value_input_option": value_input_option}
        )
        if self.fail_on_update is not None:
            raise self.fail_on_update

        for entry in data:
            match = RANGE_COORDS_REGEX.match(entry["range"])
            assert match is not None, f"Range inválido: {entry['range']}"
            start_col, start_row = match.group(1), int(match.group(2))
            end_col = match.group(3) or start_col
            end_row = int(match.group(4) or start_row)

            assert start_row == end_row
            c_start = ord(start_col) - ord("A")
            c_end = ord(end_col) - ord("A")
            values = entry["values"][0]
            for offset, col_idx in enumerate(range(c_start, c_end + 1)):
                self.grid[start_row - 1][col_idx] = values[offset]

        return {"totalUpdatedCells": len(data)}

    def append_rows(
        self,
        values: list[list[Any]],
        value_input_option: Any = "RAW",
        table_range: str | None = None,
    ) -> dict[str, Any]:
        self.append_rows_calls.append(
            {
                "values": [list(v) for v in values],
                "value_input_option": value_input_option,
                "table_range": table_range,
            }
        )
        if self.fail_on_append is not None:
            raise self.fail_on_append

        for row_values in values:
            padded = list(row_values) + [""] * max(0, 13 - len(row_values))
            self.grid.append(padded[:13])

        return {"updates": {"updatedRows": len(values)}}


class TestSheetsTrackingRepository:
    """Garante idempotência de leitura/escrita e preservação integral das colunas K e L."""

    def test_load_processed_cursors_reads_columns_a_and_m_and_ignores_blanks(self) -> None:
        ws = FakeWorksheet(
            initial_rows=[
                ["thread-1", "a@b.com", "Assunto 1", "2026-11-01", 2, "SEM_RESPOSTA",
                 "N/A", "", "Sem resposta", "https://mail/1", "Maria", "Nota 1", "msg-10"],
                ["", "", "", "", "", "", "", "", "", "", "", "", ""],
                ["thread-2", "c@d.com", "Assunto 2", "2026-11-01", 0, "RESPONDIDO",
                 "POSITIVO_CONFIRMADO", "", "Confirmado", "https://mail/2", "João", "", ""],
            ]
        )
        repo = SheetsTrackingRepository(worksheet=ws)

        cursors = repo.load_processed_cursors()

        assert ws.batch_get_calls == [CURSOR_RANGES]
        assert cursors == {"thread-1": "msg-10", "thread-2": ""}

    def test_build_row_update_ranges_never_targets_manual_columns_k_or_l(self) -> None:
        row = _make_tracking_row("thread-1", last_message_id="msg-new")

        ranges = build_row_update_ranges(row_idx=5, row=row)

        assert len(ranges) == 2
        assert ranges[0]["range"] == "A5:J5"
        assert len(ranges[0]["values"][0]) == 10
        assert ranges[1] == {"range": "M5", "values": [["msg-new"]]}

        for item in ranges:
            assert "K" not in item["range"]
            assert "L" not in item["range"]

    def test_build_row_update_ranges_rejects_header_row(self) -> None:
        row = _make_tracking_row("thread-1")
        with pytest.raises(ValueError, match="row_idx deve ser >= 2"):
            build_row_update_ranges(row_idx=1, row=row)

    def test_save_tracking_rows_preserves_manual_columns_k_and_l_on_update(self) -> None:
        ws = FakeWorksheet(
            initial_rows=[
                ["thread-1", "old@b.com", "Assunto", "2026-11-01", 3, "SEM_RESPOSTA",
                 "N/A", "", "Aguardando", "https://mail/1", "Maria", "Reagendado p/ sexta", "m1"],
            ]
        )
        repo = SheetsTrackingRepository(worksheet=ws)
        repo.load_processed_cursors()

        updated_row = _make_tracking_row(
            thread_id="thread-1",
            last_message_id="m2",
            status=ThreadStatus.REPLIED,
            intent=ReplyIntent.POSITIVE_CONFIRMED,
            days_without_reply=0,
            summary_context="Confirmou presença na entrevista.",
        )

        repo.save_tracking_rows([updated_row])

        assert len(ws.batch_update_calls) == 1
        call = ws.batch_update_calls[0]
        assert call["value_input_option"] == "RAW"
        assert [entry["range"] for entry in call["data"]] == ["A2:J2", "M2"]
        assert ws.append_rows_calls == []

        # Verifica diretamente na grade simulada que K (índice 10) e L (índice 11) ficaram intactas
        assert ws.grid[1][5] == "RESPONDIDO"
        assert ws.grid[1][10] == "Maria"
        assert ws.grid[1][11] == "Reagendado p/ sexta"
        assert ws.grid[1][12] == "m2"

    def test_save_tracking_rows_mixes_updates_and_appends_in_single_batch_each(self) -> None:
        ws = FakeWorksheet(
            initial_rows=[
                ["thread-1", "a@b.com", "Assunto 1", "2026-11-01", 1, "SEM_RESPOSTA",
                 "N/A", "", "Aguardando", "https://mail/1", "Ana", "Contato VIP", "m1"],
            ]
        )
        repo = SheetsTrackingRepository(worksheet=ws)
        repo.load_processed_cursors()

        existing_update = _make_tracking_row(
            thread_id="thread-1",
            last_message_id="m2",
            status=ThreadStatus.PIVOT_REDIRECTED,
            intent=ReplyIntent.REDIRECTED_CONTACT,
            alternative_email="novo@b.com",
            summary_context="Redirecionou para novo@b.com.",
        )
        brand_new = _make_tracking_row(
            thread_id="thread-2",
            last_message_id="m10",
            subject="=HYPERLINK_INJECTION_TEST",
        )

        repo.save_tracking_rows([existing_update, brand_new])

        assert len(ws.batch_update_calls) == 1
        assert len(ws.append_rows_calls) == 1

        append_call = ws.append_rows_calls[0]
        assert append_call["value_input_option"] == "RAW"
        assert append_call["table_range"] == "A1:M1"
        assert len(append_call["values"]) == 1
        appended_row = append_call["values"][0]
        assert len(appended_row) == 13
        assert appended_row[0] == "thread-2"
        assert appended_row[10] == ""  # K (Responsavel) em branco
        assert appended_row[11] == ""  # L (Notas_Equipe) em branco
        assert appended_row[12] == "m10"  # M (Last_Message_ID)

        # Garante que uma segunda gravação na mesma sessão reconhece thread-2 na linha 3
        brand_new_followup = _make_tracking_row(
            thread_id="thread-2",
            last_message_id="m11",
            days_without_reply=4,
        )
        repo.save_tracking_rows([brand_new_followup])
        assert [entry["range"] for entry in ws.batch_update_calls[1]["data"]] == ["A3:J3", "M3"]

    def test_save_tracking_rows_with_empty_list_does_no_io(self) -> None:
        ws = FakeWorksheet()
        repo = SheetsTrackingRepository(worksheet=ws)

        repo.save_tracking_rows([])

        assert ws.batch_get_calls == []
        assert ws.batch_update_calls == []
        assert ws.append_rows_calls == []

    def test_save_tracking_rows_loads_cursors_automatically_if_not_loaded_yet(self) -> None:
        ws = FakeWorksheet(
            initial_rows=[
                ["thread-1", "a@b.com", "Assunto", "2026-11-01", 1, "SEM_RESPOSTA",
                 "N/A", "", "Aguardando", "https://mail/1", "Carlos", "Manter", "m1"],
            ]
        )
        repo = SheetsTrackingRepository(worksheet=ws)

        # Chama save direto sem chamar load_processed_cursors antes
        repo.save_tracking_rows([_make_tracking_row("thread-1", last_message_id="m2")])

        assert len(ws.batch_get_calls) == 1
        assert len(ws.batch_update_calls) == 1
        assert ws.append_rows_calls == []
        assert ws.grid[1][10] == "Carlos"
        assert ws.grid[1][11] == "Manter"

    def test_save_tracking_rows_deduplicates_same_thread_keeping_latest(self) -> None:
        ws = FakeWorksheet()
        repo = SheetsTrackingRepository(worksheet=ws)
        repo.load_processed_cursors()

        first = _make_tracking_row("thread-dup", last_message_id="m1", days_without_reply=1)
        latest = _make_tracking_row("thread-dup", last_message_id="m2", days_without_reply=2)

        repo.save_tracking_rows([first, latest])

        assert len(ws.append_rows_calls) == 1
        rows_sent = ws.append_rows_calls[0]["values"]
        assert len(rows_sent) == 1
        assert rows_sent[0][4] == 2
        assert rows_sent[0][12] == "m2"

    def test_load_service_account_info_supports_inline_json_and_file_path(
        self, tmp_path: Path
    ) -> None:
        payload = {"type": "service_account", "client_email": "bot@proj.iam.gserviceaccount.com"}
        inline_result = _load_service_account_info(json.dumps(payload))
        assert inline_result == payload

        cred_file = tmp_path / "service_account.json"
        cred_file.write_text(json.dumps(payload), encoding="utf-8")
        file_result = _load_service_account_info(str(cred_file))
        assert file_result == payload

    def test_load_service_account_info_rejects_missing_file_and_invalid_json(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(SheetsRepositoryError, match="não encontrado"):
            _load_service_account_info(str(tmp_path / "inexistente.json"))

        with pytest.raises(SheetsRepositoryError, match="inválido"):
            _load_service_account_info("{json-quebrado")

        with pytest.raises(SheetsRepositoryError, match="não pode ser vazia"):
            _load_service_account_info("   ")

    def test_wraps_worksheet_api_errors_into_sheets_repository_error(self) -> None:
        ws_fail_get = FakeWorksheet(fail_on_get=RuntimeError("HTTP 503"))
        repo_get = SheetsTrackingRepository(worksheet=ws_fail_get)
        with pytest.raises(SheetsRepositoryError, match="HTTP 503"):
            repo_get.load_processed_cursors()

        ws_fail_update = FakeWorksheet(
            initial_rows=[
                ["thread-1", "a@b.com", "Assunto", "2026-11-01", 1, "SEM_RESPOSTA",
                 "N/A", "", "Aguardando", "https://mail/1", "", "", "m1"],
            ],
            fail_on_update=RuntimeError("HTTP 429 Quota exceeded"),
        )
        repo_update = SheetsTrackingRepository(worksheet=ws_fail_update)
        repo_update.load_processed_cursors()
        with pytest.raises(SheetsRepositoryError, match="HTTP 429"):
            repo_update.save_tracking_rows([_make_tracking_row("thread-1", last_message_id="m2")])

        ws_fail_append = FakeWorksheet(fail_on_append=RuntimeError("Connection reset"))
        repo_append = SheetsTrackingRepository(worksheet=ws_fail_append)
        repo_append.load_processed_cursors()
        with pytest.raises(SheetsRepositoryError, match="Connection reset"):
            repo_append.save_tracking_rows([_make_tracking_row("thread-new")])
