"""tCloud / TDrive async backend powered by Telegram MTProto (Telethon) and aiohttp."""

from __future__ import annotations

import asyncio
import io
import json
import mimetypes
import os
import re
import socket
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web
from dotenv import load_dotenv
from telethon import TelegramClient, errors
from telethon.tl.functions.channels import CreateChannelRequest
from telethon.tl.types import (
    Channel,
    Chat,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
)


def get_resource_dir() -> Path:
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent


def get_data_dir() -> Path:
    if not getattr(sys, 'frozen', False):
        return Path(__file__).resolve().parent
    exe_dir = Path(sys.executable).resolve().parent
    if (exe_dir / 'tdrive.session').exists() or (exe_dir / '.env').exists():
        return exe_dir
    app_data = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData' / 'Local')) / 'TelegramCloud'
    app_data.mkdir(parents=True, exist_ok=True)
    return app_data


RESOURCE_DIR = get_resource_dir()
EXE_DIR = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
DATA_DIR = get_data_dir()

for _env_candidate in (DATA_DIR / '.env', EXE_DIR / '.env', RESOURCE_DIR / '.env'):
    if _env_candidate.exists():
        load_dotenv(_env_candidate, override=False)

API_ID = int(os.environ.get('TELEGRAM_API_ID', '0') or '0')
API_HASH = os.environ.get('TELEGRAM_API_HASH', '').strip()
DEFAULT_TARGET = os.environ.get('TELEGRAM_TARGET', 'me').strip() or 'me'
PORT = int(os.environ.get('PORT', '18423'))
HOST = os.environ.get('HOST', '0.0.0.0').strip() or '0.0.0.0'
SESSION_PATH = str(DATA_DIR / 'tdrive')
META_PATH = DATA_DIR / 'tdrive_meta.json'
INDEX_PATH = RESOURCE_DIR / 'index.html'
LOGO_PATH = RESOURCE_DIR / 'logo.png'
APPLE_ICON_PATH = RESOURCE_DIR / 'apple-touch-icon.png'
ICON_512_PATH = RESOURCE_DIR / 'icon-512.png'
MANIFEST_PATH = RESOURCE_DIR / 'manifest.webmanifest'
SW_PATH = RESOURCE_DIR / 'sw.js'
TMP_UPLOAD_DIR = DATA_DIR / 'tmp_uploads'
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
CAPTION_PREFIX = '[tCloud]'


def default_meta() -> dict[str, Any]:
    return {
        'target': DEFAULT_TARGET,
        'folders': [],
        'files': {},
    }


def load_meta() -> dict[str, Any]:
    if not META_PATH.exists():
        return default_meta()
    try:
        data = json.loads(META_PATH.read_text(encoding='utf-8'))
        return {
            'target': data.get('target') or DEFAULT_TARGET,
            'folders': list(data.get('folders') or []),
            'files': dict(data.get('files') or {}),
        }
    except (OSError, json.JSONDecodeError):
        return default_meta()


def save_meta(meta: dict[str, Any]) -> None:
    tmp = META_PATH.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(meta, indent=2), encoding='utf-8')
    tmp.replace(META_PATH)


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f'{num_bytes} B'
    if num_bytes < 1024 * 1024:
        return f'{round(num_bytes / 1024)} KB'
    if num_bytes < 1024 * 1024 * 1024:
        return f'{num_bytes / (1024 * 1024):.1f} MB'
    return f'{num_bytes / (1024 * 1024 * 1024):.2f} GB'


def format_relative_date(dt: datetime) -> str:
    local_dt = dt.astimezone()
    now_local = datetime.now().astimezone()
    days = (now_local.date() - local_dt.date()).days
    if days <= 0:
        return 'Today'
    if days == 1:
        return 'Yesterday'
    if days < 7:
        return local_dt.strftime('%A')
    return local_dt.strftime('%d.%m.%y')


