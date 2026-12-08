"""Connectors para serviços externos. O connector só fala lá fora e desembrulha."""

from src.connectors.gemini_connector import GeminiConnector, GeminiConnectorError
from src.connectors.gmail_connector import GmailConnector, GmailConnectorError

__all__ = [
    "GeminiConnector",
    "GeminiConnectorError",
    "GmailConnector",
    "GmailConnectorError",
]
