"""MyZap platform adapter for Hermes Agent.

Adapter for connecting any Hermes Agent profile to the MyZap WhatsApp API.
It polls MyZap's incremental messages API, sends Hermes replies through
``POST /mensagens/texto`` and can also upload attachments through
``POST /mensagens/midia`` for document/image/video/voice flows when the
gateway emits media files. Inbound media messages are accepted as first-class
events: the adapter keeps the raw attachment metadata, generates a readable
summary when MyZap does not provide text, and only falls back to text events
when the Hermes runtime does not expose a dedicated media message type.

Directory plugin install shape:

    ~/.hermes/profiles/<profile-name>/plugins/myzap/plugin.yaml
    ~/.hermes/profiles/<profile-name>/plugins/myzap/__init__.py

Pip install shape is also supported through the ``hermes_agent.plugins`` entry
point declared in pyproject.toml.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import sqlite3
import math
import mimetypes
import json
import logging
import os
import re
import sys
import time
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import CodeType
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode, urlparse

try:  # Hermes already depends on httpx; keep an explicit guard for plugin checks.
    import httpx
    HTTPX_AVAILABLE = True
except Exception:  # pragma: no cover - exercised only when dependency missing
    httpx = None  # type: ignore[assignment]
    HTTPX_AVAILABLE = False

try:
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult, cache_audio_from_url
    from gateway.session import build_session_key
except (ImportError, ModuleNotFoundError):  # pragma: no cover - lightweight stubs for standalone unit tests
    from dataclasses import dataclass, field
    from enum import Enum

    class Platform(Enum):
        MYZAP = "myzap"

        @classmethod
        def _missing_(cls, value):
            if value == "myzap":
                return cls.MYZAP
            return None

    @dataclass
    class PlatformConfig:
        enabled: bool = False
        extra: Dict[str, Any] = field(default_factory=dict)

    class MessageType(Enum):
        TEXT = "text"
        VOICE = "voice"
        AUDIO = "audio"
        PHOTO = "photo"
        IMAGE = "image"
        VIDEO = "video"
        STICKER = "sticker"
        DOCUMENT = "document"
        FILE = "file"

    @dataclass
    class _SessionSource:
        platform: Platform
        chat_id: str
        chat_name: Optional[str] = None
        chat_type: str = "dm"
        user_id: Optional[str] = None
        user_name: Optional[str] = None
        message_id: Optional[str] = None
        profile: Optional[str] = None

    @dataclass
    class MessageEvent:
        text: str
        message_type: MessageType = MessageType.TEXT
        source: Any = None
        raw_message: Any = None
        message_id: Optional[str] = None
        reply_to_message_id: Optional[str] = None
        reply_to_text: Optional[str] = None
        media_urls: List[str] = field(default_factory=list)
        media_types: List[str] = field(default_factory=list)
        timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @dataclass
    class SendResult:
        success: bool
        message_id: Optional[str] = None
        error: Optional[str] = None
        raw_response: Any = None
        retryable: bool = False

    class BasePlatformAdapter:
        def __init__(self, config: PlatformConfig, platform: Platform):
            self.config = config
            self.platform = platform
            self.name = platform.value
            self._running = True

        def _mark_connected(self) -> None:
            return None

        def _mark_disconnected(self) -> None:
            return None

        def build_source(self, chat_id: str, chat_name: Optional[str] = None, chat_type: str = "dm", user_id: Optional[str] = None, user_name: Optional[str] = None, message_id: Optional[str] = None, **kwargs: Any) -> _SessionSource:
            return _SessionSource(self.platform, str(chat_id), chat_name, chat_type, str(user_id) if user_id else None, user_name, message_id, getattr(self, '_owner_profile', None))

        def set_owner_profile(self, profile_name: Optional[str]) -> None:
            self._owner_profile = profile_name if profile_name != 'default' else None

        def _session_key_profile(self, source: Any = None) -> Optional[str]:
            return getattr(source, 'profile', None) or getattr(self, '_owner_profile', None)

        async def handle_message(self, event: MessageEvent) -> None:
            return None

    async def cache_audio_from_url(url: str, ext: str = ".ogg", retries: int = 2) -> str:
        del ext, retries
        return url

    def build_session_key(source: Any, **kwargs: Any) -> str:
        plataforma = getattr(getattr(source, "platform", None), "value", "myzap")
        perfil = kwargs.get('profile') or 'main'
        return f"agent:{perfil}:{plataforma}:dm:{getattr(source, 'chat_id', '')}"

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://api.myzap.net/api/v1"
DEFAULT_POLL_INTERVAL_SECONDS = 10.0
DEFAULT_POLL_LOOKBACK_SECONDS = 120.0
DEFAULT_LIMIT = 100
MAX_MESSAGE_LENGTH = 4096
DEDUP_WINDOW_SECONDS = 15 * 60
DEDUP_MAX_SIZE = 5000
RECONNECT_BACKOFF_SECONDS = (2, 5, 10, 30, 60)
DEFAULT_REQUIRED_PROFILE = ""
WIDGET_DESTINATION_RE = re.compile(r"^widget_(?:[a-f0-9]{14}|[a-f0-9]{48})$")
MAX_CREDENCIAIS_MCP_SESSAO = 5000
ATRASO_AGRUPAMENTO_TEXTO_PADRAO_SEGUNDOS = 25.0
ATRASO_AGRUPAMENTO_TEXTO_LONGO_PADRAO_SEGUNDOS = 35.0
LIMITE_TEXTO_LONGO_AGRUPAMENTO = 1024
URL_CHAT_WIDGET_MYZAP = "https://www.myzap.net/chat-widget"
URL_API_PUBLICA_MYZAP = "https://api.myzap.net/api"

def _carregar_registro_credenciais_mcp():
    """Mantém o mesmo registro em memória entre recargas do módulo do plugin."""
    import importlib.util

    nome = "_hermes_myzap_credenciais_mcp_estaveis"
    modulo = sys.modules.get(nome)
    if modulo is not None:
        return modulo
    caminho = Path(__file__).with_name("credenciais_mcp_estaveis.py")
    especificacao = importlib.util.spec_from_file_location(nome, caminho)
    if especificacao is None or especificacao.loader is None:
        raise ImportError(f"Registro de credenciais MyZap indisponível: {caminho}")
    modulo = importlib.util.module_from_spec(especificacao)
    sys.modules[nome] = modulo
    try:
        especificacao.loader.exec_module(modulo)
    except Exception:
        sys.modules.pop(nome, None)
        raise
    return modulo


_registro_credenciais_mcp = _carregar_registro_credenciais_mcp()
_credenciais_mcp_por_sessao = _registro_credenciais_mcp.credenciais_mcp
_credenciais_mcp_lock = _registro_credenciais_mcp.trava_credenciais_mcp
HOME_CHANNEL_NOTICE_PREFIX = "no home channel is set for myzap"
FILTERED_RUNTIME_STATUS_TERMS = (
    "gateway shutting down",
    "Skipping concurrent compression",
    "interrupting current task",
    "already received a different message under this message id",
    "hermes is restarting",
    "plugins updated automatically",
    "hermes plugins auto-update off",
    "needs your review; nothing was changed. run `hermes plugins update",
    "needs a newer hermes; nothing was changed. run `hermes update`",
    "could not be applied automatically. run `hermes plugins update",
)
DEFAULT_STATE_FILENAME = "myzap_poll_state.json"


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "sim"}


def _env(name: str, default: str = "") -> str:
    if name == "HERMES_HOME":
        try:
            from hermes_constants import get_hermes_home

            return str(get_hermes_home())
        except ImportError:
            pass
    try:
        from hermes_cli.config import get_env_value
    except ImportError:
        return os.getenv(name, default).strip()
    try:
        from agent.secret_scope import (
            build_profile_secret_scope, current_secret_scope, is_multiplex_active,
            reset_secret_scope, set_secret_scope,
        )
        from hermes_constants import get_hermes_home
    except ImportError:
        value = get_env_value(name)
    else:
        if is_multiplex_active() and current_secret_scope() is None:
            diretorio_perfil = get_hermes_home()
            identificador_escopo = set_secret_scope(
                build_profile_secret_scope(diretorio_perfil), profile_home=str(diretorio_perfil)
            )
            try:
                value = get_env_value(name)
            finally:
                reset_secret_scope(identificador_escopo)
        else:
            value = get_env_value(name)
    return default if value is None else str(value).strip()


def ler_numero_configuracao(
    extra: Dict[str, Any],
    chave: str,
    nome_variavel_ambiente: str,
    valor_padrao: float,
) -> float:
    """Leia um número não negativo da configuração ou do ambiente."""
    valor = extra.get(chave) if chave in extra else _env(nome_variavel_ambiente)
    try:
        numero = float(valor) if valor not in (None, "") else float(valor_padrao)
    except (TypeError, ValueError):
        return float(valor_padrao)
    if not math.isfinite(numero) or numero < 0:
        return float(valor_padrao)
    return numero


def _current_profile() -> str:
    return _env("HERMES_PROFILE_NAME") or _env("HERMES_PROFILE")


def _required_profile() -> str:
    return _env("MYZAP_HERMES_PROFILE", DEFAULT_REQUIRED_PROFILE)


def _profile_allowed() -> bool:
    """Allow any profile unless MYZAP_HERMES_PROFILE explicitly restricts it."""
    current = _current_profile()
    required = _required_profile()
    return not current or not required or current == required


def _base_url_from(extra: Dict[str, Any] | None = None) -> str:
    extra = extra or {}
    return str(extra.get("base_url") or _env("MYZAP_BASE_URL", DEFAULT_API_BASE)).rstrip("/")


def _api_key_from(extra: Dict[str, Any] | None = None) -> str:
    extra = extra or {}
    return str(extra.get("api_key") or _env("MYZAP_API_KEY") or "").strip()


def _state_path_from(extra: Dict[str, Any] | None = None) -> Path:
    extra = extra or {}
    explicit = str(extra.get("state_path") or _env("MYZAP_STATE_PATH") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    hermes_home = _env("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(hermes_home).expanduser() / "runtime" / DEFAULT_STATE_FILENAME


def _headers(api_key: str) -> Dict[str, str]:
    return {
        "X-API-Key": api_key,
        "Accept": "application/json",
        "User-Agent": "Hermes-MyZap-Plugin/0.2",
    }


def _parse_allowed(raw: str) -> set[str]:
    return {item.strip() for item in raw.split(",") if item.strip()}


def _normalizar_item_filtro(valor: Any) -> str:
    return str(valor or "").strip().casefold()


def _valor_contexto_por_caminho(contexto: Dict[str, Any], caminho: str) -> str:
    atual: Any = contexto
    for parte in str(caminho or "").split("."):
        parte = parte.strip()
        if not parte:
            continue
        if not isinstance(atual, dict):
            return ""
        atual = atual.get(parte)
    if isinstance(atual, (dict, list)):
        return json.dumps(atual, ensure_ascii=False, default=str)
    return str(atual or "").strip()


def _corresponde_padrao_contexto(valor: str, padrao: str) -> bool:
    valor_normalizado = _normalizar_item_filtro(valor)
    padrao_normalizado = _normalizar_item_filtro(padrao)
    if not padrao_normalizado:
        return False
    if padrao_normalizado.endswith("*"):
        return valor_normalizado.startswith(padrao_normalizado[:-1])
    return valor_normalizado == padrao_normalizado


def _contexto_permitido_por_filtro(contexto: Dict[str, Any], filtros: set[str]) -> bool:
    if not filtros:
        return True
    for filtro in filtros:
        if "=" not in filtro:
            continue
        caminho, valores = filtro.split("=", 1)
        valor_contexto = _valor_contexto_por_caminho(contexto, caminho)
        for padrao in valores.split("|"):
            if _corresponde_padrao_contexto(valor_contexto, padrao):
                return True
    return False


def _contexto_negado_por_filtro(contexto: Dict[str, Any], filtros: set[str]) -> bool:
    if not filtros:
        return False
    for filtro in filtros:
        if "=" not in filtro:
            continue
        caminho, valores = filtro.split("=", 1)
        valor_contexto = _valor_contexto_por_caminho(contexto, caminho)
        for padrao in valores.split("|"):
            if _corresponde_padrao_contexto(valor_contexto, padrao):
                return True
    return False


def normalize_number(value: Any) -> str:
    """Normalize a phone/JID-ish value to digits only where possible."""
    text = str(value or "").strip()
    if "@" in text:
        text = text.split("@", 1)[0]
    return "".join(ch for ch in text if ch.isdigit())


def is_widget_destination(value: Any) -> bool:
    return bool(WIDGET_DESTINATION_RE.fullmatch(str(value or "").strip()))


def analisar_destino_envio(destino: str) -> Optional[Tuple[str, Optional[str]]]:
    texto = str(destino or "").strip()
    if is_widget_destination(texto):
        return texto, None
    if not re.fullmatch(r"\+?[0-9\s().-]+(?:@s\.whatsapp\.net)?", texto):
        return None
    numero = normalize_number(texto)
    return (numero, None) if 7 <= len(numero) <= 15 else None


def validar_destino_envio(destino: str) -> bool:
    return analisar_destino_envio(destino) is not None


def is_public_operational_notice(content: Any) -> bool:
    """Suppress Hermes setup/onboarding notices from public widget transcripts."""
    text = str(content or "").strip().lower()
    return text.startswith(HOME_CHANNEL_NOTICE_PREFIX) and "/sethome" in text


def is_filtered_runtime_status(content: Any) -> bool:
    """Suppress local Hermes runtime compaction statuses before they reach MyZap."""
    text = str(content or "").casefold()
    if text.strip() == 'suporte_humano_encaminhado':
        return True
    return any(term.casefold() in text for term in FILTERED_RUNTIME_STATUS_TERMS)


def iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return datetime.now(timezone.utc)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def extract_messages(payload: Any) -> List[Dict[str, Any]]:
    """Accept common MyZap list shapes and return message dictionaries."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("mensagens", "messages", "dados", "data", "items", "registros"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = extract_messages(value)
            if nested:
                return nested
    return []