def infer_type_and_kind(filename: str, mime_type: str = '') -> tuple[str, str]:
    ext = Path(filename).suffix.lower().lstrip('.')
    mime = (mime_type or '').lower()
    if ext == 'pdf' or mime == 'application/pdf':
        return 'pdf', 'PDF document'
    if ext in {'zip', 'rar', '7z', 'tar', 'gz', 'bz2', 'xz'} or 'zip' in mime or 'compressed' in mime:
        return 'archive', 'Archive'
    if ext in {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'heic', 'bmp'} or mime.startswith('image/'):
        return 'image', 'Image'
    if ext in {'mp4', 'mov', 'mkv', 'webm', 'avi', 'm4v'} or mime.startswith('video/'):
        return 'video', 'Movie'
    if ext in {'mp3', 'wav', 'flac', 'ogg', 'm4a', 'aac'} or mime.startswith('audio/'):
        return 'audio', 'Audio'
    return 'doc', 'Document'


def parse_caption_meta(text: str | None) -> dict[str, Any]:
    if not text or not text.startswith(CAPTION_PREFIX):
        return {}
    payload = text[len(CAPTION_PREFIX):].strip()
    try:
        parsed = json.loads(payload)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def extract_message_filename(msg: Any) -> str:
    if getattr(msg, 'document', None):
        for attr in getattr(msg.document, 'attributes', []) or []:
            if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
                return attr.file_name
            if isinstance(attr, DocumentAttributeAudio) and attr.title:
                return f'{attr.title}.mp3'
            if isinstance(attr, DocumentAttributeVideo):
                return f'Video_{msg.id}.mp4'
    if getattr(msg, 'file', None) and getattr(msg.file, 'name', None):
        return msg.file.name
    if getattr(msg, 'photo', None):
        return f'Photo_{msg.id}.jpg'
    ext = (getattr(getattr(msg, 'file', None), 'ext', '') or '').lstrip('.')
    return f'File_{msg.id}.{ext}' if ext else f'File_{msg.id}'


def serialize_message(msg: Any, meta: dict[str, Any]) -> dict[str, Any] | None:
    if not getattr(msg, 'media', None):
        return None
    file_obj = getattr(msg, 'file', None)
    size_bytes = int(getattr(file_obj, 'size', 0) or getattr(getattr(msg, 'document', None), 'size', 0) or 0)
    if size_bytes == 0 and not getattr(msg, 'photo', None) and not getattr(msg, 'document', None):
        return None

    filename = extract_message_filename(msg)
    mime_type = getattr(file_obj, 'mime_type', '') or mimetypes.guess_type(filename)[0] or 'application/octet-stream'
    item_type, kind = infer_type_and_kind(filename, mime_type)

    cap_meta = parse_caption_meta(getattr(msg, 'message', None))
    file_override = meta['files'].get(str(msg.id), {})
    folder_id = file_override.get('folder', cap_meta.get('folder'))
    favorite = bool(file_override.get('favorite', cap_meta.get('favorite', False)))

    msg_dt = msg.date or datetime.now(timezone.utc)
    ts = int(msg_dt.timestamp())

    return {
        'id': f'msg-{msg.id}',
        'msgId': msg.id,
        'name': filename,
        'type': item_type,
        'kind': kind,
        'mimeType': mime_type,
        'sizeBytes': size_bytes,
        'size': format_size(size_bytes),
        'date': format_relative_date(msg_dt),
        'timestamp': ts,
        'recency': -ts,
        'folder': folder_id,
        'favorite': favorite,
        'hasThumb': bool(getattr(msg, 'photo', None) or getattr(getattr(msg, 'document', None), 'thumbs', None)),
    }


def parse_range_header(header: str | None, total_size: int) -> tuple[int, int] | None:
    if not header or total_size <= 0:
        return None
    match = re.match(r'^bytes=(\d*)-(\d*)$', header.strip())
    if not match:
        return None
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return None
    if start_s:
        start = int(start_s)
        end = int(end_s) if end_s else total_size - 1
    else:
        suffix = int(end_s)
        start = max(0, total_size - suffix)
        end = total_size - 1
    if start < 0 or start >= total_size or end < start:
        return None
    return start, min(end, total_size - 1)


