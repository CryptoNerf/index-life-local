"""One running copy.

The port is fixed, so a second launch cannot serve. It used to run the whole
startup anyway (migrations, backup, its own sync threads on the same
diary.db), fail to bind, and open its window on the first copy's server.
run.py now asks who holds the port before it starts anything.
"""
import http.server
import json
import os
import socket
import threading

import pytest
from flask import Flask

import run


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture
def serve():
    """Start a throwaway HTTP server; `serve(handler)` returns its port."""
    servers = []

    def _serve(handler_cls):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler_cls)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1]

    yield _serve
    for server in servers:
        server.shutdown()
        server.server_close()


def _instance_handler(info: dict, focused: bool = True, calls: list | None = None):
    class Handler(http.server.BaseHTTPRequestHandler):
        def _json(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path == '/_instance':
                self._json(info)
            else:
                self.send_error(404)

        def do_POST(self):  # noqa: N802
            if calls is not None:
                calls.append(self.path)
            self._json({'focused': focused})

        def log_message(self, *args):
            pass

    return Handler


class _Foreign(http.server.BaseHTTPRequestHandler):
    """Some other program's web server: a page for every path."""

    def do_GET(self):  # noqa: N802
        body = b'<html>not index.life</html>'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_a_free_port_means_start_normally():
    port = _free_port()
    assert run._port_answers(port) is False
    assert run._port_owner(port, f'http://127.0.0.1:{port}') == 'free'


def test_a_running_copy_is_recognised(serve):
    port = serve(_instance_handler({'app': 'index.life', 'pid': 1,
                                    'shutting_down': False}))
    url = f'http://127.0.0.1:{port}'
    assert run._running_instance(url)['pid'] == 1
    assert run._port_owner(port, url) == 'running'


def test_another_program_on_the_port_is_not_mistaken_for_us(serve, monkeypatch):
    monkeypatch.setattr(run.time, 'sleep', lambda *_: None)
    port = serve(_Foreign)
    url = f'http://127.0.0.1:{port}'
    assert run._running_instance(url) is None
    assert run._port_owner(port, url) == 'foreign'


def test_a_copy_that_is_leaving_is_waited_for(serve, monkeypatch):
    """Restart relaunches while the old process may still be pushing to the
    cloud. Handing over to it would leave nothing running."""
    port = serve(_instance_handler({'app': 'index.life', 'pid': 1,
                                    'shutting_down': True}))
    waited = []
    monkeypatch.setattr(run, '_wait_until_free',
                        lambda p, timeout=20.0: waited.append(p) or True)
    assert run._port_owner(port, f'http://127.0.0.1:{port}') == 'free'
    assert waited == [port]


def test_hand_over_asks_the_running_copy_to_come_forward(serve, monkeypatch):
    calls = []
    port = serve(_instance_handler({'app': 'index.life', 'pid': 1}, calls=calls))
    opened = []
    import webbrowser
    monkeypatch.setattr(webbrowser, 'open', lambda url: opened.append(url))
    run._hand_over(f'http://127.0.0.1:{port}')
    assert calls == ['/_instance/focus']
    assert opened == [], 'a copy with a window needs no browser tab'


def test_hand_over_opens_the_browser_when_there_is_no_window(serve, monkeypatch):
    port = serve(_instance_handler({'app': 'index.life', 'pid': 1}, focused=False))
    opened = []
    import webbrowser
    monkeypatch.setattr(webbrowser, 'open', lambda url: opened.append(url))
    url = f'http://127.0.0.1:{port}'
    run._hand_over(url)
    assert opened == [url]


# ── the endpoints the second launch talks to ──────────────────────────

@pytest.fixture
def client():
    from app import routes
    from app.security import register_security
    application = Flask('instance_tests')
    application.config['APP_VERSION'] = '9.9.9'
    register_security(application)
    application.register_blueprint(routes.bp)
    return application, application.test_client()


def test_instance_endpoint_names_the_process(client):
    application, c = client
    info = c.get('/_instance').get_json()
    assert info == {'app': 'index.life', 'pid': os.getpid(),
                    'version': '9.9.9', 'shutting_down': False}
    application.config['SHUTTING_DOWN'] = True
    assert c.get('/_instance').get_json()['shutting_down'] is True


def test_focus_calls_the_window_and_reports_it(client):
    application, c = client
    assert c.post('/_instance/focus').get_json() == {'focused': False}

    raised = []
    application.config['FOCUS_WINDOW'] = lambda: raised.append(1) or True
    assert c.post('/_instance/focus').get_json() == {'focused': True}
    assert raised == [1]


def test_focus_survives_a_window_that_cannot_be_raised(client):
    application, c = client

    def boom():
        raise RuntimeError('no window')

    application.config['FOCUS_WINDOW'] = boom
    assert c.post('/_instance/focus').get_json() == {'focused': False}


def test_a_web_page_cannot_poke_the_window(client):
    """The focus request is a POST, so the Origin check covers it."""
    _, c = client
    resp = c.post('/_instance/focus', headers={'Origin': 'https://evil.example'})
    assert resp.status_code == 403


# ── the photo's stored name ───────────────────────────────────────────

def test_a_cyrillic_photo_name_keeps_its_extension():
    """secure_filename('фото.png') is 'png': the file used to be saved as
    'png_<time>' with no extension."""
    from app.routes import stored_photo_name
    name = stored_photo_name('фото.png')
    assert name.startswith('photo_') and name.endswith('.png')
    assert stored_photo_name('Моё Фото.JPG').endswith('.jpg')
    assert stored_photo_name('me.jpeg').startswith('me_')
    assert '/' not in stored_photo_name('../../etc/passwd.png')
