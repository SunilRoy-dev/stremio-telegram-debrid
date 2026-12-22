"""Shared fixtures and offline Pyrogram stubs for the test suite."""

import asyncio
import os
import sys
import types
from pathlib import Path
from typing import AsyncGenerator, List, Optional

import pytest

# Ensure repo root is importable
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _install_pyrogram_stub() -> None:
    """Install a minimal offline pyrogram stub when pyrogram is not installed."""
    if "pyrogram" in sys.modules:
        return
    try:
        import pyrogram  # noqa: F401
        return
    except ImportError:
        pass

    pyrogram_mod = types.ModuleType("pyrogram")

    class StopTransmission(Exception):
        pass

    class _Filter:
        def __init__(self, name="filter"):
            self.name = name

        def __or__(self, other):
            return _Filter(f"({self.name}|{getattr(other, 'name', other)})")

        def __and__(self, other):
            return _Filter(f"({self.name}&{getattr(other, 'name', other)})")

    class _Filters:
        channel = _Filter("channel")
        private = _Filter("private")
        group = _Filter("group")
        text = _Filter("text")
        media = _Filter("media")

        def __getattr__(self, name):
            return _Filter(name)

    class Client:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self.handlers = []
            self.is_connected = False
            self.is_initialized = False

        def add_handler(self, handler, group=0):
            self.handlers.append((handler, group))

        async def start(self):
            self.is_connected = True
            self.is_initialized = True

        async def stop(self):
            self.is_connected = False

        async def connect(self):
            self.is_connected = True

        async def disconnect(self):
            self.is_connected = False

    class _Utils:
        @staticmethod
        def get_channel_id(peer_id: int) -> int:
            s = str(peer_id)
            if s.startswith("-100"):
                return int(s[4:])
            return abs(int(peer_id))

        @staticmethod
        def get_peer_type(peer_id: int) -> str:
            s = str(peer_id)
            if s.startswith("-100"):
                return "channel"
            if int(peer_id) < 0:
                return "chat"
            return "user"

    pyrogram_mod.Client = Client
    pyrogram_mod.StopTransmission = StopTransmission
    pyrogram_mod.filters = _Filters()
    pyrogram_mod.utils = _Utils()

    # pyrogram.errors
    errors_mod = types.ModuleType("pyrogram.errors")

    class RPCError(Exception):
        def __init__(self, message="", value=None):
            super().__init__(message or str(value or ""))
            self.value = value

    class FloodWait(RPCError):
        def __init__(self, value=5):
            super().__init__(f"FLOOD_WAIT_{value}", value=value)

    class SlowmodeWait(RPCError):
        def __init__(self, value=5):
            super().__init__(f"SLOWMODE_WAIT_{value}", value=value)

    class FileReferenceExpired(RPCError):
        pass

    class FileIdInvalid(RPCError):
        pass

    class VolumeLocNotFound(RPCError):
        pass

    class CDNFileHashMismatch(RPCError):
        pass

    class AuthKeyUnregistered(RPCError):
        pass

    class UserDeactivated(RPCError):
        pass

    class UserDeactivatedBan(RPCError):
        pass

    class SessionRevoked(RPCError):
        pass

    class Unauthorized(RPCError):
        pass

    class BadRequest(RPCError):
        pass

    class ChannelPrivate(RPCError):
        pass

    class PeerIdInvalid(RPCError):
        pass

    class RpcMcgetFail(RPCError):
        pass

    class Timeout(RPCError):
        pass

    class InternalServerError(RPCError):
        pass

    class ServiceUnavailable(RPCError):
        pass

    class SessionPasswordNeeded(RPCError):
        pass

    class PhoneCodeInvalid(RPCError):
        pass

    class PhoneCodeExpired(RPCError):
        pass

    class PasswordHashInvalid(RPCError):
        pass

    class PhoneNumberInvalid(RPCError):
        pass

    class ApiIdInvalid(RPCError):
        pass

    errors_mod.RPCError = RPCError
    errors_mod.FloodWait = FloodWait
    errors_mod.SlowmodeWait = SlowmodeWait
    errors_mod.FileReferenceExpired = FileReferenceExpired
    errors_mod.FileIdInvalid = FileIdInvalid
    errors_mod.VolumeLocNotFound = VolumeLocNotFound
    errors_mod.CDNFileHashMismatch = CDNFileHashMismatch
    errors_mod.AuthKeyUnregistered = AuthKeyUnregistered
    errors_mod.UserDeactivated = UserDeactivated
    errors_mod.UserDeactivatedBan = UserDeactivatedBan
    errors_mod.SessionRevoked = SessionRevoked
    errors_mod.Unauthorized = Unauthorized
    errors_mod.BadRequest = BadRequest
    errors_mod.ChannelPrivate = ChannelPrivate
    errors_mod.PeerIdInvalid = PeerIdInvalid
    errors_mod.RpcMcgetFail = RpcMcgetFail
    errors_mod.Timeout = Timeout
    errors_mod.InternalServerError = InternalServerError
    errors_mod.ServiceUnavailable = ServiceUnavailable
    errors_mod.SessionPasswordNeeded = SessionPasswordNeeded
    errors_mod.PhoneCodeInvalid = PhoneCodeInvalid
    errors_mod.PhoneCodeExpired = PhoneCodeExpired
    errors_mod.PasswordHashInvalid = PasswordHashInvalid
    errors_mod.PhoneNumberInvalid = PhoneNumberInvalid
    errors_mod.ApiIdInvalid = ApiIdInvalid

    def _errors_getattr(name):
        cls = type(name, (RPCError,), {})
        setattr(errors_mod, name, cls)
        return cls

    errors_mod.__getattr__ = _errors_getattr

    # pyrogram.handlers
    handlers_mod = types.ModuleType("pyrogram.handlers")

    class _BaseHandler:
        def __init__(self, callback, filters=None):
            self.callback = callback
            self.filters = filters

    handlers_mod.MessageHandler = type("MessageHandler", (_BaseHandler,), {})
    handlers_mod.EditedMessageHandler = type("EditedMessageHandler", (_BaseHandler,), {})
    handlers_mod.DeletedMessagesHandler = type("DeletedMessagesHandler", (_BaseHandler,), {})

    # pyrogram.types
    types_mod = types.ModuleType("pyrogram.types")

    class Message:
        pass

    types_mod.Message = Message

    # pyrogram.raw (+ types/functions)
    raw_mod = types.ModuleType("pyrogram.raw")
    raw_types = types.ModuleType("pyrogram.raw.types")
    raw_functions = types.ModuleType("pyrogram.raw.functions")

    class _DynObj:
        def __init__(self, *args, **kwargs):
            self.__dict__.update(kwargs)

    class _DynNs:
        def __init__(self, prefix=""):
            self._prefix = prefix

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            if name and name[0].isupper():
                return type(name, (_DynObj,), {})
            sub = _DynNs(f"{self._prefix}.{name}")
            setattr(self, name, sub)
            return sub

    raw_types.__getattr__ = lambda name: type(name, (_DynObj,), {})
    raw_functions.__getattr__ = lambda name: _DynNs(name)
    raw_mod.types = raw_types
    raw_mod.functions = raw_functions

    # pyrogram.session & auth
    session_mod = types.ModuleType("pyrogram.session")
    auth_mod = types.ModuleType("pyrogram.session.auth")

    class Auth:
        def __init__(self, *args, **kwargs):
            pass

        async def create(self):
            return b"fake-auth-key"

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            pass

        async def stop(self):
            pass

        async def invoke(self, *args, **kwargs):
            return None

    auth_mod.Auth = Auth
    session_mod.Session = Session
    session_mod.auth = auth_mod

    # pyrogram.file_id
    file_id_mod = types.ModuleType("pyrogram.file_id")

    class FileId:
        @staticmethod
        def decode(fid):
            return None

    class FileType:
        CHAT_PHOTO = "chat_photo"
        PHOTO = "photo"
        VIDEO = "video"
        DOCUMENT = "document"
        AUDIO = "audio"

    class ThumbnailSource:
        CHAT_PHOTO_BIG = "chat_photo_big"
        CHAT_PHOTO_SMALL = "chat_photo_small"

    file_id_mod.FileId = FileId
    file_id_mod.FileType = FileType
    file_id_mod.ThumbnailSource = ThumbnailSource

    # pyrogram.crypto.aes
    crypto_mod = types.ModuleType("pyrogram.crypto")
    aes_mod = types.ModuleType("pyrogram.crypto.aes")
    aes_mod.ctr256_decrypt = lambda data, key, iv, state=None: data
    crypto_mod.aes = aes_mod

    pyrogram_mod.raw = raw_mod
    pyrogram_mod.errors = errors_mod
    pyrogram_mod.handlers = handlers_mod
    pyrogram_mod.types = types_mod
    pyrogram_mod.session = session_mod
    pyrogram_mod.file_id = file_id_mod
    pyrogram_mod.crypto = crypto_mod

    sys.modules["pyrogram"] = pyrogram_mod
    sys.modules["pyrogram.errors"] = errors_mod
    sys.modules["pyrogram.handlers"] = handlers_mod
    sys.modules["pyrogram.types"] = types_mod
    sys.modules["pyrogram.raw"] = raw_mod
    sys.modules["pyrogram.raw.types"] = raw_types
    sys.modules["pyrogram.raw.functions"] = raw_functions
    sys.modules["pyrogram.session"] = session_mod
    sys.modules["pyrogram.session.auth"] = auth_mod
    sys.modules["pyrogram.file_id"] = file_id_mod
    sys.modules["pyrogram.crypto"] = crypto_mod
    sys.modules["pyrogram.crypto.aes"] = aes_mod