class TDriveService:
    """Owns the Telethon client, metadata persistence, and pending login state."""

    def __init__(self) -> None:
        if not API_ID or not API_HASH:
            raise RuntimeError('TELEGRAM_API_ID and TELEGRAM_API_HASH must be set in .env')
        self.client = TelegramClient(SESSION_PATH, API_ID, API_HASH)
        self.meta = load_meta()
        self.pending_auth: dict[str, str] = {}
        self.avatar_cache: tuple[int, bytes] | None = None
        self.thumb_sem = asyncio.Semaphore(4)
        self.thumb_cache: dict[int, bytes] = {}

    async def start(self, _app: web.Application) -> None:
        TMP_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        await self.client.connect()

    async def stop(self, _app: web.Application) -> None:
        if self.client.is_connected():
            await self.client.disconnect()

    async def ensure_connected(self) -> None:
        if not self.client.is_connected():
            await self.client.connect()

    async def resolve_target_entity(self) -> Any:
        target = self.meta.get('target') or 'me'
        if target == 'me':
            return 'me'
        try:
            target_id = int(target)
        except (TypeError, ValueError):
            target_id = target
        return await self.client.get_entity(target_id)

    async def describe_user(self) -> dict[str, Any] | None:
        if not await self.client.is_user_authorized():
            return None
        me = await self.client.get_me()
        if not me:
            return None
        full_name = ' '.join(part for part in [me.first_name, me.last_name] if part).strip()
        return {
            'id': me.id,
            'name': full_name or me.username or 'Telegram User',
            'username': me.username or '',
            'phone': me.phone or '',
        }

    async def list_targets(self) -> list[dict[str, str]]:
        targets = [{'id': 'me', 'title': 'Saved Messages', 'kind': 'Personal Cloud'}]
        async for dialog in self.client.iter_dialogs(limit=60):
            entity = dialog.entity
            if isinstance(entity, Channel):
                kind = 'Supergroup' if entity.megagroup else 'Channel'
                targets.append({'id': str(dialog.id), 'title': dialog.title or kind, 'kind': kind})
            elif isinstance(entity, Chat):
                targets.append({'id': str(dialog.id), 'title': dialog.title or 'Group', 'kind': 'Group'})
        return targets


