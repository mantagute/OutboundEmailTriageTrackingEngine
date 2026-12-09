"""Connector para a Gmail API (leitura de threads enviadas e parser MIME/RFC 5322).

Segue a regra de ouro de connectors: guarda apenas a autenticação OAuth 2.0 (escopo estrito
`gmail.readonly`), o timeout explícito de rede (TIMEOUT_SECONDS) e a tradução dos payloads
brutos da API para entidades do domínio (`EmailThread`, `EmailMessage`). Não decide regra de
triagem nem toca na planilha.
"""

import argparse
import base64
import html
import json
import logging
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol

import google_auth_httplib2
import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from src.domain.entities import EmailMessage, EmailThread, normalize_email_address

GMAIL_SCOPES: list[str] = ["https://www.googleapis.com/auth/gmail.readonly"]
DEFAULT_TIMEOUT_SECONDS = 15
DEFAULT_MAX_RESULTS_PER_PAGE = 100
DEFAULT_MAX_THREADS = 50

logger = logging.getLogger(__name__)

HTML_SCRIPT_STYLE_REGEX = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
HTML_TAG_REGEX = re.compile(r"<[^>]+>")
WHITESPACE_LINES_REGEX = re.compile(r"\n{3,}")


class GmailConnectorError(Exception):
    """Falha de credencial OAuth, token inválido/expirado ou erro de comunicação na Gmail API."""


class GmailServiceProtocol(Protocol):
    """Contrato mínimo do serviço Gmail para permitir injeção de stub nos testes offline."""

    def users(self) -> Any:
        """Retorna o recurso `users` da Gmail API."""
        ...


def _load_oauth_token_info(source: str) -> dict[str, Any]:
    """Carrega o token OAuth 2.0 a partir de JSON inline (CI Secret) ou caminho de arquivo local."""
    cleaned = source.strip() if source else ""
    if not cleaned:
        raise GmailConnectorError("Credencial GMAIL_OAUTH_TOKEN_JSON não pode ser vazia.")

    if cleaned.startswith("{"):
        raw_json = cleaned
    else:
        path = Path(cleaned)
        if not path.is_file():
            raise GmailConnectorError(
                f"Arquivo de token OAuth do Gmail não encontrado: '{cleaned}'."
            )
        try:
            raw_json = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise GmailConnectorError(
                f"Falha ao ler arquivo de token OAuth '{cleaned}': {exc}"
            ) from exc

    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise GmailConnectorError(f"JSON do token OAuth do Gmail inválido: {exc}") from exc

    if not isinstance(parsed, dict):
        raise GmailConnectorError("Token OAuth do Gmail deve ser um objeto JSON válido.")

    return parsed


def _build_credentials(token_source: str) -> Credentials:
    """Reconstrói credenciais OAuth 2.0 e renova o access token quando expirado."""
    info = _load_oauth_token_info(token_source)
    try:
        creds = Credentials.from_authorized_user_info(info, scopes=GMAIL_SCOPES)
    except Exception as exc:
        raise GmailConnectorError(f"Estrutura inválida no token OAuth do Gmail: {exc}") from exc

    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as exc:
            raise GmailConnectorError(
                f"Falha ao renovar token OAuth do Gmail (refresh_token expirado/revogado): {exc}"
            ) from exc

    if not creds.valid:
        raise GmailConnectorError(
            "Token OAuth do Gmail inválido. Gere um novo executando: "
            "python -m src.connectors.gmail_connector --auth"
        )

    return creds