_install_pyrogram_stub()


class FakeChat:
    def __init__(self, chat_id: int = -1001234567890, title: str = "Test Channel"):
        self.id = chat_id
        self.title = title


class FakeMedia:
    def __init__(
        self,
        file_name: str,
        file_size: int,
        mime_type: str = "video/x-matroska",
        file_id: str = "fake_file_id",
        file_unique_id: Optional[str] = None,
        local_path: Optional[Path] = None,
        raw_bytes: Optional[bytes] = None,
    ):
        self.file_name = file_name
        self.file_size = file_size
        self.mime_type = mime_type
        self.file_id = file_id
        self.file_unique_id = file_unique_id or f"uniq_{file_id}"
        self._local_path = Path(local_path) if local_path else None
        self._raw_bytes = raw_bytes


class FakeMessage:
    def __init__(
        self,
        msg_id: int,
        chat_id: int,
        file_name: str,
        local_path: Optional[Path] = None,
        raw_bytes: Optional[bytes] = None,
        kind: str = "document",
        mime_type: str = "video/x-matroska",
        caption: str = "",
        date=None,
        file_id: Optional[str] = None,
        file_unique_id: Optional[str] = None,
    ):
        import datetime

        self.id = msg_id
        self.chat = FakeChat(chat_id)
        if raw_bytes is not None:
            size = len(raw_bytes)
        elif local_path is not None:
            size = os.path.getsize(local_path)
        else:
            size = 0
        fid = file_id or f"fid_{chat_id}_{msg_id}"
        media = FakeMedia(
            file_name=file_name,
            file_size=size,
            mime_type=mime_type,
            file_id=fid,
            file_unique_id=file_unique_id or f"uniq_{fid}",
            local_path=local_path,
            raw_bytes=raw_bytes,
        )
        self.video = media if kind == "video" else None
        self.document = media if kind == "document" else None
        self.audio = media if kind == "audio" else None
        self.caption = caption
        self.date = date or datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)
        self._local_path = Path(local_path) if local_path else None
        self._raw_bytes = raw_bytes

    @property
    def media(self):
        return self.video or self.document or self.audio