def create_app() -> web.Application:
    service = TDriveService()
    app = web.Application(client_max_size=MAX_UPLOAD_BYTES)
    app['service'] = service
    app.on_startup.append(service.start)
    app.on_cleanup.append(service.stop)

    async def handle_index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(INDEX_PATH, headers={'Cache-Control': 'no-cache'})

    async def handle_logo(_request: web.Request) -> web.Response:
        if not LOGO_PATH.exists():
            return web.Response(status=404)
        return web.FileResponse(LOGO_PATH, headers={'Cache-Control': 'public, max-age=3600'})

    async def handle_apple_icon(_request: web.Request) -> web.Response:
        path = APPLE_ICON_PATH if APPLE_ICON_PATH.exists() else LOGO_PATH
        if not path.exists():
            return web.Response(status=404)
        return web.FileResponse(path, headers={'Cache-Control': 'public, max-age=86400'})

    async def handle_icon_512(_request: web.Request) -> web.Response:
        path = ICON_512_PATH if ICON_512_PATH.exists() else LOGO_PATH
        if not path.exists():
            return web.Response(status=404)
        return web.FileResponse(path, headers={'Cache-Control': 'public, max-age=86400'})

    async def handle_manifest(_request: web.Request) -> web.Response:
        if not MANIFEST_PATH.exists():
            return web.Response(status=404)
        return web.FileResponse(
            MANIFEST_PATH,
            headers={
                'Content-Type': 'application/manifest+json; charset=utf-8',
                'Cache-Control': 'public, max-age=3600',
            },
        )

    async def handle_sw(_request: web.Request) -> web.Response:
        if not SW_PATH.exists():
            return web.Response(status=404)
        return web.FileResponse(
            SW_PATH,
            headers={
                'Content-Type': 'application/javascript; charset=utf-8',
                'Cache-Control': 'no-cache',
            },
        )

    async def handle_health(_request: web.Request) -> web.Response:
        await service.ensure_connected()
        return web.json_response({
            'ok': True,
            'connected': service.client.is_connected(),
            'authorized': await service.client.is_user_authorized(),
        })

    async def handle_auth_status(_request: web.Request) -> web.Response:
        await service.ensure_connected()
        authorized = await service.client.is_user_authorized()
        user = await service.describe_user() if authorized else None
        return web.json_response({
            'apiConfigured': True,
            'connected': service.client.is_connected(),
            'authorized': authorized,
            'user': user,
            'target': service.meta.get('target', 'me'),
        })

    async def handle_auth_avatar(_request: web.Request) -> web.Response:
        await service.ensure_connected()
        if not await service.client.is_user_authorized():
            return web.Response(status=404)
        me = await service.client.get_me()
        if not me:
            return web.Response(status=404)
        if service.avatar_cache and service.avatar_cache[0] == me.id:
            return web.Response(body=service.avatar_cache[1], content_type='image/jpeg', headers={'Cache-Control': 'private, max-age=600'})
        buf = io.BytesIO()
        saved = await service.client.download_profile_photo('me', file=buf)
        if not saved:
            return web.Response(status=404)
        data = buf.getvalue()
        if not data:
            return web.Response(status=404)
        service.avatar_cache = (me.id, data)
        return web.Response(body=data, content_type='image/jpeg', headers={'Cache-Control': 'private, max-age=600'})

    async def handle_send_code(request: web.Request) -> web.Response:
        await service.ensure_connected()
        body = await request.json()
        phone = str(body.get('phone') or '').strip()
        if not phone:
            return web.json_response({'error': 'Phone number with country code is required.'}, status=400)
        try:
            sent = await service.client.send_code_request(phone)
            service.pending_auth = {'phone': phone, 'phone_code_hash': sent.phone_code_hash}
            return web.json_response({'ok': True, 'phone': phone})
        except errors.PhoneNumberInvalidError:
            return web.json_response({'error': 'Invalid phone number. Include country code (e.g. +91...).'}, status=400)
        except errors.FloodWaitError as exc:
            return web.json_response({'error': f'Too many requests. Wait {exc.seconds}s before retrying.'}, status=429)
        except Exception as exc:
            return web.json_response({'error': str(exc)}, status=400)

    async def handle_sign_in(request: web.Request) -> web.Response:
        await service.ensure_connected()
        body = await request.json()
        phone = str(body.get('phone') or service.pending_auth.get('phone') or '').strip()
        code = str(body.get('code') or '').strip()
        password = str(body.get('password') or '')

        try:
            if password and not code:
                await service.client.sign_in(password=password)
            else:
                if not phone or not code:
                    return web.json_response({'error': 'Phone and verification code are required.'}, status=400)
                try:
                    await service.client.sign_in(
                        phone=phone,
                        code=code,
                        phone_code_hash=service.pending_auth.get('phone_code_hash'),
                    )
                except errors.SessionPasswordNeededError:
                    if not password:
                        return web.json_response({'ok': False, 'needsPassword': True})
                    await service.client.sign_in(password=password)

            service.pending_auth.clear()
            user = await service.describe_user()
            return web.json_response({'ok': True, 'authorized': True, 'user': user})
        except errors.SessionPasswordNeededError:
            return web.json_response({'ok': False, 'needsPassword': True})
        except errors.PhoneCodeInvalidError:
            return web.json_response({'error': 'Incorrect verification code.'}, status=400)
        except errors.PhoneCodeExpiredError:
            return web.json_response({'error': 'Verification code expired. Request a new one.'}, status=400)
        except errors.PasswordHashInvalidError:
            return web.json_response({'error': 'Incorrect 2FA password.'}, status=400)
        except Exception as exc:
            return web.json_response({'error': str(exc)}, status=400)

    async def handle_logout(_request: web.Request) -> web.Response:
        await service.ensure_connected()
        if await service.client.is_user_authorized():
            await service.client.log_out()
            await service.client.connect()
        service.pending_auth.clear()
        return web.json_response({'ok': True, 'authorized': False})

    async def handle_targets(_request: web.Request) -> web.Response:
        await service.ensure_connected()
        if not await service.client.is_user_authorized():
            return web.json_response({'error': 'Not authorized'}, status=401)
        targets = await service.list_targets()
        return web.json_response({'targets': targets, 'current': service.meta.get('target', 'me')})

    async def handle_set_target(request: web.Request) -> web.Response:
        await service.ensure_connected()
        if not await service.client.is_user_authorized():
            return web.json_response({'error': 'Not authorized'}, status=401)
        body = await request.json()
        target = str(body.get('target') or 'me').strip() or 'me'
        service.meta['target'] = target
        save_meta(service.meta)
        return web.json_response({'ok': True, 'target': target})

    async def handle_create_channel(request: web.Request) -> web.Response:
        await service.ensure_connected()
        if not await service.client.is_user_authorized():
            return web.json_response({'error': 'Not authorized'}, status=401)
        body = await request.json()
        title = str(body.get('title') or 'tCloud Storage').strip() or 'tCloud Storage'
        result = await service.client(CreateChannelRequest(
            title=title,
            about='Private cloud storage managed by tCloud',
            megagroup=False,
        ))
        channel = result.chats[0]
        target_id = str(int(f'-100{channel.id}'))
        service.meta['target'] = target_id
        save_meta(service.meta)
        return web.json_response({'ok': True, 'target': target_id, 'title': title}, status=201)

    async def handle_list_files(_request: web.Request) -> web.Response:
        await service.ensure_connected()
        if not await service.client.is_user_authorized():
            return web.json_response({
                'authorized': False,
                'target': service.meta.get('target', 'me'),
                'folders': service.meta.get('folders', []),
                'files': [],
            })

        entity = await service.resolve_target_entity()
        files: list[dict[str, Any]] = []
        async for msg in service.client.iter_messages(entity, limit=250):
            serialized = serialize_message(msg, service.meta)
            if serialized:
                files.append(serialized)

        return web.json_response({
            'authorized': True,
            'target': service.meta.get('target', 'me'),
            'user': await service.describe_user(),
            'folders': service.meta.get('folders', []),
            'files': files,
        })

    async def handle_upload(request: web.Request) -> web.Response:
        await service.ensure_connected()
        if not await service.client.is_user_authorized():
            return web.json_response({'error': 'Sign in to Telegram first.'}, status=401)

        reader = await request.multipart()
        folder_id: str | None = None
        uploaded: list[dict[str, Any]] = []
        entity = await service.resolve_target_entity()

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == 'folder':
                raw_folder = (await part.text()).strip()
                folder_id = raw_folder or None
                continue
            if part.name != 'file':
                await part.release()
                continue

            filename = part.filename or f'upload-{uuid.uuid4().hex[:8]}'
            suffix = Path(filename).suffix
            fd, tmp_name = tempfile.mkstemp(prefix='tdrive_', suffix=suffix, dir=TMP_UPLOAD_DIR)
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, 'wb') as out_fh:
                    while True:
                        chunk = await part.read_chunk(size=256 * 1024)
                        if not chunk:
                            break
                        out_fh.write(chunk)

                caption_meta = {'folder': folder_id, 'favorite': False} if folder_id else None
                caption = f'{CAPTION_PREFIX} {json.dumps(caption_meta)}' if caption_meta else ''
                msg = await service.client.send_file(
                    entity,
                    str(tmp_path),
                    caption=caption,
                    force_document=True,
                    file_name=filename,
                )
                if folder_id:
                    service.meta['files'][str(msg.id)] = {'folder': folder_id, 'favorite': False}
                    save_meta(service.meta)
                item = serialize_message(msg, service.meta)
                if item:
                    uploaded.append(item)
            finally:
                tmp_path.unlink(missing_ok=True)

        if not uploaded:
            return web.json_response({'error': 'No files provided.'}, status=400)
        return web.json_response({'ok': True, 'files': uploaded}, status=201)

    async def handle_download(request: web.Request) -> web.StreamResponse:
        await service.ensure_connected()
        if not await service.client.is_user_authorized():
            return web.json_response({'error': 'Not authorized'}, status=401)

        try:
            msg_id = int(request.match_info['msg_id'])
        except ValueError:
            return web.json_response({'error': 'Invalid file ID'}, status=400)

        entity = await service.resolve_target_entity()
        msg = await service.client.get_messages(entity, ids=msg_id)
        if not msg or not getattr(msg, 'media', None):
            return web.json_response({'error': 'File not found in Telegram.'}, status=404)

        filename = extract_message_filename(msg)
        file_obj = getattr(msg, 'file', None)
        mime_type = getattr(file_obj, 'mime_type', '') or mimetypes.guess_type(filename)[0] or 'application/octet-stream'
        total_size = int(getattr(file_obj, 'size', 0) or 0)
        disposition = 'attachment' if request.query.get('download') == '1' else 'inline'
        encoded_name = quote(filename)

        byte_range = parse_range_header(request.headers.get('Range'), total_size)
        headers = {
            'Content-Type': mime_type,
            'Content-Disposition': f"{disposition}; filename*=UTF-8''{encoded_name}",
            'Accept-Ranges': 'bytes',
        }

        if byte_range is not None:
            start, end = byte_range
            length = end - start + 1
            headers['Content-Range'] = f'bytes {start}-{end}/{total_size}'
            headers['Content-Length'] = str(length)
            response = web.StreamResponse(status=206, headers=headers)
            await response.prepare(request)
            remaining = length
            async for chunk in service.client.iter_download(msg.media, offset=start, request_size=512 * 1024):
                if remaining <= 0:
                    break
                piece = chunk[:remaining]
                await response.write(piece)
                remaining -= len(piece)
            await response.write_eof()
            return response

        if total_size > 0:
            headers['Content-Length'] = str(total_size)
        response = web.StreamResponse(status=200, headers=headers)
        await response.prepare(request)
        async for chunk in service.client.iter_download(msg.media, request_size=512 * 1024):
            await response.write(chunk)
        await response.write_eof()
        return response

    async def handle_thumb(request: web.Request) -> web.Response:
        if not await service.client.is_user_authorized():
            return web.Response(status=401)
        try:
            msg_id = int(request.match_info['msg_id'])
        except ValueError:
            return web.Response(status=400)

        def _thumb_response(data: bytes) -> web.Response:
            if data.startswith(b'\x89PNG'):
                ctype = 'image/png'
            elif data[:4] == b'RIFF' and data[8:12] == b'WEBP':
                ctype = 'image/webp'
            else:
                ctype = 'image/jpeg'
            return web.Response(
                body=data,
                content_type=ctype,
                headers={'Cache-Control': 'private, max-age=3600'},
            )

        cached = service.thumb_cache.get(msg_id)
        if cached:
            return _thumb_response(cached)

        entity = await service.resolve_target_entity()
        msg = await service.client.get_messages(entity, ids=msg_id)
        if not msg or not getattr(msg, 'media', None):
            return web.Response(status=404)

        has_thumb = bool(getattr(msg, 'photo', None) or getattr(getattr(msg, 'document', None), 'thumbs', None))
        if not has_thumb:
            return web.Response(status=404)

        async with service.thumb_sem:
            cached = service.thumb_cache.get(msg_id)
            if cached:
                return _thumb_response(cached)
            buf = io.BytesIO()
            result = await service.client.download_media(msg, thumb=-1, file=buf)
            data = buf.getvalue() if result is not None else b''

        if not data:
            return web.Response(status=404)

        if len(service.thumb_cache) >= 240:
            service.thumb_cache.pop(next(iter(service.thumb_cache)))
        service.thumb_cache[msg_id] = data
        return _thumb_response(data)

    async def handle_create_folder(request: web.Request) -> web.Response:
        body = await request.json()
        name = str(body.get('name') or '').strip()
        parent = body.get('parent') or None
        if not name:
            return web.json_response({'error': 'Folder name is required.'}, status=400)

        folder = {
            'id': f'dir-{uuid.uuid4().hex[:8]}',
            'name': name,
            'parent': parent,
            'favorite': False,
            'date': 'Today',
            'timestamp': int(datetime.now(timezone.utc).timestamp()),
        }
        service.meta['folders'].append(folder)
        save_meta(service.meta)
        return web.json_response({'ok': True, 'folder': folder}, status=201)

    async def handle_patch_item(request: web.Request) -> web.Response:
        item_id = request.match_info['item_id']
        body = await request.json()

        if item_id.startswith('dir-'):
            folder = next((f for f in service.meta['folders'] if f['id'] == item_id), None)
            if not folder:
                return web.json_response({'error': 'Folder not found.'}, status=404)
            if 'favorite' in body:
                folder['favorite'] = bool(body['favorite'])
            if 'name' in body and str(body['name']).strip():
                folder['name'] = str(body['name']).strip()
            if 'parent' in body:
                folder['parent'] = body['parent'] or None
            save_meta(service.meta)
            return web.json_response({'ok': True, 'folder': folder})

        if item_id.startswith('msg-'):
            msg_key = item_id[4:]
            entry = dict(service.meta['files'].get(msg_key) or {})
            if 'favorite' in body:
                entry['favorite'] = bool(body['favorite'])
            if 'folder' in body:
                entry['folder'] = body['folder'] or None
            service.meta['files'][msg_key] = entry
            save_meta(service.meta)
            return web.json_response({'ok': True, 'id': item_id, 'meta': entry})

        return web.json_response({'error': 'Unknown item ID'}, status=400)

    async def handle_delete_item(request: web.Request) -> web.Response:
        item_id = request.match_info['item_id']

        if item_id.startswith('dir-'):
            target_folder = next((f for f in service.meta['folders'] if f['id'] == item_id), None)
            if not target_folder:
                return web.json_response({'error': 'Folder not found.'}, status=404)
            parent_id = target_folder.get('parent')
            for f in service.meta['folders']:
                if f.get('parent') == item_id:
                    f['parent'] = parent_id
            for file_meta in service.meta['files'].values():
                if file_meta.get('folder') == item_id:
                    file_meta['folder'] = parent_id
            service.meta['folders'] = [f for f in service.meta['folders'] if f['id'] != item_id]
            save_meta(service.meta)
            return web.json_response({'ok': True})

        if item_id.startswith('msg-'):
            await service.ensure_connected()
            if not await service.client.is_user_authorized():
                return web.json_response({'error': 'Not authorized'}, status=401)
            msg_id = int(item_id[4:])
            entity = await service.resolve_target_entity()
            await service.client.delete_messages(entity, [msg_id])
            service.meta['files'].pop(str(msg_id), None)
            save_meta(service.meta)
            return web.json_response({'ok': True})

        return web.json_response({'error': 'Unknown item ID'}, status=400)

    app.router.add_get('/', handle_index)
    app.router.add_get('/index.html', handle_index)
    app.router.add_get('/logo.png', handle_logo)
    app.router.add_get('/apple-touch-icon.png', handle_apple_icon)
    app.router.add_get('/apple-touch-icon-precomposed.png', handle_apple_icon)
    app.router.add_get('/icon-512.png', handle_icon_512)
    app.router.add_get('/manifest.webmanifest', handle_manifest)
    app.router.add_get('/sw.js', handle_sw)
    app.router.add_get('/api/health', handle_health)
    app.router.add_get('/api/auth/status', handle_auth_status)
    app.router.add_get('/api/auth/avatar', handle_auth_avatar)
    app.router.add_post('/api/auth/send-code', handle_send_code)
    app.router.add_post('/api/auth/sign-in', handle_sign_in)
    app.router.add_post('/api/auth/logout', handle_logout)
    app.router.add_get('/api/targets', handle_targets)
    app.router.add_post('/api/target', handle_set_target)
    app.router.add_post('/api/targets/create', handle_create_channel)
    app.router.add_get('/api/files', handle_list_files)
    app.router.add_post('/api/upload', handle_upload)
    app.router.add_get('/api/download/{msg_id}', handle_download)
    app.router.add_get('/api/thumb/{msg_id}', handle_thumb)
    app.router.add_post('/api/folders', handle_create_folder)
    app.router.add_patch('/api/items/{item_id}', handle_patch_item)
    app.router.add_delete('/api/items/{item_id}', handle_delete_item)
    return app


def _get_lan_ip() -> str | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(('8.8.8.8', 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


if __name__ == '__main__':
    print(f'Starting Telegram Cloud server on http://localhost:{PORT}/')
    lan_ip = _get_lan_ip()
    if lan_ip and HOST in ('0.0.0.0', '::'):
        print(f'Open on iPhone Safari (same Wi-Fi): http://{lan_ip}:{PORT}/')
    web.run_app(create_app(), host=HOST, port=PORT, print=None)