def run_interactive_oauth_flow(
    client_secret_path: str = "credentials.json",
    token_output_path: str = "token.json",
) -> Path:
    """Executa o fluxo OAuth 2.0 local no navegador e grava o `token.json` com refresh_token."""
    secret_file = Path(client_secret_path)
    if not secret_file.is_file():
        raise GmailConnectorError(
            f"Arquivo de Client Secret OAuth não encontrado: '{client_secret_path}'."
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(secret_file), GMAIL_SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    output_path = Path(token_output_path)
    output_path.write_text(creds.to_json(), encoding="utf-8")
    return output_path


def _decode_base64url(encoded: str) -> str:
    """Decodifica conteúdo base64url da Gmail API adicionando padding `=` quando omitido."""
    if not encoded:
        return ""
    padded = encoded + "=" * (-len(encoded) % 4)
    raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
    return raw_bytes.decode("utf-8", errors="replace")


def _strip_html_tags(raw_html: str) -> str:
    """Remove scripts, estilos e tags HTML para extrair texto legível quando não há text/plain."""
    if not raw_html:
        return ""
    without_scripts = HTML_SCRIPT_STYLE_REGEX.sub(" ", raw_html)
    without_tags = HTML_TAG_REGEX.sub(" ", without_scripts)
    unescaped = html.unescape(without_tags)
    lines = [line.strip() for line in unescaped.splitlines()]
    compact = "\n".join(line for line in lines if line)
    return WHITESPACE_LINES_REGEX.sub("\n\n", compact).strip()


def _collect_mime_parts(
    part: dict[str, Any],
    plain_chunks: list[str],
    html_chunks: list[str],
) -> None:
    """Percorre recursivamente partes MIME separando texto plano/DSN de HTML."""
    mime_type = str(part.get("mimeType", "")).lower()
    body_data = part.get("body", {}).get("data")

    if body_data and mime_type in ("text/plain", "message/delivery-status"):
        decoded = _decode_base64url(str(body_data)).strip()
        if decoded:
            plain_chunks.append(decoded)
    elif body_data and mime_type == "text/html":
        decoded_html = _decode_base64url(str(body_data)).strip()
        if decoded_html:
            html_chunks.append(decoded_html)

    for child in part.get("parts", []) or []:
        if isinstance(child, dict):
            _collect_mime_parts(child, plain_chunks, html_chunks)


def _extract_plain_text_body(payload: dict[str, Any]) -> str:
    """Extrai o corpo textual priorizando `text/plain` e `message/delivery-status` sobre HTML."""
    plain_chunks: list[str] = []
    html_chunks: list[str] = []
    _collect_mime_parts(payload, plain_chunks, html_chunks)

    if plain_chunks:
        return "\n".join(plain_chunks)
    if html_chunks:
        return _strip_html_tags("\n".join(html_chunks))
    return ""


def _extract_headers_map(payload: dict[str, Any]) -> dict[str, str]:
    """Indexa cabeçalhos RFC 5322 em minúsculas para consulta direta."""
    headers_map: dict[str, str] = {}
    for entry in payload.get("headers", []) or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "")).strip().lower()
        if name:
            headers_map[name] = str(entry.get("value", "")).strip()
    return headers_map


def _parse_message_timestamp(raw_message: dict[str, Any], date_header: str) -> datetime:
    """Converte `internalDate` (epoch ms) ou o cabeçalho RFC 2822 `Date` para datetime UTC."""
    internal_ms = raw_message.get("internalDate")
    if internal_ms not in (None, ""):
        try:
            return datetime.fromtimestamp(int(internal_ms) / 1000, tz=UTC)
        except (TypeError, ValueError, OSError):
            pass

    if date_header:
        try:
            parsed_dt = parsedate_to_datetime(date_header)
            if parsed_dt.tzinfo is None:
                return parsed_dt.replace(tzinfo=UTC)
            return parsed_dt.astimezone(UTC)
        except (TypeError, ValueError):
            pass

    msg_id = raw_message.get("id", "<sem-id>")
    raise GmailConnectorError(
        f"Mensagem '{msg_id}' sem timestamp válido (`internalDate` e cabeçalho `Date` ausentes)."
    )


def parse_gmail_message(raw_message: dict[str, Any]) -> EmailMessage:
    """Desembrulha um recurso `Message` (format=full) da Gmail API em `EmailMessage`."""
    payload = raw_message.get("payload") or {}
    headers = _extract_headers_map(payload)

    message_id = str(raw_message.get("id", "")).strip()
    sender = headers.get("from", "")
    recipient = headers.get("to", "")
    subject = headers.get("subject", "")
    content_type = headers.get("content-type") or str(payload.get("mimeType", "text/plain"))
    auto_submitted = headers.get("auto-submitted")
    sent_at = _parse_message_timestamp(raw_message, headers.get("date", ""))
    body_text = _extract_plain_text_body(payload)

    return EmailMessage(
        message_id=message_id,
        sender=sender,
        recipient=recipient,
        subject=subject,
        sent_at=sent_at,
        content_type=content_type,
        auto_submitted=auto_submitted,
        body_text=body_text,
    )


def parse_gmail_thread(raw_thread: dict[str, Any]) -> EmailThread:
    """Desembrulha um recurso `Thread` da Gmail API na entidade `EmailThread` do domínio."""
    thread_id = str(raw_thread.get("id", "")).strip()
    raw_messages = raw_thread.get("messages") or []
    parsed_messages = [parse_gmail_message(msg) for msg in raw_messages]
    return EmailThread(thread_id=thread_id, messages=parsed_messages)


