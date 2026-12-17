"""Windows desktop launcher for Telegram Cloud (tCloud) using pywebview + aiohttp."""

from __future__ import annotations

import asyncio
import ctypes
import sys
import threading
import traceback
import webbrowser
from pathlib import Path

from aiohttp import web

from server import DATA_DIR, PORT, RESOURCE_DIR, create_app


def _set_windows_app_id() -> None:
    if sys.platform != 'win32':
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('tCloud.TelegramCloud.Desktop.1')
    except Exception:
        pass


def _start_backend() -> tuple[int, threading.Event, asyncio.AbstractEventLoop, threading.Thread]:
    ready = threading.Event()
    result: dict[str, object] = {}

    def _run_loop() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_event = asyncio.Event()
        result['loop'] = loop
        result['stop_event'] = stop_event

        async def _serve() -> None:
            app = create_app()
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            try:
                site = web.TCPSite(runner, '127.0.0.1', PORT)
                await site.start()
            except OSError:
                site = web.TCPSite(runner, '127.0.0.1', 0)
                await site.start()

            sockets = getattr(site, '_server', None) and site._server.sockets
            bound_port = sockets[0].getsockname()[1] if sockets else PORT
            result['port'] = bound_port
            ready.set()
            await stop_event.wait()
            await runner.cleanup()

        try:
            loop.run_until_complete(_serve())
        except Exception as exc:
            result['error'] = exc
            ready.set()
        finally:
            loop.close()

    thread = threading.Thread(target=_run_loop, name='tdrive-backend', daemon=True)
    thread.start()
    ready.wait(timeout=20)
    if 'error' in result:
        raise RuntimeError(f'Backend startup failed: {result["error"]}') from result['error']  # type: ignore[arg-type]
    if 'port' not in result:
        raise RuntimeError('Backend timed out while starting.')

    return (
        int(result['port']),  # type: ignore[arg-type]
        result['stop_event'],  # type: ignore[return-value]
        result['loop'],  # type: ignore[return-value]
        thread,
    )


def _shutdown_backend(
    stop_event: asyncio.Event,
    loop: asyncio.AbstractEventLoop,
    thread: threading.Thread,
) -> None:
    try:
        if not loop.is_closed():
            loop.call_soon_threadsafe(stop_event.set)
    except RuntimeError:
        pass
    thread.join(timeout=5)


def main() -> None:
    _set_windows_app_id()
    port, stop_event, loop, thread = _start_backend()
    url = f'http://127.0.0.1:{port}/'
    webview_data = Path(DATA_DIR) / 'webview_data'
    webview_data.mkdir(parents=True, exist_ok=True)
    icon_path = RESOURCE_DIR / 'logo.ico'

    try:
        import webview

        webview.settings['ALLOW_DOWNLOADS'] = True
        webview.create_window(
            'Telegram Cloud',
            url=url,
            width=1160,
            height=780,
            min_size=(360, 600),
            background_color='#121210',
        )
        start_kwargs: dict[str, object] = {
            'gui': 'edgechromium',
            'private_mode': False,
            'storage_path': str(webview_data),
        }
        if icon_path.exists():
            start_kwargs['icon'] = str(icon_path)
        try:
            webview.start(**start_kwargs)
        except TypeError:
            start_kwargs.pop('icon', None)
            webview.start(**start_kwargs)
    except Exception:
        try:
            (Path(DATA_DIR) / 'desktop.log').write_text(traceback.format_exc(), encoding='utf-8')
        except OSError:
            pass
        webbrowser.open(url)
        try:
            thread.join()
        except KeyboardInterrupt:
            pass
    finally:
        _shutdown_backend(stop_event, loop, thread)


if __name__ == '__main__':
    main()