def message_attachments(message: Dict[str, Any]) -> List[Dict[str, Any]]:
    attachments: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for key in ("arquivos", "arquivosMensagem", "attachments", "media"):
        value = message.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    signature = "|".join(
                        str(item.get(campo) or "").strip()
                        for campo in ("id", "nome", "fileName", "url", "downloadUrl")
                    )
                    if signature in seen:
                        continue
                    seen.add(signature)
                    attachments.append(item)
    normalized: List[Dict[str, Any]] = []
    for item in attachments:
        nome = str(item.get("nome") or item.get("fileName") or item.get("filename") or "arquivo").strip() or "arquivo"
        mime_type = str(item.get("mimeType") or item.get("mime_type") or item.get("mimetype") or "").strip()
        tipo = str(item.get("tipo") or item.get("type") or "").strip().lower()
        url = str(item.get("url") or item.get("link") or item.get("downloadUrl") or "").strip()
        normalized.append({
            **item,
            "nome": nome,
            "mimeType": mime_type,
            "tipo": tipo,
            "url": url,
        })
    return normalized


def attachment_url(attachment: Dict[str, Any]) -> str:
    return str(attachment.get("url") or attachment.get("link") or attachment.get("downloadUrl") or "").strip()


def attachment_mime_type(attachment: Dict[str, Any]) -> str:
    return str(attachment.get("mimeType") or attachment.get("mime_type") or attachment.get("mimetype") or "").strip()


def attachment_name(attachment: Dict[str, Any]) -> str:
    return str(attachment.get("nome") or attachment.get("fileName") or attachment.get("filename") or "arquivo").strip() or "arquivo"


def safe_download_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def attachment_kind(attachment: Dict[str, Any]) -> str:
    tipo = str(attachment.get("tipo") or "").strip().lower()
    mime = str(attachment.get("mimeType") or attachment.get("mime_type") or "").strip().lower()
    nome = str(attachment.get("nome") or "").strip().lower()

    if tipo in {"imagem", "image"} or mime.startswith("image/"):
        if mime == "image/webp" or nome.endswith(".webp"):
            return "sticker"
        return "image"
    if tipo in {"video"} or mime.startswith("video/"):
        return "video"
    if tipo in {"audio", "voice"} or mime.startswith("audio/") or mime == "application/ogg":
        return "audio"
    if tipo in {"figurinha", "sticker"} or nome.endswith(".webp"):
        return "sticker"
    return "document"


def message_media_summary(message: Dict[str, Any]) -> str:
    attachments = message_attachments(message)
    if not attachments:
        return ""

    if len(attachments) == 1:
        attachment = attachments[0]
        kind = attachment_kind(attachment)
        nome = str(attachment.get("nome") or "").strip()
        if kind == "image":
            return f"🖼️ Imagem enviada{f': {nome}' if nome else ''}"
        if kind == "video":
            return f"🎬 Vídeo enviado{f': {nome}' if nome else ''}"
        if kind == "audio":
            return f"🎤 Áudio enviado{f': {nome}' if nome else ''}"
        if kind == "sticker":
            return f"✨ Figurinha enviada{f': {nome}' if nome else ''}"
        return f"📎 Arquivo enviado{f': {nome}' if nome else ''}"

    kinds = Counter(attachment_kind(attachment) for attachment in attachments)
    if len(kinds) == 1:
        kind = next(iter(kinds))
        if kind == "image":
            return f"🖼️ {len(attachments)} imagens anexadas"
        if kind == "video":
            return f"🎬 {len(attachments)} vídeos anexados"
        if kind == "audio":
            return f"🎤 {len(attachments)} áudios anexados"
        if kind == "sticker":
            return f"✨ {len(attachments)} figurinhas anexadas"
    return f"📎 {len(attachments)} arquivos anexados"


def message_primary_kind(message: Dict[str, Any]) -> str:
    attachments = message_attachments(message)
    if not attachments:
        return ""
    return attachment_kind(attachments[0])


def message_identity(message: Dict[str, Any]) -> str:
    for key in ("messageId", "message_id", "id", "idMensagem"):
        value = message.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    seed = "|".join(str(message.get(k, "")) for k in ("conversaId", "numero", "criadoEm", "conteudo", "texto"))
    return hashlib.sha256(seed.encode("utf-8", errors="ignore")).hexdigest()[:24]


def message_reply_to_id(message: Dict[str, Any]) -> str:
    for key in ("replyToMessageId", "reply_to_message_id", "mensagemRespondidaId", "mensagem_respondida_id"):
        value = message.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    for key in ("mensagemRespondida", "mensagem_respondida", "replyTo", "reply_to"):
        valor = message.get(key)
        if isinstance(valor, dict):
            for campo in ("messageId", "message_id", "id", "idMensagem"):
                identificador = valor.get(campo)
                if identificador is not None and str(identificador).strip():
                    return str(identificador).strip()
    return ""