class GmailConnector:
    """Implementa `MailboxConnectorPort` falando com a Gmail REST API sob timeout explícito."""

    TIMEOUT_SECONDS = DEFAULT_TIMEOUT_SECONDS  # quem está fora sempre tem prazo

    def __init__(
        self,
        token_json: str | None = None,
        service: GmailServiceProtocol | None = None,
        max_threads: int | None = None,
        query_filter: str = "",
    ) -> None:
        """Autentica via OAuth 2.0 (`gmail.readonly`) ou recebe serviço injetado para testes."""
        if max_threads is not None and max_threads < 1:
            raise ValueError("max_threads deve ser >= 1.")
        self._max_threads = max_threads
        self._query_filter = query_filter.strip()

        if service is not None:
            self._service = service
        else:
            creds = _build_credentials(token_json or "")
            base_http = httplib2.Http(timeout=self.TIMEOUT_SECONDS)
            authorized_http = google_auth_httplib2.AuthorizedHttp(creds, http=base_http)
            try:
                self._service = build(
                    "gmail",
                    "v1",
                    http=authorized_http,
                    cache_discovery=False,
                )
            except Exception as exc:
                raise GmailConnectorError(
                    f"Falha ao inicializar cliente da Gmail API: {exc}"
                ) from exc

    def get_authenticated_address(self) -> str:
        """Consulta o perfil da conta autenticada e devolve o e-mail normalizado."""
        try:
            profile = self._service.users().getProfile(userId="me").execute()
        except Exception as exc:
            raise GmailConnectorError(
                f"Falha ao obter perfil da conta autenticada no Gmail: {exc}"
            ) from exc

        raw_email = str(profile.get("emailAddress", "")).strip()
        normalized = normalize_email_address(raw_email)
        if not normalized or "@" not in normalized:
            raise GmailConnectorError("Gmail API não retornou um endereço de e-mail válido.")
        return normalized

    def fetch_recent_outbound_threads(self, lookback_days: int = 30) -> list[EmailThread]:
        """Lista threads iniciadas na caixa de saída dentro da janela e busca o histórico full."""
        if lookback_days < 1:
            raise ValueError("lookback_days deve ser >= 1.")

        query = f"in:sent newer_than:{lookback_days}d"
        if self._query_filter:
            query = f"{query} {self._query_filter}"

        thread_ids: list[str] = []
        seen_ids: set[str] = set()
        page_token: str | None = None

        try:
            while True:
                page_limit = DEFAULT_MAX_RESULTS_PER_PAGE
                if self._max_threads is not None:
                    remaining = self._max_threads - len(thread_ids)
                    if remaining <= 0:
                        break
                    page_limit = min(DEFAULT_MAX_RESULTS_PER_PAGE, remaining)

                list_kwargs: dict[str, Any] = {
                    "userId": "me",
                    "q": query,
                    "maxResults": page_limit,
                }
                if page_token:
                    list_kwargs["pageToken"] = page_token

                list_resp = self._service.users().threads().list(**list_kwargs).execute()
                for item in list_resp.get("threads", []) or []:
                    tid = str(item.get("id", "")).strip()
                    if tid and tid not in seen_ids:
                        seen_ids.add(tid)
                        thread_ids.append(tid)
                        if self._max_threads is not None and len(thread_ids) >= self._max_threads:
                            break

                if self._max_threads is not None and len(thread_ids) >= self._max_threads:
                    break

                page_token = list_resp.get("nextPageToken")
                if not page_token:
                    break

            logger.info("Gmail: %d thread(s) selecionadas para busca '%s'.", len(thread_ids), query)

            threads: list[EmailThread] = []
            total = len(thread_ids)
            for idx, tid in enumerate(thread_ids, start=1):
                raw_thread = (
                    self._service.users()
                    .threads()
                    .get(userId="me", id=tid, format="full")
                    .execute()
                )
                if idx % 20 == 0 or idx == total:
                    logger.info("Gmail: carregadas %d/%d threads...", idx, total)
                if not raw_thread.get("messages"):
                    continue
                threads.append(parse_gmail_thread(raw_thread))
        except GmailConnectorError:
            raise
        except Exception as exc:
            raise GmailConnectorError(
                f"Falha ao buscar threads enviadas na Gmail API: {exc}"
            ) from exc

        return threads


def _cli() -> None:
    """Ponto de entrada CLI para gerar o `token.json` OAuth 2.0 localmente."""
    parser = argparse.ArgumentParser(description="Autenticação OAuth 2.0 do GmailConnector.")
    parser.add_argument(
        "--auth",
        action="store_true",
        help="Abre o navegador para autorizar a conta e gerar o arquivo token.json.",
    )
    parser.add_argument(
        "--credentials",
        default="credentials.json",
        help="Caminho do OAuth Client Secret JSON (padrão: credentials.json).",
    )
    parser.add_argument(
        "--token-out",
        default="token.json",
        help="Caminho onde o token gerado será salvo (padrão: token.json).",
    )
    args = parser.parse_args()

    if args.auth:
        saved_path = run_interactive_oauth_flow(
            client_secret_path=args.credentials,
            token_output_path=args.token_out,
        )
        print(f"Token OAuth salvo com sucesso em: {saved_path}")


if __name__ == "__main__":
    _cli()