class LocalFileTelegramClient:
    """Mock Pyrogram client serving local files / bytes in 1 MiB chunks like stream_media."""

    def __init__(self, messages: List[FakeMessage], block_size: int = 1024 * 1024):
        self.messages = {m.id: m for m in messages}
        self.block_size = block_size
        self.stream_calls = 0
        self.active_streams = 0
        self.max_concurrent_streams = 0
        self.bytes_read = 0
        self.call_log = []

    def _resolve_source(self, target):
        if hasattr(target, "_local_path") and target._local_path is not None:
            return target._local_path, None
        if hasattr(target, "_raw_bytes") and target._raw_bytes is not None:
            return None, target._raw_bytes
        if hasattr(target, "media") and target.media is not None:
            return target.media._local_path, target.media._raw_bytes
        raise ValueError(f"Cannot resolve local data source for {target!r}")

    async def stream_media(
        self, message_or_media, offset: int = 0, limit: int = 0
    ) -> AsyncGenerator[bytes, None]:
        local_path, raw_bytes = self._resolve_source(message_or_media)
        self.stream_calls += 1
        self.active_streams += 1
        self.max_concurrent_streams = max(self.max_concurrent_streams, self.active_streams)
        self.call_log.append((getattr(message_or_media, "id", None), offset, limit))
        try:
            byte_off = max(0, int(offset)) * self.block_size
            remaining_blocks = int(limit) if limit and limit > 0 else None
            if raw_bytes is not None:
                pos = byte_off
                yielded = 0
                while pos < len(raw_bytes) and (remaining_blocks is None or yielded < remaining_blocks):
                    chunk = raw_bytes[pos:pos + self.block_size]
                    if not chunk:
                        break
                    self.bytes_read += len(chunk)
                    yield chunk
                    pos += len(chunk)
                    yielded += 1
                    await asyncio.sleep(0)
            else:
                with open(local_path, "rb") as fh:
                    fh.seek(byte_off)
                    yielded = 0
                    while remaining_blocks is None or yielded < remaining_blocks:
                        chunk = fh.read(self.block_size)
                        if not chunk:
                            break
                        self.bytes_read += len(chunk)
                        yield chunk
                        yielded += 1
                        await asyncio.sleep(0)
        finally:
            self.active_streams -= 1

    async def download_media(self, message, in_memory: bool = True):
        import io

        local_path, raw_bytes = self._resolve_source(message)
        if raw_bytes is not None:
            data = raw_bytes
        else:
            data = Path(local_path).read_bytes()
        buf = io.BytesIO(data)
        buf.seek(0)
        return buf


@pytest.fixture
def isolated_cache(tmp_path):
    """Initialize SQLite cache in an isolated temp directory for each test."""
    import cache

    cache.close()
    db_file = tmp_path / "test_cache.db"
    cache.init(str(db_file))
    yield cache
    cache.close()