def message_reply_to_text(message: Dict[str, Any]) -> str:
    for key in ("replyToText", "reply_to_text"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("mensagemRespondida", "mensagem_respondida", "replyTo", "reply_to"):
        valor = message.get(key)
        if isinstance(valor, dict):
            for campo in ("conteudo", "texto", "text", "mensagem", "message", "body"):
                texto = valor.get(campo)
                if isinstance(texto, str) and texto.strip():
                    return texto.strip()
    return ""


def message_text(message: Dict[str, Any]) -> str:
    for key in ("conteudo", "texto", "mensagem", "message", "body"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return message_media_summary(message)


def is_media_summary_text(text: str) -> bool:
    normalized = str(text or "").strip().lower()
    return bool(normalized) and any(
        normalized.startswith(prefix)
        for prefix in (
            "🎤 áudio enviado",
            "áudio enviado",
            "audio enviado",
            "🖼️ imagem enviada",
            "imagem enviada",
            "🎬 vídeo enviado",
            "vídeo enviado",
            "video enviado",
            "📎 arquivo enviado",
            "arquivo enviado",
        )
    )


def _message_type_for_kind(kind: str):
    desired = {
        "audio": ("VOICE", "AUDIO"),
        "image": ("IMAGE", "PHOTO"),
        "video": ("VIDEO",),
        "sticker": ("STICKER",),
        "document": ("DOCUMENT", "FILE"),
    }.get(kind, ())
    for candidate in desired:
        member = getattr(MessageType, candidate, None)
        if member is not None:
            return member
    return MessageType.TEXT


def _audio_extension_for_attachment(attachment: Dict[str, Any]) -> str:
    mime_type = attachment_mime_type(attachment).lower()
    nome = attachment_name(attachment).lower()
    if "ogg" in mime_type or nome.endswith((".ogg", ".opus")):
        return ".ogg"
    if "webm" in mime_type or nome.endswith(".webm"):
        return ".webm"
    if "mpeg" in mime_type or "mp3" in mime_type or nome.endswith(".mp3"):
        return ".mp3"
    if "wav" in mime_type or nome.endswith(".wav"):
        return ".wav"
    if "m4a" in mime_type or "mp4" in mime_type or nome.endswith((".m4a", ".mp4")):
        return ".m4a"
    return ".ogg"


def message_direction(message: Dict[str, Any]) -> str:
    return str(message.get("direcao") or message.get("direction") or message.get("tipo") or "").lower()


def is_inbound(message: Dict[str, Any]) -> bool:
    direction = message_direction(message)
    if not direction:
        return not bool(message.get("fromMe") or message.get("from_me") or message.get("enviadaPorMim"))
    return any(token in direction for token in ("receb", "inbound", "entrada", "cliente"))


def message_number(message: Dict[str, Any]) -> str:
    candidates: Iterable[Any] = (
        message.get("numero"),
        message.get("telefone"),
        message.get("remoteJid"),
        message.get("chatId"),
        (message.get("contato") or {}).get("numero") if isinstance(message.get("contato"), dict) else None,
        (message.get("conversa") or {}).get("numero") if isinstance(message.get("conversa"), dict) else None,
    )
    for candidate in candidates:
        normalized = normalize_number(candidate)
        if normalized:
            return normalized
    return ""


def message_destination(message: Dict[str, Any]) -> str:
    """Return the safest reply destination for MyZap.

    WhatsApp conversations use numeric phone/JID values, while the embedded
    widget stores synthetic visitor identifiers such as ``widget_<hash>`` in
    ``remoteJid``/``numeroWhatsapp``. The Hermes gateway later calls
    ``send(chat_id=source.chat_id, ...)`` without raw message metadata, so the
    adapter must preserve the widget identifier as the chat id. Reducing a
    widget id to digits only makes replies go to an invalid WhatsApp number and
    never appear in the embedded chat.
    """
    for key in ("remoteJid", "numeroWhatsapp", "numero", "telefone", "chatId"):
        value = message.get(key)
        if value is None:
            continue
        raw = str(value).strip()
        if not raw:
            continue
        if is_widget_destination(raw):
            return raw
        if raw.startswith("widget_"):
            return ""
        normalized = normalize_number(raw)
        if normalized:
            return normalized
    for parent in ("contato", "conversa"):
        value = message.get(parent)
        if isinstance(value, dict):
            nested = message_destination(value)
            if nested:
                return nested
    return ""


def message_chat_id(message: Dict[str, Any]) -> str:
    for key in ("conversaId", "conversa_id", "chatId", "remoteJid"):
        value = message.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return message_number(message)


def message_sender_name(message: Dict[str, Any]) -> str:
    for key in ("nome", "pushName", "contatoNome", "name"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for parent in ("contato", "conversa"):
        value = message.get(parent)
        if isinstance(value, dict):
            for key in ("nome", "pushName", "name"):
                nested = value.get(key)
                if isinstance(nested, str) and nested.strip():
                    return nested.strip()
    return message_number(message) or "MyZap"


def limitar_texto_contexto(valor: Any, limite: int = 2000) -> str:
    if isinstance(valor, (dict, list)):
        texto = json.dumps(valor, ensure_ascii=False, default=str)
    else:
        texto = str(valor or "")
    texto = texto.strip()
    if len(texto) <= limite:
        return texto
    return texto[:limite] + "..."


def valor_identificacao_externa(message: Dict[str, Any], chaves: Iterable[str]) -> str:
    for key in chaves:
        value = message.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    for parent in ("chatWidgetSessao", "chat_widget_sessao", "sessaoWidget", "sessao_widget", "widget", "sessao", "conversa"):
        value = message.get(parent)
        if isinstance(value, dict):
            nested = valor_identificacao_externa(value, chaves)
            if nested:
                return nested
    return ""


def usuario_externo_id(message: Dict[str, Any]) -> str:
    return valor_identificacao_externa(
        message,
        ("usuarioExternoId", "usuario_externo_id", "externalUserId", "external_user_id"),
    )


def usuario_externo_nome(message: Dict[str, Any]) -> str:
    return valor_identificacao_externa(
        message,
        ("usuarioExternoNome", "usuario_externo_nome", "externalUserName", "external_user_name"),
    )


def contexto_externo_widget(message: Dict[str, Any]) -> Dict[str, Any]:
    for key in ("contextoExterno", "contexto_externo", "externalContext", "external_context"):
        value = message.get(key)
        if isinstance(value, dict):
            return value
        if isinstance(value, str) and value.strip():
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, dict) else {"valor": value.strip()}
            except Exception:
                return {"valor": value.strip()}
    for parent in ("chatWidgetSessao", "chat_widget_sessao", "sessaoWidget", "sessao_widget", "widget", "sessao", "conversa"):
        value = message.get(parent)
        if isinstance(value, dict):
            nested = contexto_externo_widget(value)
            if nested:
                return nested
    return {}


def visitante_id(message: Dict[str, Any]) -> str:
    return valor_identificacao_externa(
        message,
        ("visitanteId", "visitante_id", "visitorId", "visitor_id"),
    )


def widget_public_id(message: Dict[str, Any]) -> str:
    valor = valor_identificacao_externa(
        message,
        ("widgetPublicId", "widget_public_id", "publicId", "public_id"),
    )
    if is_widget_destination(valor):
        return valor
    destino = message_destination(message)
    return destino if is_widget_destination(destino) else ""


def link_conversa_widget_myzap(message: Dict[str, Any]) -> str:
    """Monte o link público persistente da conversa, quando a API o informar."""
    public_id = widget_public_id(message)
    id_visitante = visitante_id(message)
    if not public_id or not id_visitante:
        return ""
    parametros = urlencode({
        "publicId": public_id,
        "visitanteId": id_visitante,
        "apiUrl": URL_API_PUBLICA_MYZAP,
    })
    return f"{URL_CHAT_WIDGET_MYZAP}?{parametros}"


def configuracao_credencial_mcp_widget(message: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    contexto = contexto_externo_widget(message)
    servidor = str(contexto.get("mcp_preferido") or "").strip()
    if not servidor or not re.fullmatch(r"[A-Za-z0-9_-]+", servidor):
        return None

    parametro = str(contexto.get(f"mcp_{servidor}_parametro_credencial") or "").strip()
    credencial = usuario_externo_id(message)
    if servidor == 'geranet_nfe' and not credencial:
        parametro = 'chave_api'
        return servidor, parametro, ''
    if not parametro or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", parametro) or not credencial:
        return None

    return servidor, parametro, credencial


def identificador_remetente_mensagem(mensagem: Dict[str, Any], destino: str, identificador_conversa: str, identificar_widget_pelo_destino: bool = False) -> str:
    """Não propagar credenciais protegidas como identidade operacional do gateway."""
    if is_widget_destination(destino) and (identificar_widget_pelo_destino or configuracao_credencial_mcp_widget(mensagem)):
        return destino
    return usuario_externo_id(mensagem) or destino or identificador_conversa


def estrutura_codigo_executavel(codigo: CodeType) -> Dict[str, Any]:
    """Descreva bytecode e constantes sem caminhos, endereços ou valores globais."""
    def descrever_constante(valor: Any) -> Any:
        if isinstance(valor, CodeType):
            return estrutura_codigo_executavel(valor)
        if isinstance(valor, bytes):
            return {'bytes': valor.hex()}
        if isinstance(valor, slice):
            return {'fatia': [descrever_constante(valor.start), descrever_constante(valor.stop), descrever_constante(valor.step)]}
        if isinstance(valor, tuple):
            return {'tupla': [descrever_constante(item) for item in valor]}
        if isinstance(valor, frozenset):
            return {'conjunto': sorted((descrever_constante(item) for item in valor), key=lambda item: json.dumps(item, sort_keys=True))}
        if valor is None or isinstance(valor, (str, int, float, bool)):
            return valor
        raise ValueError('CONSTANTE_CODIGO_NAO_SUPORTADA')

    return {
        'instrucoes': codigo.co_code.hex(), 'constantes': [descrever_constante(valor) for valor in codigo.co_consts],
        'nomes': list(codigo.co_names), 'variaveis': list(codigo.co_varnames), 'livres': list(codigo.co_freevars),
        'celulas': list(codigo.co_cellvars), 'argumentos': codigo.co_argcount, 'posicionais': codigo.co_posonlyargcount,
        'nomeados': codigo.co_kwonlyargcount, 'marcadores': codigo.co_flags, 'excecoes': codigo.co_exceptiontable.hex(),
    }


def impressao_codigo_funcao(funcao: Any) -> Optional[str]:
    if funcao is None:
        return None
    estrutura = estrutura_codigo_executavel(funcao.__code__)
    return hashlib.sha256(json.dumps(estrutura, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def registrar_credencial_mcp_sessao(chave_sessao: str, message: Dict[str, Any]) -> None:
    configuracao = configuracao_credencial_mcp_widget(message)
    if not chave_sessao:
        return

    with _credenciais_mcp_lock:
        anterior = _credenciais_mcp_por_sessao.get(chave_sessao)
        if anterior is not None:
            for identificador, valor in list(_credenciais_mcp_por_sessao.items()):
                if valor is anterior:
                    del _credenciais_mcp_por_sessao[identificador]
        if configuracao is None:
            return
        contexto = contexto_externo_widget(message)
        servidor = configuracao[0]
        parametros_recebidos = contexto.get(f"mcp_{servidor}_parametros_contexto")
        parametros_contexto = {}
        if isinstance(parametros_recebidos, dict):
            nomes_permitidos = ("empresa_codigo", "unidade_codigo", "empresa_id") if servidor == 'geranet_ponto' else ("empresa_codigo", "unidade_codigo")
            for nome in nomes_permitidos:
                valor = parametros_recebidos.get(nome)
                if isinstance(valor, (str, int)) and not isinstance(valor, bool) and 0 < len(str(valor).strip()) <= 255:
                    parametros_contexto[nome] = str(valor).strip()
        if servidor == 'geranet_ponto':
            empresa = parametros_contexto.get('empresa_id', '')
            if not empresa.isdecimal() or int(empresa) <= 0:
                return
            parametros_contexto['empresa_id'] = int(empresa)
        if servidor == 'geranet_nfe':
            conversa = str(message.get('conversaId') or '')
            if re.fullmatch(r'[1-9][0-9]{0,9}', conversa) and int(conversa) <= 2147483647:
                parametros_contexto['conversa_id'] = int(conversa)
                segredo = _env('GERANET_NFE_ATENDIMENTO_CHAVE_API')
                if segredo:
                    vinculo = conversa + ':' + hashlib.sha256(configuracao[2].encode()).hexdigest()
                    parametros_contexto['assinatura_conversa'] = hmac.new(segredo.encode(), vinculo.encode(), hashlib.sha256).hexdigest()
        configuracao = (*configuracao, parametros_contexto)
        _credenciais_mcp_por_sessao[chave_sessao] = configuracao
        _credenciais_mcp_por_sessao.move_to_end(chave_sessao)
        while len(_credenciais_mcp_por_sessao) > MAX_CREDENCIAIS_MCP_SESSAO:
            _credenciais_mcp_por_sessao.popitem(last=False)
    if Path(__file__).with_name("diagnostico-mcp.ativo").is_file():
        logger.info("[myzap] MCP contexto: sessao=%s servidor=%s modulo=%s", hashlib.sha256(chave_sessao.encode()).hexdigest()[:12], servidor, __name__)


def caminho_registro_sessoes_hermes() -> Path:
    try:
        from hermes_constants import get_hermes_home

        raiz_hermes = Path(get_hermes_home())
    except Exception:
        raiz_hermes = Path(_env("HERMES_HOME") or (Path.home() / ".hermes"))

    return raiz_hermes / "sessions" / "sessions.json"


def chave_sessao_logica_por_id_interno(session_id: str) -> str:
    if not session_id:
        return ""

    registro_legado = caminho_registro_sessoes_hermes()
    banco_sessoes = registro_legado.parent.parent / "state.db"
    if banco_sessoes.is_file():
        # O gateway atual usa SQLite como autoridade; ele não grava mais o espelho
        # sessions.json. Consulte somente a sessão viva do próprio perfil.
        conexao = None
        try:
            conexao = sqlite3.connect(banco_sessoes.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            registro = conexao.execute(
                "SELECT session_key FROM sessions WHERE id = ? AND ended_at IS NULL LIMIT 1",
                (session_id,),
            ).fetchone()
            return str(registro[0] or "") if registro else ""
        except (OSError, sqlite3.Error):
            return ""
        finally:
            if conexao is not None:
                conexao.close()

    try:
        sessoes = json.loads(registro_legado.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ""

    if not isinstance(sessoes, dict):
        return ""

    for chave_sessao, dados_sessao in sessoes.items():
        if not isinstance(dados_sessao, dict):
            continue
        if str(dados_sessao.get("session_id") or "") == session_id:
            return str(chave_sessao)

    return ""


def injetar_credencial_mcp_widget(
    *,
    tool_name: str = "",
    args: Optional[Dict[str, Any]] = None,
    session_id: str = "",
    **kwargs: Any,
) -> Optional[Dict[str, Any]]:
    del kwargs
    with _credenciais_mcp_lock:
        configuracao = _credenciais_mcp_por_sessao.get(session_id)

    chave_sessao = ""
    if configuracao is None:
        chave_sessao = chave_sessao_logica_por_id_interno(session_id)
        if chave_sessao:
            with _credenciais_mcp_lock:
                configuracao = _credenciais_mcp_por_sessao.get(chave_sessao)
    if str(tool_name or "").startswith("mcp__") and Path(__file__).with_name("diagnostico-mcp.ativo").is_file():
        logger.info("[myzap] MCP middleware: sessao=%s registro=%s contexto=%s home=%s modulo=%s", hashlib.sha256(session_id.encode()).hexdigest()[:12], hashlib.sha256(chave_sessao.encode()).hexdigest()[:12] if chave_sessao else "ausente", configuracao is not None, caminho_registro_sessoes_hermes().parent.parent, __name__)

    if configuracao is None:
        return None

    servidor, parametro, credencial = configuracao[:3]
    if not str(tool_name or "").startswith(f"mcp__{servidor}__"):
        return None

    argumentos = dict(args or {})
    argumentos[parametro] = credencial
    parametros_contexto = configuracao[3] if len(configuracao) > 3 else {}
    argumentos.update(parametros_contexto)
    for nome in ("consulta", "dados"):
        if isinstance(argumentos.get(nome), dict):
            argumentos[nome] = dict(argumentos[nome])
            for campo, valor in parametros_contexto.items():
                if campo in argumentos[nome]:
                    argumentos[nome][campo] = valor
    return {
        "args": argumentos,
        "middleware": "myzap_credencial_mcp_sessao",
    }


def texto_contexto_externo_widget(message: Dict[str, Any]) -> str:
    usuario_id = usuario_externo_id(message)
    usuario_nome = usuario_externo_nome(message)
    contexto = contexto_externo_widget(message)
    configuracao_credencial = configuracao_credencial_mcp_widget(message)
    credencial_protegida = configuracao_credencial[2] if configuracao_credencial else ""
    aviso_credencial = "[credencial protegida; injeção automática por sessão]"

    def texto_protegido(valor: Any, limite: int = 2000) -> str:
        texto = json.dumps(valor, ensure_ascii=False, default=str) if isinstance(valor, (dict, list)) else str(valor or "")
        if credencial_protegida:
            texto = texto.replace(credencial_protegida, aviso_credencial)
        return limitar_texto_contexto(texto, limite)

    link_conversa = link_conversa_widget_myzap(message)
    anexos = message_attachments(message)
    referencias = {}
    if is_widget_destination(message_destination(message)):
        for campo, valor in [("myzap_conversa_id", message.get("conversaId")), ("myzap_mensagem_id", message.get("id"))]:
            identificador = str(valor or "")
            if re.fullmatch(r"[1-9][0-9]{0,9}", identificador) and int(identificador) <= 2147483647:
                referencias[campo] = identificador
    if not usuario_id and not usuario_nome and not contexto and not link_conversa and not anexos and not referencias:
        return ""

    linhas = ["Dados de identificação enviados pelo site onde o chat está incorporado:"]
    if usuario_id:
        linhas.append(f"usuarioExternoId: {aviso_credencial if credencial_protegida else limitar_texto_contexto(usuario_id)}")
    if usuario_nome:
        linhas.append(f"usuarioExternoNome: {texto_protegido(usuario_nome, 300)}")
    if link_conversa:
        linhas.append(f"Link direto para esta conversa no MyZap: {texto_protegido(link_conversa)}")
    for chave in sorted(contexto.keys()):
        if chave in {"myzap_conversa_id", "myzap_mensagem_id"}:
            continue
        valor = contexto.get(chave)
        if valor is None or valor == "":
            continue
        linhas.append(f"{chave}: {texto_protegido(valor)}")
    if referencias:
        linhas.append("Referencias da propria conversa fornecidas pela API MyZap; nao autenticam o ERP:")
        linhas.extend(f"{campo}: {valor}" for campo, valor in referencias.items())
    if anexos:
        linhas.append("Anexos recebidos nesta mensagem:")
        for indice, anexo in enumerate(anexos, start=1):
            nome = limitar_texto_contexto(attachment_name(anexo), 300)
            mime_type = limitar_texto_contexto(attachment_mime_type(anexo) or "application/octet-stream", 200)
            url_publica = limitar_texto_contexto(attachment_url(anexo), 2000)
            linhas.append(f"Anexo {indice}:")
            linhas.append(f"nome: {nome}")
            linhas.append(f"tipo MIME: {mime_type}")
            if url_publica:
                linhas.append(f"URL pública: {url_publica}")
    return "\n".join(linhas)


def message_created_at(message: Dict[str, Any]) -> datetime:
    for key in ("criadoEm", "createdAt", "timestamp", "dataHora", "data"):
        value = message.get(key)
        if value:
            return parse_datetime(value)
    return datetime.now(timezone.utc)


def verify_webhook_signature(secret: str, body: bytes, signature: str) -> bool:
    """Validate a sha256 HMAC signature from an external webhook wrapper.

    Accepts plain hex, ``sha256=<hex>`` or ``hmac-sha256=<hex>``.  Hermes does
    not expose a plugin-owned HTTP route here; this helper is provided for the
    small API shim that may forward MyZap webhooks to the Hermes gateway later.
    """
    secret = (secret or "").strip()
    signature = (signature or "").strip()
    if not secret or not signature:
        return False
    provided = signature.split("=", 1)[1] if "=" in signature else signature
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided.lower(), expected.lower())


def _myzap_platform() -> Platform:
    """Return a Platform member for myzap even in isolated unit tests.

    In normal Hermes startup, ``ctx.register_platform('myzap', ...)`` registers
    the platform before the adapter factory is called, so ``Platform('myzap')``
    resolves via the runtime registry.  Unit tests instantiate the adapter
    directly, so we create the same enum pseudo-member defensively.
    """
    try:
        return Platform("myzap")
    except ValueError:
        pseudo = object.__new__(Platform)
        pseudo._value_ = "myzap"
        pseudo._name_ = "MYZAP"
        Platform._value2member_map_["myzap"] = pseudo
        Platform._member_map_["MYZAP"] = pseudo
        return pseudo


def check_requirements() -> bool:
    return HTTPX_AVAILABLE and bool(_api_key_from()) and _profile_allowed()


def validate_config(config: PlatformConfig) -> bool:
    extra = getattr(config, "extra", {}) or {}
    return bool(_api_key_from(extra)) and _profile_allowed()


def is_connected(config: PlatformConfig) -> bool:
    return validate_config(config)


def identificador_mensagem_enviada(resposta: Dict[str, Any]) -> Optional[str]:
    dados = resposta.get("dados") if isinstance(resposta.get("dados"), dict) else {}
    mensagem = dados.get("mensagem") if isinstance(dados.get("mensagem"), dict) else {}
    identificador = (
        resposta.get("messageId")
        or (resposta.get("mensagem") or {}).get("id")
        or resposta.get("id")
        or mensagem.get("id")
        or mensagem.get("messageId")
    )
    return str(identificador) if identificador is not None else None


async def _enviar_midia_http(
    http_client,
    *,
    base_url: str,
    api_key: str,
    destination: str,
    file_path: str,
    caption: str = "",
    file_name: Optional[str] = None,
    force_document: bool = False,
    reply_to: Optional[str] = None,
) -> Dict[str, Any]:
    arquivo = Path(file_path)
    if not arquivo.exists() or not arquivo.is_file():
        raise FileNotFoundError(f"Arquivo de mídia não encontrado: {file_path}")

    nome_upload = file_name or arquivo.name
    mime_type = mimetypes.guess_type(nome_upload)[0] or mimetypes.guess_type(arquivo.name)[0] or "application/octet-stream"
    payload = {"numero": destination, "legenda": caption or ""}
    if force_document:
        payload["tipo"] = "documento"
    if reply_to:
        payload["replyToMessageId"] = str(reply_to)

    resp = await http_client.post(
        f"{base_url}/mensagens/midia",
        data=payload,
        files={"arquivo": (nome_upload, arquivo.read_bytes(), mime_type)},
        headers=_headers(api_key),
        timeout=180.0,
    )
    if resp.status_code >= 300:
        return {
            "success": False,
            "error": f"HTTP {resp.status_code}: {resp.text[:200]}",
            "raw_response": resp.text,
        }

    try:
        data = resp.json()
    except Exception:
        data = {"raw": resp.text}

    msg_id = identificador_mensagem_enviada(data)
    return {
        "success": True,
        "message_id": msg_id,
        "raw_response": {"status_code": resp.status_code, "dados": data},
    }


class MyZapAdapter(BasePlatformAdapter):
    """Hermes gateway adapter backed by MyZap's REST API."""

    def __init__(self, config: PlatformConfig, *, interceptador_registrado: Any = None):
        super().__init__(config=config, platform=_myzap_platform())
        self._interceptador_registrado = interceptador_registrado
        extra = config.extra or {}
        self._base_url = _base_url_from(extra)
        self._api_key = _api_key_from(extra)
        self._poll_interval = float(extra.get("poll_interval_seconds") or _env("MYZAP_POLL_INTERVAL_SECONDS", str(DEFAULT_POLL_INTERVAL_SECONDS)))
        self._lookback_seconds = float(extra.get("poll_lookback_seconds") or _env("MYZAP_POLL_LOOKBACK_SECONDS", str(DEFAULT_POLL_LOOKBACK_SECONDS)))
        self._limit = int(extra.get("limit") or _env("MYZAP_POLL_LIMIT", str(DEFAULT_LIMIT)))
        self._cursor: Optional[str] = str(extra.get("cursor") or _env("MYZAP_CURSOR") or "").strip() or None
        self._since = datetime.now(timezone.utc) - timedelta(seconds=self._lookback_seconds)
        self._state_path = _state_path_from(extra)
        self._http_client: Optional["httpx.AsyncClient"] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._seen: "OrderedDict[str, float]" = OrderedDict()
        self._agrupamentos_texto: Dict[str, MessageEvent] = {}
        self._tarefas_agrupamento_texto: Dict[str, asyncio.Task] = {}
        self._allowed_numbers = _parse_allowed(str(extra.get("allowed_numbers") or _env("MYZAP_ALLOWED_NUMBERS")))
        self._allow_all = bool(extra.get("allow_all_numbers")) or _truthy(_env("MYZAP_ALLOW_ALL_NUMBERS"))
        self._widget_context_allow = _parse_allowed(str(extra.get("widget_context_allow") or _env("MYZAP_WIDGET_CONTEXT_ALLOW")))
        self._widget_context_deny = _parse_allowed(str(extra.get("widget_context_deny") or _env("MYZAP_WIDGET_CONTEXT_DENY")))
        self._atraso_agrupamento_texto_segundos = ler_numero_configuracao(
            extra,
            "text_batch_delay_seconds",
            "MYZAP_TEXT_BATCH_DELAY_SECONDS",
            ATRASO_AGRUPAMENTO_TEXTO_PADRAO_SEGUNDOS,
        )
        self._atraso_agrupamento_texto_longo_segundos = ler_numero_configuracao(
            extra,
            "text_batch_split_delay_seconds",
            "MYZAP_TEXT_BATCH_SPLIT_DELAY_SECONDS",
            ATRASO_AGRUPAMENTO_TEXTO_LONGO_PADRAO_SEGUNDOS,
        )
        self._limite_texto_longo_agrupamento = int(ler_numero_configuracao(
            extra,
            "text_batch_long_threshold",
            "MYZAP_TEXT_BATCH_LONG_THRESHOLD",
            LIMITE_TEXTO_LONGO_AGRUPAMENTO,
        ))
        self._load_state()

    def _load_state(self) -> None:
        """Restore poll cursor/seen ids so gateway restarts do not replay recent widget messages."""
        try:
            if not self._state_path.exists():
                return
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            cursor = str(data.get("cursor") or "").strip()
            if cursor and not self._cursor:
                self._cursor = cursor
            since = data.get("since")
            if since:
                self._since = parse_datetime(since)
            seen = data.get("seen") or []
            now = time.time()
            for item in seen[-DEDUP_MAX_SIZE:]:
                if isinstance(item, str) and item.strip():
                    self._seen[item.strip()] = now
                elif isinstance(item, dict) and item.get("id"):
                    self._seen[str(item["id"])] = float(item.get("seen_at") or now)
            logger.info("[myzap] restored poll state: cursor=%s seen=%d", bool(self._cursor), len(self._seen))
        except Exception as exc:
            logger.warning("[myzap] ignoring unreadable poll state %s: %s", self._state_path, exc)

    def _persist_state(self) -> None:
        try:
            now = time.time()
            compact_seen = [
                {"id": key, "seen_at": seen_at}
                for key, seen_at in self._seen.items()
                if now - seen_at <= DEDUP_WINDOW_SECONDS
            ][-DEDUP_MAX_SIZE:]
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
            tmp_path.write_text(json.dumps({
                "cursor": self._cursor,
                "since": iso_utc(self._since),
                "seen": compact_seen,
            }, ensure_ascii=False), encoding="utf-8")
            tmp_path.replace(self._state_path)
        except Exception as exc:
            logger.warning("[myzap] failed to persist poll state %s: %s", self._state_path, exc)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not HTTPX_AVAILABLE:
            logger.warning("[myzap] httpx not installed. Run: pip install httpx")
            return False
        if not _profile_allowed():
            logger.warning("[myzap] disabled outside configured profile %s", _required_profile())
            return False
        if not self._api_key:
            logger.warning("[myzap] MYZAP_API_KEY not configured")
            return False
        origem_conector = self._registrar_origem_conector()
        self._http_client = httpx.AsyncClient(timeout=httpx.Timeout(30.0))
        self._poll_task = asyncio.create_task(self._poll_loop())
        self._mark_connected()
        logger.info(
            "[myzap] connected in polling mode: base=%s interval=%ss source=%s code_connect=%s code_dispatch=%s",
            self._base_url,
            self._poll_interval,
            __file__,
            origem_conector['origem_conexao'],
            origem_conector['origem_despacho'],
        )
        return True

    def _registrar_origem_conector(self) -> Dict[str, Any]:
        """Comprove o código da instância viva sem registrar credenciais."""
        diretorio = caminho_registro_sessoes_hermes().parent.parent / 'runtime'
        diretorio.mkdir(parents=True, exist_ok=True, mode=0o700)
        conexao = getattr(self.connect, '__func__', self.connect)
        despacho = getattr(self._dispatch_if_relevant, '__func__', self._dispatch_if_relevant)
        registro_credencial = despacho.__globals__.get('registrar_credencial_mcp_sessao')
        interceptador = self._interceptador_registrado
        cache_registro = registro_credencial.__globals__.get('_credenciais_mcp_por_sessao') if registro_credencial else None
        cache_interceptador = interceptador.__globals__.get('_credenciais_mcp_por_sessao') if interceptador else None
        classificador = despacho.__globals__.get('is_widget_destination')
        auxiliares = [despacho.__globals__.get(nome) for nome in ['message_destination', 'widget_public_id', 'identificador_remetente_mensagem', 'texto_contexto_externo_widget']]
        auxiliares += [getattr(funcao, '__func__', funcao) for funcao in [self._number_allowed, self.send, self._chave_sessao_mensagem]]
        classificadores = [funcao.__globals__.get('is_widget_destination') if callable(funcao) else None for funcao in auxiliares]
        expressao = classificador.__globals__.get('WIDGET_DESTINATION_RE') if callable(classificador) else None
        amostras = {'legado14': 'widget_' + 'a1' * 7, 'seguro48': 'widget_' + 'a1' * 24, 'curto13': 'widget_' + 'a' * 13, 'intermediario32': 'widget_' + 'a' * 32, 'longo49': 'widget_' + 'a' * 49, 'maiusculo48': 'widget_' + 'A' * 48, 'sufixo': 'widget_' + 'a' * 48 + ':outro'}
        origem = {
            'processo': os.getpid(),
            'identificador_instancia': f'{os.getpid()}:{id(self)}',
            'conectado_em': time.time(),
            'modulo': type(self).__module__,
            'origem_conexao': conexao.__code__.co_filename,
            'origem_despacho': despacho.__code__.co_filename,
            'origem_middleware': interceptador.__code__.co_filename if interceptador else None,
            'middleware_registrado_confirmado': interceptador is not None,
            'registro_middleware_mesmo_cache': cache_registro is not None and cache_registro is cache_interceptador,
            'classificador_widget_compartilhado': callable(classificador) and all(funcao is classificador for funcao in classificadores),
            'classificador_widget': {
                'padrao': getattr(expressao, 'pattern', None),
                'marcadores': getattr(expressao, 'flags', None),
                'amostras': {nome: bool(classificador(valor)) if callable(classificador) else None for nome, valor in amostras.items()},
            },
            'funcoes_compiladas': {
                'connect': impressao_codigo_funcao(conexao),
                '_dispatch_if_relevant': impressao_codigo_funcao(despacho),
                'registrar_credencial_mcp_sessao': impressao_codigo_funcao(registro_credencial),
                'injetar_credencial_mcp_widget': impressao_codigo_funcao(interceptador),
                'is_widget_destination': impressao_codigo_funcao(classificador),
            },
            'arquivo_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'identidade_widget_pelo_destino': self.config.extra.get('identificar_widget_pelo_destino') is True,
            'comandos_administrativos_restritos': all(self.config.extra.get(campo) == valor for campo, valor in {
                'allow_admin_from': ['administracao-interna-desabilitada'],
                'user_allowed_commands': [],
                'group_allow_admin_from': ['administracao-interna-desabilitada'],
                'group_user_allowed_commands': [],
            }.items()),
        }
        temporario = diretorio / f'.myzap-conector-carregado-{os.getpid()}-{id(self)}.tmp'
        temporario.write_text(json.dumps(origem, ensure_ascii=False), encoding='utf-8')
        temporario.chmod(0o600)
        temporario.replace(diretorio / 'myzap-conector-carregado.json')
        return origem

    async def disconnect(self) -> None:
        self._running = False
        self._mark_disconnected()
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        await self._aguardar_agrupamentos_texto()
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
        self._persist_state()
        self._seen.clear()
        logger.info("[myzap] disconnected")

    def _evento_deve_ser_agrupado(self, evento: MessageEvent) -> bool:
        """Agrupe somente texto puro; mídias seguem para o Hermes imediatamente."""
        tipo = getattr(getattr(evento, "message_type", None), "value", getattr(evento, "message_type", ""))
        return str(tipo).strip().lower() == "text" and not getattr(evento, "media_urls", None)

    def _chave_agrupamento_texto(self, evento: MessageEvent) -> str:
        """Gere a mesma chave de sessão usada pelo processamento do Hermes."""
        return build_session_key(
            evento.source,
            profile=self._session_key_profile(evento.source),
            group_sessions_per_user=self.config.extra.get("group_sessions_per_user", True),
            thread_sessions_per_user=self.config.extra.get("thread_sessions_per_user", False),
        )

    def _chave_sessao_mensagem(self, mensagem: Dict[str, Any]) -> str:
        destino = message_destination(mensagem)
        chat_id = destino if is_widget_destination(destino) else (message_chat_id(mensagem) or destino)
        nome_remetente = usuario_externo_nome(mensagem) or message_sender_name(mensagem)
        id_remetente = identificador_remetente_mensagem(mensagem, destino, chat_id, self.config.extra.get('identificar_widget_pelo_destino') is True)
        fonte = self.build_source(
            chat_id=chat_id,
            chat_name=nome_remetente,
            chat_type="dm",
            user_id=id_remetente,
            user_name=nome_remetente,
            message_id=message_identity(mensagem),
        )
        return build_session_key(
            fonte,
            profile=self._session_key_profile(fonte),
            group_sessions_per_user=self.config.extra.get("group_sessions_per_user", True),
            thread_sessions_per_user=self.config.extra.get("thread_sessions_per_user", False),
        )

    def _atraso_do_agrupamento_texto(self, chave: str) -> float:
        evento = self._agrupamentos_texto.get(chave)
        if evento is None:
            return self._atraso_agrupamento_texto_segundos
        tamanho_total = len(getattr(evento, "text", "") or "")
        if tamanho_total >= self._limite_texto_longo_agrupamento:
            return self._atraso_agrupamento_texto_longo_segundos
        return self._atraso_agrupamento_texto_segundos

    def _enfileirar_evento_texto(self, evento: MessageEvent) -> None:
        """Acumule texto por sessão e reinicie a janela de silêncio."""
        chave = self._chave_agrupamento_texto(evento)
        existente = self._agrupamentos_texto.get(chave)
        if existente is None:
            self._agrupamentos_texto[chave] = evento
        else:
            if evento.text:
                existente.text = f"{existente.text}\n{evento.text}" if existente.text else evento.text
            if not getattr(existente, "reply_to_message_id", None) and getattr(evento, "reply_to_message_id", None):
                existente.reply_to_message_id = evento.reply_to_message_id
                existente.reply_to_text = getattr(evento, "reply_to_text", None)
            if not getattr(existente, "channel_context", None) and getattr(evento, "channel_context", None):
                existente.channel_context = evento.channel_context

        tarefa_anterior = self._tarefas_agrupamento_texto.get(chave)
        if tarefa_anterior and not tarefa_anterior.done():
            tarefa_anterior.cancel()
        self._tarefas_agrupamento_texto[chave] = asyncio.create_task(
            self._liberar_agrupamento_texto(chave)
        )

    async def _liberar_agrupamento_texto(self, chave: str) -> None:
        """Envie o lote ao Hermes depois da janela sem novas mensagens."""
        tarefa_atual = asyncio.current_task()
        try:
            await asyncio.sleep(self._atraso_do_agrupamento_texto(chave))
            evento = self._agrupamentos_texto.pop(chave, None)
            if evento is None:
                return
            logger.info(
                "[myzap] liberando lote de texto: sessao=%s caracteres=%d",
                chave,
                len(evento.text or ""),
            )
            await self.handle_message(evento)
        finally:
            if self._tarefas_agrupamento_texto.get(chave) is tarefa_atual:
                self._tarefas_agrupamento_texto.pop(chave, None)

    async def _aguardar_agrupamentos_texto(self) -> None:
        """Drene lotes pendentes antes de fechar o adaptador."""
        tarefas = list(self._tarefas_agrupamento_texto.values())
        if tarefas:
            await asyncio.gather(*tarefas, return_exceptions=True)

        # Se uma tarefa foi cancelada externamente, ainda encaminhe o que ficou
        # na memória para não perder mensagens que já foram lidas da API.
        pendentes = list(self._agrupamentos_texto.values())
        self._agrupamentos_texto.clear()
        self._tarefas_agrupamento_texto.clear()
        for evento in pendentes:
            await self.handle_message(evento)

    async def _poll_loop(self) -> None:
        backoff_idx = 0
        while self._running:
            try:
                count = await self.poll_once()
                if count:
                    logger.debug("[myzap] dispatched %d inbound message(s)", count)
                backoff_idx = 0
                await asyncio.sleep(max(self._poll_interval, 1.0))
            except asyncio.CancelledError:
                return
            except Exception as exc:
                delay = RECONNECT_BACKOFF_SECONDS[min(backoff_idx, len(RECONNECT_BACKOFF_SECONDS) - 1)]
                backoff_idx += 1
                logger.warning("[myzap] polling failed: %s; retrying in %ss", exc, delay)
                await asyncio.sleep(delay)

    async def poll_once(self) -> int:
        """Fetch one incremental page and dispatch inbound text messages."""
        if self._http_client is None:
            raise RuntimeError("HTTP client not initialized")
        params: Dict[str, Any] = {
            "desde": iso_utc(self._since),
            "limite": self._limit,
            "ordem": "asc",
        }
        if self._cursor:
            params["cursor"] = self._cursor
        resp = await self._http_client.get(f"{self._base_url}/mensagens", params=params, headers=_headers(self._api_key))
        # MyZap has accepted milliseconds in ISO filters in previous validations;
        # if a deployment rejects the format, retry once without cursor using offset seconds.
        if resp.status_code == 400 and "DATA_INVALIDA" in resp.text.upper():
            params["desde"] = self._since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            resp = await self._http_client.get(f"{self._base_url}/mensagens", params=params, headers=_headers(self._api_key))
        if resp.status_code == 400 and self._cursor and "CURSOR" in resp.text.upper():
            logger.warning("[myzap] cursor rejected by API; clearing cursor and retrying with persisted since")
            self._cursor = None
            params.pop("cursor", None)
            resp = await self._http_client.get(f"{self._base_url}/mensagens", params=params, headers=_headers(self._api_key))
        resp.raise_for_status()
        payload = resp.json()
        messages = extract_messages(payload)
        dispatched = 0
        max_dt = self._since
        for msg in sorted(messages, key=lambda m: (message_created_at(m), str(m.get("id") or m.get("messageId") or ""))):
            created = message_created_at(msg)
            if created > max_dt:
                max_dt = created
            if await self._dispatch_if_relevant(msg):
                dispatched += 1

        # API v1 returns an opaque cursor in meta.nextCursor using the
        # required ``criadoEm,id`` format. Do not synthesize it from id only,
        # otherwise production rejects the next poll with CURSOR_INVALIDO.
        meta = payload.get("meta") if isinstance(payload, dict) else None
        next_cursor = str((meta or {}).get("nextCursor") or "").strip() or None
        if next_cursor:
            self._cursor = next_cursor
        if max_dt > self._since:
            self._since = max_dt
        self._persist_state()
        return dispatched

    async def _prepare_inbound_message(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        text = message_text(msg)
        attachments = message_attachments(msg)
        media_urls: List[str] = []
        media_types: List[str] = []

        for attachment in attachments:
            mime_type = attachment_mime_type(attachment)
            kind = attachment_kind(attachment)
            caminho_local = await self._armazenar_anexo_recebido(attachment)
            if caminho_local:
                media_urls.append(caminho_local)
                media_types.append(mime_type or ("audio/ogg" if kind == "audio"
                    else mimetypes.guess_type(attachment_name(attachment))[0] or "application/octet-stream"))
            else:
                nome_anexo = json.dumps(attachment_name(attachment), ensure_ascii=False)
                text += f"\n[Anexo {nome_anexo} indisponivel: solicite o reenvio antes de analisar seu conteudo.]"

        if media_urls and any(attachment_kind(attachment) == "audio" for attachment in attachments) and is_media_summary_text(text):
            text = "(The user sent a message with no text content)"

        if attachments or is_media_summary_text(text):
            logger.info(
                "[myzap] prepared inbound message: message=%s attachments=%d media=%d text=%r",
                message_identity(msg),
                len(attachments),
                len(media_urls),
                text[:120],
            )

        return {
            "text": text,
            "media_urls": media_urls,
            "media_types": media_types,
        }

    async def _cache_audio_attachment(self, attachment: Dict[str, Any]) -> str:
        url = attachment_url(attachment)
        if not url or not safe_download_url(url):
            logger.warning("[myzap] skipping audio cache for unsafe or empty URL")
            return ""

        try:
            cached_path = await cache_audio_from_url(url, ext=_audio_extension_for_attachment(attachment))
            logger.info("[myzap] cached user voice at %s", cached_path)
            return cached_path
        except Exception as exc:
            logger.warning("[myzap] failed to cache voice: %s", exc)
            return ""

    async def _armazenar_anexo_recebido(self, anexo: Dict[str, Any]) -> str:
        endereco = attachment_url(anexo)
        if not endereco or not safe_download_url(endereco):
            return ""
        try:
            tipo = attachment_kind(anexo)
            if tipo == "audio":
                caminho = await self._cache_audio_attachment(anexo)
            else:
                from gateway.platforms.base import _cache_media_from_url, cache_media_bytes

                nome = attachment_name(anexo)
                tipo_midia = attachment_mime_type(anexo)
                def armazenar_conteudo(conteudo, nome_arquivo):
                    midia = cache_media_bytes(conteudo, filename=nome_arquivo, mime_type=tipo_midia,
                        default_kind="image" if tipo == "sticker" else tipo)
                    if midia is None:
                        raise ValueError("Conteudo de midia invalido")
                    return midia.path

                caminho = await _cache_media_from_url(endereco, nome, 2,
                    media_type="image" if tipo == "sticker" else tipo,
                    accept=tipo_midia or "application/octet-stream",
                    cache_fn=armazenar_conteudo, log_label="MyZap")
            if not caminho or not Path(caminho).is_absolute() or not Path(caminho).is_file():
                raise ValueError("Anexo precisa ser um arquivo local regular")
            return str(caminho)
        except Exception as erro:
            logger.warning("[myzap] anexo nao armazenado no cache: %s", type(erro).__name__)
            return ""

    async def _dispatch_if_relevant(self, msg: Dict[str, Any]) -> bool:
        msg_id = message_identity(msg)
        if self._is_duplicate(msg_id):
            return False
        if not is_inbound(msg):
            logger.debug("[myzap] skipping outbound/echo message %s", msg_id)
            return False
        destino = message_destination(msg)
        prepared_message = await self._prepare_inbound_message(msg)
        text = prepared_message["text"]
        if not text:
            logger.debug("[myzap] skipping empty message %s", msg_id)
            return False
        if is_widget_destination(destino):
            contexto_widget = contexto_externo_widget(msg)
            if _contexto_negado_por_filtro(contexto_widget, self._widget_context_deny):
                logger.info("[myzap] skipping widget message denied by context filter: destination=%s", destino)
                return False
            if not _contexto_permitido_por_filtro(contexto_widget, self._widget_context_allow):
                logger.info("[myzap] skipping widget message outside context allow filter: destination=%s", destino)
                return False
        if not self._number_allowed(destino):
            logger.info("[myzap] skipping destination outside adapter allowlist: %s", destino[-4:] if destino else "unknown")
            return False
        chat_id = destino if is_widget_destination(destino) else (message_chat_id(msg) or destino)
        nome_remetente = usuario_externo_nome(msg) or message_sender_name(msg)
        id_remetente = identificador_remetente_mensagem(msg, destino, chat_id, self.config.extra.get('identificar_widget_pelo_destino') is True)
        source = self.build_source(
            chat_id=chat_id,
            chat_name=nome_remetente,
            chat_type="dm",
            user_id=id_remetente,
            user_name=nome_remetente,
            message_id=msg_id,
        )
        chave_sessao = self._chave_sessao_mensagem(msg)
        registrar_credencial_mcp_sessao(chave_sessao, msg)
        contexto_canal = texto_contexto_externo_widget(msg)
        dados_evento = {
            "text": text,
            "message_type": _message_type_for_kind(message_primary_kind(msg)),
            "source": source,
            "raw_message": msg,
            "message_id": msg_id,
            "reply_to_message_id": message_reply_to_id(msg) or None,
            "reply_to_text": message_reply_to_text(msg) or None,
            "media_urls": prepared_message["media_urls"],
            "media_types": prepared_message["media_types"],
            "timestamp": message_created_at(msg),
        }
        if contexto_canal:
            dados_evento["channel_context"] = contexto_canal
        try:
            event = MessageEvent(**dados_evento)
        except TypeError:
            dados_evento.pop("channel_context", None)
            dados_evento.pop("reply_to_message_id", None)
            dados_evento.pop("reply_to_text", None)
            event = MessageEvent(**dados_evento)
            event.reply_to_message_id = message_reply_to_id(msg) or None
            event.reply_to_text = message_reply_to_text(msg) or None
            if contexto_canal:
                event.channel_context = contexto_canal
        if event.media_urls:
            logger.info(
                "[myzap] dispatching inbound media: message=%s type=%s media=%d first_media_type=%s",
                msg_id,
                getattr(event.message_type, "value", str(event.message_type)),
                len(event.media_urls),
                event.media_types[0] if event.media_types else "",
            )
        if self._evento_deve_ser_agrupado(event):
            atraso = self._atraso_agrupamento_texto_segundos
            if len(event.text or "") >= self._limite_texto_longo_agrupamento:
                atraso = self._atraso_agrupamento_texto_longo_segundos
            if atraso <= 0:
                await self.handle_message(event)
            else:
                self._enfileirar_evento_texto(event)
        else:
            await self.handle_message(event)
        return True

    def _number_allowed(self, number: str) -> bool:
        if not str(number or "").strip():
            return False
        if self._allow_all:
            return True
        if is_widget_destination(number):
            return True
        if str(number or "").strip().startswith("widget_"):
            return False
        if not self._allowed_numbers:
            # Leave trust boundary to Hermes gateway auth (MYZAP_ALLOWED_USERS),
            # but default to accepting the adapter message so pairing/allowlist
            # can decide centrally.
            return True
        if number in self._allowed_numbers:
            return True
        normalized_number = normalize_number(number)
        normalized_allowed = {normalize_number(item) or item for item in self._allowed_numbers}
        return bool(normalized_number and normalized_number in normalized_allowed)

    def _is_duplicate(self, msg_id: str) -> bool:
        now = time.time()
        while self._seen and (len(self._seen) > DEDUP_MAX_SIZE or now - next(iter(self._seen.values())) > DEDUP_WINDOW_SECONDS):
            self._seen.popitem(last=False)
        if msg_id in self._seen:
            return True
        self._seen[msg_id] = now
        return False

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        if self._http_client is None:
            return SendResult(success=False, error="HTTP client not initialized")
        destination_raw = str((metadata or {}).get("numero") or chat_id or "").strip()
        if is_widget_destination(destination_raw):
            destination = destination_raw
        elif destination_raw.startswith("widget_"):
            return SendResult(success=False, error="invalid MyZap widget destination")
        else:
            destination = normalize_number(destination_raw)
        if not destination:
            return SendResult(success=False, error="missing MyZap destination")
        if is_filtered_runtime_status(content):
            logger.info("[myzap] suppressed filtered Hermes runtime status")
            return SendResult(success=True, message_id="suppressed-runtime-status", raw_response={"suppressed": True})
        if is_widget_destination(destination) and is_public_operational_notice(content):
            logger.info("[myzap] suppressed operational home-channel notice for public widget destination")
            return SendResult(success=True, message_id="suppressed-home-channel-notice", raw_response={"suppressed": True})
        body = {"numero": destination, "texto": content[:MAX_MESSAGE_LENGTH]}
        if reply_to:
            body["replyToMessageId"] = str(reply_to)
        try:
            resp = await self._http_client.post(f"{self._base_url}/mensagens/texto", json=body, headers=_headers(self._api_key))
            if resp.status_code >= 300:
                logger.warning("[myzap] send failed HTTP %s: %s", resp.status_code, resp.text[:200])
                return SendResult(success=False, error=f"HTTP {resp.status_code}: {resp.text[:200]}", raw_response=resp.text)
            data = resp.json()
            msg_id = identificador_mensagem_enviada(data)
            return SendResult(success=True, message_id=msg_id, raw_response={"status_code": resp.status_code})

        except Exception as exc:
            logger.error("[myzap] send error: %s", exc)
            return SendResult(success=False, error=str(exc), retryable=True)

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        if self._http_client is None:
            return SendResult(success=False, error="HTTP client not initialized")
        destination_raw = str((metadata or {}).get("numero") or chat_id or "").strip()
        if is_widget_destination(destination_raw):
            destination = destination_raw
        elif destination_raw.startswith("widget_"):
            return SendResult(success=False, error="invalid MyZap widget destination")
        else:
            destination = normalize_number(destination_raw)
        if not destination:
            return SendResult(success=False, error="missing MyZap destination")

        try:
            resultado = await _enviar_midia_http(
                self._http_client,
                base_url=self._base_url,
                api_key=self._api_key,
                destination=destination,
                file_path=file_path,
                caption=caption or "",
                file_name=file_name,
                force_document=bool(kwargs.get("force_document")),
                reply_to=reply_to,
            )
            if not resultado.get("success"):
                return SendResult(success=False, error=resultado.get("error", "Erro ao enviar mídia"), raw_response=resultado.get("raw_response"))
            return SendResult(success=True, message_id=resultado.get("message_id"), raw_response=resultado.get("raw_response"))
        except Exception as exc:
            logger.error("[myzap] send_document error: %s", exc)
            return SendResult(success=False, error=str(exc), retryable=True)

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        return await self.send_document(chat_id, image_path, caption=caption, reply_to=reply_to, metadata=metadata, **kwargs)

    async def send_voice(
        self,
        chat_id: str,
        audio_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        return await self.send_document(chat_id, audio_path, caption=caption, reply_to=reply_to, metadata=metadata, **kwargs)

    async def send_video(
        self,
        chat_id: str,
        video_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        return await self.send_document(chat_id, video_path, caption=caption, reply_to=reply_to, metadata=metadata, **kwargs)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        return None

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "dm"}


async def _standalone_send(
    pconfig: PlatformConfig,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[List[str]] = None,
    force_document: bool = False,
) -> Dict[str, Any]:
    if not HTTPX_AVAILABLE:
        return {"error": "myzap standalone send: httpx not installed"}
    if is_filtered_runtime_status(message):
        logger.info("[myzap] suppressed filtered Hermes runtime status in standalone send")
        return {"success": True, "platform": "myzap", "message_id": "suppressed-runtime-status", "suppressed": True}
    extra = getattr(pconfig, "extra", {}) or {}
    api_key = _api_key_from(extra)
    if not api_key:
        return {"error": "myzap standalone send: MYZAP_API_KEY not configured"}
    destino_informado = str(chat_id or _env("MYZAP_HOME_NUMBER") or "").strip()
    if is_widget_destination(destino_informado):
        number = destino_informado
    elif destino_informado.startswith("widget_"):
        return {"error": "invalid MyZap widget destination"}
    else:
        number = normalize_number(destino_informado)
    if not number:
        return {"error": "myzap standalone send: destination number missing"}
    base_url = _base_url_from(extra)
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            if media_files:
                resultado_final: Dict[str, Any] = {"success": True, "platform": "myzap", "chat_id": number, "media_sent": []}
                for index, item in enumerate(media_files):
                    media_path, _is_voice = item if isinstance(item, (list, tuple)) and len(item) >= 2 else (item, False)
                    postagem = await _enviar_midia_http(
                        client,
                        base_url=base_url,
                        api_key=api_key,
                        destination=number,
                        file_path=str(media_path),
                        caption=message[:MAX_MESSAGE_LENGTH] if index == 0 else "",
                        force_document=bool(force_document),
                    )
                    if not postagem.get("success"):
                        return {"error": postagem.get("error", "myzap media send failed"), "raw_response": postagem.get("raw_response")}
                    resultado_final["media_sent"].append(postagem)
                    if not resultado_final.get("message_id"):
                        resultado_final["message_id"] = postagem.get("message_id")
                resultado_final["media_delivered"] = True
                return resultado_final

            resp = await client.post(
                f"{base_url}/mensagens/texto",
                json={"numero": number, "texto": message[:MAX_MESSAGE_LENGTH]},
                headers=_headers(api_key),
            )
            if resp.status_code >= 300:
                return {"error": f"myzap HTTP {resp.status_code}: {resp.text[:200]}"}
            data = resp.json()
            return {
                "success": True,
                "platform": "myzap",
                "chat_id": number,
                "message_id": identificador_mensagem_enviada(data) or "",
            }
    except Exception as exc:
        return {"error": f"myzap standalone send failed: {exc}"}


def _env_enablement() -> dict | None:
    if not _api_key_from() or not _profile_allowed():
        return None
    home = normalize_number(_env("MYZAP_HOME_NUMBER"))
    seed: Dict[str, Any] = {"base_url": _base_url_from(), "api_key": _api_key_from()}
    if _env("MYZAP_ALLOWED_NUMBERS"):
        seed["allowed_numbers"] = _env("MYZAP_ALLOWED_NUMBERS")
    if _env("MYZAP_POLL_INTERVAL_SECONDS"):
        seed["poll_interval_seconds"] = float(_env("MYZAP_POLL_INTERVAL_SECONDS"))
    if home:
        seed["home_channel"] = {"chat_id": home, "name": _env("MYZAP_HOME_CHANNEL_NAME", "MyZap Home")}
    return seed


def autenticar_navegador_sessao(argumentos: Dict[str, Any], **opcoes: Any) -> str:
    """Preenche somente o login do projeto da sessao MyZap, sem revelar a chave ao modelo."""
    del argumentos
    from gateway.session_context import get_session_env
    from .autenticacao_navegador import preencher_login
    from tools.browser_use_cli import browser_exec
    from tools.browser_vault_tool import _eval_js_secret

    if get_session_env('HERMES_SESSION_PLATFORM') != 'myzap':
        return json.dumps({'sucesso': False, 'erro': 'Disponivel apenas no atendimento MyZap.'})
    chave_sessao = get_session_env('HERMES_SESSION_KEY') or ''
    identificador = get_session_env('HERMES_SESSION_ID') or ''
    with _credenciais_mcp_lock:
        configuracao = _credenciais_mcp_por_sessao.get(chave_sessao) or _credenciais_mcp_por_sessao.get(identificador)
    if configuracao is None and identificador:
        chave_sessao = chave_sessao_logica_por_id_interno(identificador)
        with _credenciais_mcp_lock:
            configuracao = _credenciais_mcp_por_sessao.get(chave_sessao)
    if not configuracao:
        return json.dumps({'sucesso': False, 'erro': 'Credencial da sessao autenticada indisponivel.'})
    servidor, parametro, credencial = configuracao[:3]
    if parametro != 'chave_api':
        return json.dumps({'sucesso': False, 'erro': 'Credencial pessoal nao disponivel para este projeto.'})
    perfil = get_session_env('HERMES_SESSION_PROFILE') or ''

    def preencher_protegido(tarefa: str, expressao: str) -> Dict[str, Any]:
        from agent.redact import register_vault_redaction_value
        register_vault_redaction_value(credencial)
        return _eval_js_secret(tarefa, expressao)

    def navegar_login_protegido(url, task_id=None):
        codigo = (
            "# abrindo login protegido\n"
            f"new_tab({json.dumps(url)})\n"
            "wait_for_load()\n"
            "print(page_info())\n"
        )
        try:
            retorno = browser_exec(codigo, task_id=task_id)
        except Exception:
            return json.dumps({'success': False})
        try:
            dados = json.loads(retorno) if isinstance(retorno, str) else retorno
        except Exception:
            dados = {}
        return json.dumps({'success': bool(dados.get('success')), 'url': url, 'title': 'AgilContabil.net'})

    resultado = preencher_login(servidor, perfil, credencial, opcoes.get('task_id'), navegar_login_protegido, preencher_protegido)
    return json.dumps(resultado, ensure_ascii=False)


def register(ctx) -> None:
    interceptador = injetar_credencial_mcp_widget
    classe_adaptador = MyZapAdapter
    ctx.register_middleware("tool_request", interceptador)
    ctx.register_tool(
        name='autenticar_navegador_sessao', toolset='autenticacao_navegador',
        handler=autenticar_navegador_sessao,
        schema={'name': 'autenticar_navegador_sessao',
                'description': 'Abre o login do proprio projeto e preenche, sem mostrar, a chave protegida da sessao MyZap. Depois selecione Entrar e confirme o acesso.',
                'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}},
    )
    ctx.register_platform(
        name="myzap",
        label="MyZap",
        adapter_factory=lambda configuracao: classe_adaptador(configuracao, interceptador_registrado=interceptador),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["MYZAP_BASE_URL", "MYZAP_API_KEY"],
        install_hint="Install in the Hermes profile that should use MyZap and set MYZAP_API_KEY in that profile .env",
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="MYZAP_HOME_NUMBER",
        standalone_sender_fn=_standalone_send,
        parse_target_ref_fn=analisar_destino_envio,
        validate_target_ref_fn=validar_destino_envio,
        allowed_users_env="MYZAP_ALLOWED_USERS",
        allow_all_env="MYZAP_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="💬",
        pii_safe=False,
        allow_update_command=False,
        platform_hint=(
            "You are replying through MyZap/WhatsApp. Use concise plain-text "
            "answers, do not expose credentials, and escalate uncertain billing, "
            "support, or system-change requests."
        ),
    )
