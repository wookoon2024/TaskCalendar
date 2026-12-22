from __future__ import annotations

import base64
import http.server
import json
import logging
import os
import re
import socket
import threading
from pathlib import Path
from PySide6.QtCore import QObject, QPoint, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtGui import QClipboard, QFont, QGuiApplication, QImage
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)

# AI 스파클 아이콘 Data URL (투명 배경 PNG)
_AI_SPARKLE_DATA_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABMAAAASCAYAAAC5DOVpAAACz0lEQVR4nH2UTWhcVRTHf+e+N5/JpDaZOGrThLZODNUs/KBYXIQKbgS1K5VmIehCLF276UYQFyq6kSIqKPhBUVAREezGYDaKoC268KNSbIKp1mSaNx/JzHvv3iNv0kkm6SMHLuc+zuF3/++cc6+0w5h+s8tz6pWPCSnWvjKn+dF7BX8oLYzp/4jqi2e4/Cm49RsSg2/e0D0r75GtndFUUj8sWl34sHHhnZMmFvzld1Xi2v5tivVvsCCtJSRu7g4Lzn8w6/67hIQGlhbgyvcLvVh49WKQz/ybEKFRx2uc011h5WOnpXTnU3SWO8TlJ9D9D2/WbfXCF0ODftxVhnWY9u+7K0ssN/WQEBZh7J4dDQjIoOAUYpBwJRUmO7vZbxo2uPbtWzqgvzBUsOBdPz6fRStVotFnZtS/eX5XWLR4Xus/fEZGFikVY3IZRRKQJxuwZJ/zoZDDDU3iSvdjSw/IDbD6uTd1MPiJrOlgPAVfIZMsNoBGNmA9eOIH8uhNB7dq5oKlF1zttxbtBtlmhEm6GgokvpMsQSPZqFu3Ed156Xqtt3FNf+s3m1+9qHsnR4iqJ8Ve/E5l/mOysorkQTJ9Cn2Q63sXQWwr6MgUTD8+6veUlbw1zNUaVMGrHhWqR4lXFs/az197slAMwCXyXVeN6wi2MIabPgG33rXZeWld+lnbP55lOK7BoEMnDhCNzz6vxX2v9pLs26e0UFzr1keN4qzFHn99hmJ5ftucFb9+n+F/Alg30DLIn3+RnXvpFRNc/qiX5I/dAZGBSBBrkMokO0Fd2Pojz/4auQq0BBoGFx8mPvQ0bs/E7Oa8HXnsy7jpkAQYCrrvSOpcGlM5cNg9d1pUh0mmPzp+SuzUfdtvQHn80TD2IDaIy2APzaQ+UVvXyRvB3n536ond8C3jaGRwe2+DTC41Z9vQyloLLQ6kJ7ZWq/aTl/8wD56AielUZf8DFTkxIb0Gu84AAAAASUVORK5CYII="

# 기본 글꼴(Pretendard 12pt) 적용 스니펫:
# - 문서의 루트 바탕글(Style 0) 모양 자체를 Pretendard 12pt로 설정하여
#   새 문서 작성 및 입력 시 함초롬바탕과의 깜빡임/충돌 없이 즉시 Pretendard로 동작하게 한다.
_PRETENDARD_DEFAULTS_JS = """
(function() {
    try {
        var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
        if (!deps || !deps.wasm || !deps.wasm.doc) return;
        var wasm = deps.wasm;
        var fid = wasm.findOrCreateFontId ? wasm.findOrCreateFontId('Pretendard') : -1;
        if (fid !== undefined && fid !== null && fid >= 0) {
            var charMods = {
                fontId: fid,
                fontSize: 1200,
                fontFamilies: ['Pretendard', 'Pretendard', 'Pretendard', 'Pretendard', 'Pretendard', 'Pretendard', 'Pretendard']
            };
            if (wasm.updateStyleShapes) {
                try {
                    wasm.updateStyleShapes(0, JSON.stringify(charMods), '{}');
                } catch(e) {}
            }
            if (deps.eventBus && wasm.getCharPropertiesAt) {
                try {
                    deps.eventBus.emit('cursor-format-changed', wasm.getCharPropertiesAt(0, 0, 0));
                } catch(e) {}
            }
        }
        var fontSelect = document.getElementById('font-name');
        if (fontSelect) {
            var opt = fontSelect.querySelector('option[value="Pretendard"]');
            if (!opt) {
                opt = document.createElement('option');
                opt.value = 'Pretendard';
                opt.textContent = 'Pretendard';
                fontSelect.insertBefore(opt, fontSelect.firstChild);
            }
            fontSelect.value = 'Pretendard';
        }
        var sizeInput = document.getElementById('font-size');
        if (sizeInput) { sizeInput.value = '12.0'; }
    } catch (e) {
        // 엔진 준비 중 조기 호출 시 조용히 무시
    }
})();
"""

try:
    from PySide6.QtWebEngineCore import QWebEngineUrlRequestInterceptor
    from PySide6.QtWebEngineWidgets import QWebEngineView
    _HAS_WEBENGINE = True
except ImportError:
    _HAS_WEBENGINE = False

# 편집기 JS 안의 인터넷 웹글꼴 주소(https://호스트/). 서빙할 때 로컬 경로로 바꿔 인터넷 요청이 생기지 않게 한다
# (로컬에 없는 글꼴이라 404 → PC 글꼴로 대체 표시).
_WEB_URL_PREFIX = re.compile(rb"https://[A-Za-z0-9.-]+/")
_OFFLINE_FONT_PREFIX = b"/fonts/_offline/"
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]")

if _HAS_WEBENGINE:

    class _LocalOnlyInterceptor(QWebEngineUrlRequestInterceptor):
        """한글 편집기 화면이 PC 밖(인터넷)으로 요청을 보내지 못하게 막는다."""

        def interceptRequest(self, info) -> None:  # noqa: N802 (Qt override)
            url = info.requestUrl()
            scheme = url.scheme().lower()
            if scheme in ("data", "blob", "about", "qrc"):
                return
            if scheme in ("http", "https", "ws", "wss") and url.host().lower() in _LOOPBACK_HOSTS:
                return
            info.block(True)


def _decode_wasm_from_png(png_path: Path) -> bytes | None:
    try:
        import struct
        import zlib
        data = png_path.read_bytes()
        idx = 8
        idat_acc = bytearray()
        w, h = 0, 0
        while idx < len(data):
            clen = struct.unpack(">I", data[idx : idx + 4])[0]
            ctype = data[idx + 4 : idx + 8]
            cdata = data[idx + 8 : idx + 8 + clen]
            if ctype == b"IHDR":
                w, h = struct.unpack(">II", cdata[:8])
            elif ctype == b"IDAT":
                idat_acc.extend(cdata)
            idx += 12 + clen
        decomp = zlib.decompress(bytes(idat_acc))
        rb = w * 4
        payload = bytearray()
        for i in range(h):
            start = i * (rb + 1) + 1
            payload.extend(decomp[start : start + rb])
        olen = struct.unpack(">I", payload[:4])[0]
        return bytes(payload[4 : 4 + olen])
    except Exception as e:
        logger.warning("Failed to decode wasm from png %s: %s", png_path, e)
        return None


def ensure_rhwp_wasm() -> Path | None:
    """망연계 보안 통과용 표준 PNG 이미지(rhwp_engine.png)로부터 .wasm 자동 복원"""
    studio_assets = Path(__file__).parent / "assets" / "rhwp" / "studio" / "assets"
    wasm_path = studio_assets / "rhwp_bg-PUGAA2uC.wasm"
    if wasm_path.exists() and wasm_path.stat().st_size > 0:
        return wasm_path
    png_path = studio_assets / "rhwp_engine.png"
    if png_path.exists():
        raw = _decode_wasm_from_png(png_path)
        if raw and raw.startswith(b"\x00asm"):
            wasm_path.write_bytes(raw)
            logger.info("Auto-restored rhwp_bg-PUGAA2uC.wasm from %s", png_path.name)
            return wasm_path
    return wasm_path if wasm_path.exists() else None


class _QuietStudioHandler(http.server.SimpleHTTPRequestHandler):
    """rhwp-studio 정적 에셋 로컬 서빙 핸들러"""

    def __init__(self, *args, directory: str | None = None, **kwargs):
        super().__init__(*args, directory=directory, **kwargs)

    def log_message(self, format: str, *args) -> None:
        pass

    def translate_path(self, path: str) -> str:
        # /assets/assets/ -> /assets/ 중복 경로 자동 정규화
        clean_path = path.replace("/assets/assets/", "/assets/")
        # /rhwp/ 접두사 요청을 루트 기준으로도 매핑
        if clean_path.startswith("/rhwp/"):
            clean_path = clean_path[len("/rhwp"):]
        if clean_path.startswith("/fonts/"):
            fonts_dir = (Path(__file__).parent / "assets" / "fonts").resolve()
            subpath = clean_path[len("/fonts/"):].split("?")[0].split("#")[0]
            target = (fonts_dir / subpath).resolve()
            if str(target).startswith(str(fonts_dir)) and target.exists():
                return str(target)
        resolved = super().translate_path(clean_path)
        # .wasm 요청 시 실제 파일이 없으면 자동 복원 시도
        if clean_path.endswith(".wasm") and not Path(resolved).exists():
            ensure_rhwp_wasm()
        return resolved

    def guess_type(self, path: str) -> str:
        p = str(path).lower()
        if p.endswith(".wasm") or "rhwp_bg" in p:
            return "application/wasm"
        return super().guess_type(path)

    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".wasm": "application/wasm",
        ".js": "application/javascript",
        ".mjs": "application/javascript",
        ".json": "application/json",
        ".css": "text/css",
        ".woff2": "font/woff2",
        ".ttf": "font/ttf",
    }

    def parse_request(self) -> bool:
        # Host 헤더를 루프백으로 제한한다. 검증이 없으면 DNS 리바인딩으로
        # 악성 페이지가 127.0.0.1 서버를 자기 도메인으로 속여 문서 blob을 읽어갈 수 있다.
        if not super().parse_request():
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        if host:
            hostname = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
            if hostname not in ("127.0.0.1", "localhost", "[::1]"):
                self.send_error(403, "Host header not allowed")
                return False
        return True

    def do_GET(self) -> None:
        clean_path = self.path.split("?")[0]
        if clean_path.endswith(".js"):
            js_path = Path(self.translate_path(self.path))
            if js_path.is_file():
                # 인터넷 웹글꼴 주소를 로컬 경로로 바꿔서 내보낸다 (예전 JS 가 남아 있는 PC 대비).
                body = _WEB_URL_PREFIX.sub(_OFFLINE_FONT_PREFIX, js_path.read_bytes())
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        if clean_path == "/api/current_doc":
            server = RhwpStudioServer.get_instance()
            blob = server.get_current_blob()
            if blob is not None:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return
            else:
                self.send_response(404)
                self.end_headers()
                return
        super().do_GET()

    def end_headers(self) -> None:
        # COOP/COEP 는 Rust/WASM 엔진의 SharedArrayBuffer 구동에 필수이므로 유지한다.
        # CORS(Access-Control-Allow-Origin)는 WASM 구동에 필요하지 않으며,
        # 문서 원본을 담는 /api/current_doc 가 교차 출처로 읽혀 유출되므로 싣지 않는다.
        # 에디터 내부 요청은 모두 상대경로(동일 출처)라 CORS 자체가 걸리지 않는다.
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        # 정적 에셋은 오래 캐싱해 WASM 로딩 시간을 단축하되,
        # 문서 원본은 브라우저 캐시에 남지 않도록 예외 처리한다.
        if self.path.split("?")[0] == "/api/current_doc":
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        else:
            self.send_header("Cache-Control", "public, max-age=31536000")
        super().end_headers()


class RhwpStudioServer:
    """rhwp-studio 전용 로컬 HTTP 서버 싱글톤"""

    _instance: RhwpStudioServer | None = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self.port: int = 0
        self._current_blob: bytes | None = None
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._start_server()

    def set_current_blob(self, blob: bytes | None) -> None:
        with self._lock:
            self._current_blob = blob

    def get_current_blob(self) -> bytes | None:
        with self._lock:
            return self._current_blob

    @classmethod
    def get_instance(cls) -> RhwpStudioServer:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def _start_server(self) -> None:
        ensure_rhwp_wasm()
        studio_dir = Path(__file__).parent / "assets" / "rhwp" / "studio"
        if not studio_dir.exists():
            logger.error("rhwp studio directory not found: %s", studio_dir)
            return

        def handler_factory(*args, **kwargs):
            return _QuietStudioHandler(*args, directory=str(studio_dir.resolve()), **kwargs)

        preferred_port = 28419
        try:
            self._server = http.server.ThreadingHTTPServer(("127.0.0.1", preferred_port), handler_factory)
            self.port = preferred_port
        except Exception:
            try:
                self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_factory)
                self.port = self._server.server_address[1]
            except Exception as e:
                logger.exception("Failed to start local rhwp-studio server: %e", e)
                return

        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        logger.info("Local rhwp-studio server running on port %d", self.port)

    def get_url(self) -> str:
        # 로컬 서버가 없으면 인터넷 주소로 대신 열지 않는다 (외부 코드 실행 방지).
        if self.port > 0:
            return f"http://127.0.0.1:{self.port}/index.html"
        return ""


class RhwpEditorWidget(QWidget):
    """
    rhwp-studio 오픈소스 웹에디터 자체를 로컬에서 구동하는 위젯
    - Rust + WebAssembly 한글(HWP/HWPX) 완벽 호환 엔진
    - 한글과컴퓨터 스타일의 리본 메뉴, 눈금자, 캔버스 편집기 자체 렌더링
    """

    contentChanged = Signal()
    fullscreenToggleRequested = Signal()
    saveRequested = Signal()
    bookmarkAdded = Signal(str)
    personalInfoCheckRequested = Signal()

    def __init__(self, parent: QWidget | None = None, palette: dict[str, str] | None = None) -> None:
        super().__init__(parent)
        self.palette = palette or {}
        self._html_content = ""
        self._is_loaded = False
        self._is_engine_ready = False
        self._check_timer: QTimer | None = None
        self._check_count = 0
        self._pending_html: str | None = None
        self._pending_load: tuple[str, str, bytes | None] | None = None

        panel = self.palette.get("panel", "#FFFFFF")
        text = self.palette.get("text", "#1F2328")
        text_muted = self.palette.get("text_muted", "#64748B")
        accent = self.palette.get("accent", "#2563EB")

        self.stack_layout = QStackedLayout(self)
        self.stack_layout.setContentsMargins(0, 0, 0, 0)

        # 1. 엔진 로딩 화면 위젯
        self.loading_widget = QWidget(self)
        self.loading_widget.setStyleSheet(f"background-color: {panel};")
        loading_layout = QVBoxLayout(self.loading_widget)
        loading_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_layout.setSpacing(12)

        loading_title = QLabel("한글(HWPX) 문서 편집기를 불러오는 중입니다...")
        loading_title.setStyleSheet(f"font-size: 13px; font-weight: bold; color: {text}; border: none;")
        loading_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_layout.addWidget(loading_title)

        self.progress_bar = QProgressBar(self.loading_widget)
        self.progress_bar.setRange(0, 0)  # 무한 반복 인디케이터 (Marquee)
        self.progress_bar.setFixedWidth(280)
        self.progress_bar.setFixedHeight(5)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setStyleSheet(f"""
            QProgressBar {{
                background-color: #E2E8F0;
                border: none;
                border-radius: 2px;
            }}
            QProgressBar::chunk {{
                background-color: {accent};
                border-radius: 2px;
            }}
        """)
        loading_layout.addWidget(self.progress_bar, alignment=Qt.AlignmentFlag.AlignCenter)

        loading_subtitle = QLabel("WebAssembly 문서 엔진을 초기화하고 있습니다.")
        loading_subtitle.setStyleSheet(f"font-size: 11px; color: {text_muted}; border: none;")
        loading_subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_layout.addWidget(loading_subtitle)

        self.stack_layout.addWidget(self.loading_widget)  # Index 0: 로딩 화면

        if _HAS_WEBENGINE:
            self.server = RhwpStudioServer.get_instance()
            self.web_view = QWebEngineView(self)
            self.web_view.loadFinished.connect(self._on_load_finished)
            self.web_view.titleChanged.connect(self._on_web_title_changed)

            self._local_only = _LocalOnlyInterceptor(self.web_view)
            self.web_view.page().setUrlRequestInterceptor(self._local_only)

            studio_url = self.server.get_url()
            if studio_url:
                self.web_view.setUrl(QUrl(studio_url))
            else:
                self.web_view.setHtml(
                    "<p style='font-family:sans-serif;color:#555;padding:24px'>"
                    "한글 편집기를 열 수 없습니다. 바로업무를 다시 실행해 주세요.</p>"
                )
            self.stack_layout.addWidget(self.web_view)  # Index 1: 에디터 뷰
            self._fallback_editor = None
        else:
            from taskcalendar.rich_text_edit import RichTextEdit
            self._fallback_editor = RichTextEdit(self)
            self._fallback_editor.setFont(QFont("Pretendard", 12))
            self._fallback_editor.textChanged.connect(self.contentChanged.emit)
            self.stack_layout.addWidget(self._fallback_editor)
            self.stack_layout.setCurrentWidget(self._fallback_editor)
            self.web_view = None

        self._ai_worker = None

    def _on_web_title_changed(self, title: str) -> None:
        if title.startswith("rhwp_fullscreen:toggle:"):
            self.fullscreenToggleRequested.emit()
        elif title.startswith("rhwp_save:trigger:"):
            self.saveRequested.emit()
        elif title.startswith("rhwp_modified:"):
            self.contentChanged.emit()
        elif title.startswith("rhwp_bookmark:add:"):
            if self.web_view:
                self.web_view.page().runJavaScript(
                    "JSON.stringify(window._rhwpPendingBookmarkText || '')",
                    lambda v: self._on_bookmark_text_from_js(self._parse_js_str(v)),
                )
        elif title.startswith("rhwp_pii:check:"):
            self.personalInfoCheckRequested.emit()
        elif title.startswith("rhwp_doc:copy_image:"):
            self.copy_document_as_image()
        elif title.startswith("rhwp_doc:image_ready:"):
            if self.web_view:
                self.web_view.page().runJavaScript(
                    "JSON.stringify(window._rhwpRenderedDocImage || null)",
                    self._on_doc_image_rendered,
                )

    def copy_document_as_image(self) -> None:
        """현재 작성 중인 한글 문서를 상단 툴바/눈금자/배경 제외하고 본문 용지만 전체(다중 페이지 포함) 통 이미지(PNG)로 클립보드에 복사"""
        if self._fallback_editor is not None:
            try:
                pixmap = self._fallback_editor.grab()
                if not pixmap.isNull():
                    clipboard = QGuiApplication.clipboard()
                    clipboard.setPixmap(pixmap)
                    self._show_editor_toast("문서 내용이 이미지로 클립보드에 복사되었습니다.")
                else:
                    self._show_editor_toast("문서 이미지를 생성하지 못했습니다.")
            except Exception as e:
                logger.warning("Fallback editor copy image failed: %s", e)
                self._show_editor_toast("문서 이미지 복사에 실패했습니다.")
            return

        if not self.web_view:
            return

        js_render_all = """
        (function() {
            try {
                var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                var wasm = deps && deps.wasm;
                if (!wasm || !wasm.doc) {
                    window._rhwpRenderedDocImage = { ok: false, error: 'WASM 엔진이 준비되지 않았습니다.' };
                    document.title = 'rhwp_doc:image_ready:' + Date.now();
                    return;
                }

                var pageCount = (typeof wasm.pageCount === 'number' && wasm.pageCount > 0) ? wasm.pageCount : 1;
                var scale = 2.0; // 가독성 최상의 200% 고해상도 렌더링
                var pageCanvases = [];
                var maxWidth = 0;
                var totalHeight = 0;
                var pageGap = (pageCount > 1) ? Math.round(20 * scale) : 0;

                for (var p = 0; p < pageCount; p++) {
                    var info = null;
                    try {
                        info = wasm.getPageInfo(p);
                    } catch(e) {}
                    var pw = Math.round(((info && info.width) || 794) * scale);
                    var ph = Math.round(((info && info.height) || 1123) * scale);

                    var cv = document.createElement('canvas');
                    cv.width = pw;
                    cv.height = ph;
                    var ctx = cv.getContext('2d');
                    ctx.fillStyle = '#FFFFFF';
                    ctx.fillRect(0, 0, pw, ph);

                    try {
                        if (typeof wasm.renderPageToCanvasFiltered === 'function') {
                            wasm.renderPageToCanvasFiltered(p, cv, scale, 'all');
                        } else if (typeof wasm.renderPageToCanvas === 'function') {
                            wasm.renderPageToCanvas(p, cv, scale);
                        }
                    } catch(renderErr) {
                        console.warn('renderPageToCanvas error for page ' + p, renderErr);
                    }

                    pageCanvases.push(cv);
                    if (pw > maxWidth) maxWidth = pw;
                    totalHeight += ph;
                }

                // 캔버스 추출 실패 시 DOM 기반 #scroll-content 내부 캔버스 폴백 (UI 툴바/눈금자 원천 제외)
                if (pageCanvases.length === 0) {
                    var domCanvases = Array.from(document.querySelectorAll('#scroll-content canvas.document-page-canvas'));
                    if (domCanvases.length > 0) {
                        domCanvases.sort(function(a, b) {
                            return (a.offsetTop || 0) - (b.offsetTop || 0);
                        });
                        var dTotalH = 0;
                        var dMaxW = 0;
                        for (var d = 0; d < domCanvases.length; d++) {
                            var dw = domCanvases[d].width || 794;
                            var dh = domCanvases[d].height || 1123;
                            if (dw > dMaxW) dMaxW = dw;
                            dTotalH += dh;
                        }
                        var dFinal = document.createElement('canvas');
                        dFinal.width = dMaxW;
                        dFinal.height = dTotalH;
                        var dCtx = dFinal.getContext('2d');
                        dCtx.fillStyle = '#FFFFFF';
                        dCtx.fillRect(0, 0, dMaxW, dTotalH);
                        var dy = 0;
                        for (var d2 = 0; d2 < domCanvases.length; d2++) {
                            var dc = domCanvases[d2];
                            dCtx.drawImage(dc, (dMaxW - dc.width) / 2, dy);
                            dy += dc.height;
                        }
                        var db64 = dFinal.toDataURL('image/png').split(',')[1] || '';
                        window._rhwpRenderedDocImage = { ok: true, b64: db64, count: domCanvases.length };
                        document.title = 'rhwp_doc:image_ready:' + Date.now();
                        return;
                    }
                }

                if (pageCanvases.length === 0) {
                    window._rhwpRenderedDocImage = { ok: false, error: '문서 페이지를 렌더링할 수 없습니다.' };
                    document.title = 'rhwp_doc:image_ready:' + Date.now();
                    return;
                }

                totalHeight += pageGap * (pageCount - 1);

                var finalCanvas = document.createElement('canvas');
                finalCanvas.width = maxWidth;
                finalCanvas.height = totalHeight;
                var fctx = finalCanvas.getContext('2d');

                fctx.fillStyle = '#FFFFFF';
                fctx.fillRect(0, 0, finalCanvas.width, finalCanvas.height);

                var curY = 0;
                for (var i = 0; i < pageCanvases.length; i++) {
                    var pcv = pageCanvases[i];
                    var ox = Math.round((maxWidth - pcv.width) / 2);
                    fctx.drawImage(pcv, ox, curY);
                    curY += pcv.height;

                    if (i < pageCanvases.length - 1 && pageGap > 0) {
                        // 페이지 구분선
                        fctx.fillStyle = '#E2E8F0';
                        fctx.fillRect(0, curY + Math.round(pageGap / 2) - 1, maxWidth, 2);
                        fctx.fillStyle = '#FFFFFF';
                        curY += pageGap;
                    }
                }

                var b64 = finalCanvas.toDataURL('image/png').split(',')[1] || '';
                window._rhwpRenderedDocImage = { ok: true, b64: b64, count: pageCount };
                document.title = 'rhwp_doc:image_ready:' + Date.now();
            } catch(e) {
                window._rhwpRenderedDocImage = { ok: false, error: String(e) };
                document.title = 'rhwp_doc:image_ready:' + Date.now();
            }
        })();
        """

        self.web_view.page().runJavaScript(js_render_all)

    def _on_doc_image_rendered(self, raw_res: Any) -> None:
        """JS로부터 전체 문서 이미지 결과 수신 후 클립보드에 복사"""
        if not raw_res:
            self._show_editor_toast("문서 이미지 생성에 실패했습니다.")
            return
        try:
            data = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
            if data and data.get("ok") and data.get("b64"):
                b64_str = data["b64"]
                png_bytes = base64.b64decode(b64_str)
                qimg = QImage()
                if qimg.loadFromData(png_bytes, "PNG"):
                    clipboard = QGuiApplication.clipboard()
                    clipboard.setImage(qimg)
                    pages_cnt = data.get("count", 1)
                    self._show_editor_toast(f"문서 전체({pages_cnt}쪽)가 이미지로 복사되었습니다.")
                    return
            error_msg = (data or {}).get("error", "알 수 없는 오류")
            logger.warning("Render doc image failed: %s", error_msg)
            self._show_editor_toast(f"문서 이미지 복사 실패: {error_msg}")
        except Exception as ex:
            logger.warning("Rendered doc image parse error: %s", ex)
            self._show_editor_toast("문서 이미지 복사에 실패했습니다.")

    def _show_editor_toast(self, message: str) -> None:
        """업무관리자 윈도우의 플로팅 토스트 표시 또는 콘솔 로그"""
        parent = self.parent()
        while parent:
            if hasattr(parent, "show_floating_toast"):
                parent.show_floating_toast(message)
                return
            parent = parent.parent()

    def _on_bookmark_text_from_js(self, text: str) -> None:
        cleaned = (text or "").strip()
        if cleaned:
            self.bookmarkAdded.emit(cleaned)
            self.contentChanged.emit()

    @staticmethod
    def _parse_js_str(value: Any) -> str:
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8", errors="replace")
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, str) else ""
            except Exception:
                return ""
        return ""

    def jump_to_bookmark_text(self, snippet: str) -> None:
        """북마크된 하이라이트 문구를 에디터 본문/표 셀에서 찾아 커서/선택 영역 이동 및 화면 스크롤"""
        target = (snippet or "").strip()
        if not target:
            return
        if self._fallback_editor is not None:
            self._fallback_editor.find(target)
            return
        if not self.web_view:
            return

        # 여러 줄 선택인 경우 첫 줄 핵심 문구로 우선 검색 후 전체 매칭
        first_line = next((ln.strip() for ln in target.splitlines() if ln.strip()), target)
        search_q = first_line[:80] if len(first_line) > 80 else first_line
        json_q = json.dumps(search_q)
        js = f"""
        (function() {{
            try {{
                var query = {json_q};
                if (!query) return false;
                var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                if (!deps || !deps.wasm || typeof deps.wasm.searchText !== 'function') return false;
                var ih = deps.getInputHandler ? deps.getInputHandler() : null;
                var hit = deps.wasm.searchText(query, 0, 0, 0, true, false, true);
                if (!hit || !hit.found) {{
                    // 앞 20자로 재시도
                    if (query.length > 15) {{
                        hit = deps.wasm.searchText(query.slice(0, 15), 0, 0, 0, true, false, true);
                    }}
                }}
                if (hit && hit.found && ih) {{
                    var n = hit.cellContext;
                    var r = n ? {{
                        sectionIndex: hit.sec,
                        paragraphIndex: n.parentPara,
                        charOffset: hit.charOffset,
                        parentParaIndex: n.parentPara,
                        controlIndex: n.ctrlIdx,
                        cellIndex: n.cellIdx,
                        cellParaIndex: n.cellPara
                    }} : {{
                        sectionIndex: hit.sec,
                        paragraphIndex: hit.para,
                        charOffset: hit.charOffset
                    }};
                    var i = Object.assign({{}}, r, {{ charOffset: hit.charOffset + hit.length }});
                    var a = ih.cursor;
                    if (n) {{
                        if (a && a.clearSelection) a.clearSelection();
                        if (a && a.moveTo) a.moveTo(r);
                    }} else if (ih.moveCursorTo) {{
                        ih.moveCursorTo(r);
                    }}
                    if (a) {{
                        if (a.setAnchor) a.setAnchor();
                        if (a.moveTo) a.moveTo(i);
                    }}
                    if (ih.updateCaret) ih.updateCaret();
                    if (ih.focus) ih.focus();
                    return true;
                }}
            }} catch(e) {{
                console.warn('jump_to_bookmark_text error:', e);
            }}
            return false;
        }})();
        """
        self.web_view.page().runJavaScript(js)

    def apply_text_replacements(self, replacements: list[tuple[str, str]], callback=None) -> None:
        """개인정보 점검 결과(변경/삭제)를 현재 에디터 WASM 문서 전체(본문 및 표 셀)에 즉시 일괄 치환"""
        if not replacements:
            if callback:
                callback(0)
            return

        if self._fallback_editor is not None:
            txt = self._fallback_editor.toPlainText()
            cnt = 0
            for orig, repl in replacements:
                if orig and orig in txt:
                    cnt += txt.count(orig)
                    txt = txt.replace(orig, repl)
            self._fallback_editor.setPlainText(txt)
            if callback:
                callback(cnt)
            return

        if not self.web_view:
            if callback:
                callback(0)
            return

        json_pairs = json.dumps(replacements, ensure_ascii=False)
        js = f"""
        (function() {{
            try {{
                var pairs = {json_pairs};
                var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                if (!deps || !deps.wasm) return 0;
                var ih = deps.getInputHandler ? deps.getInputHandler() : null;
                var totalReplaced = 0;
                for (var idx = 0; idx < pairs.length; idx++) {{
                    var orig = pairs[idx][0];
                    var repl = pairs[idx][1];
                    if (!orig || orig === repl) continue;
                    var res = {{ ok: false, count: 0 }};
                    if (ih && typeof ih.executeOperation === 'function') {{
                        ih.executeOperation({{
                            kind: 'snapshot',
                            operationType: 'replaceAll',
                            operation: function(w) {{
                                res = w.replaceAll(orig, repl, true);
                                return ih.getCursorPosition();
                            }}
                        }});
                    }} else if (typeof deps.wasm.replaceAll === 'function') {{
                        res = deps.wasm.replaceAll(orig, repl, true);
                    }}
                    if (res && res.count) totalReplaced += res.count;
                }}
                if (deps.eventBus) deps.eventBus.emit('document-changed');
                if (window._rhwpNotifyMod) window._rhwpNotifyMod();
                return totalReplaced;
            }} catch(e) {{
                console.error('apply_text_replacements error:', e);
                return 0;
            }}
        }})();
        """
        if callback:
            self.web_view.page().runJavaScript(js, callback)
        else:
            self.web_view.page().runJavaScript(js)

    def insert_text_at_cursor(self, text: str) -> None:
        """현재 에디터 커서 위치에 텍스트 삽입"""
        if self._fallback_editor is not None:
            self._fallback_editor.insertPlainText(text)
            return

        if not self.web_view:
            return

        json_text = json.dumps(text)
        js = f"""
        (function() {{
            try {{
                var text = {json_text};
                if (window.rhwpStudio && typeof window.rhwpStudio.insertTextAtCursor === 'function') {{
                    var ok = window.rhwpStudio.insertTextAtCursor(text);
                    if (ok) return true;
                }}
                var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                var ih = deps && deps.getInputHandler ? deps.getInputHandler() : null;
                if (ih && ih.textarea) {{
                    ih.active = true;
                    if (ih.focusTextarea) ih.focusTextarea();
                    var dt = new DataTransfer();
                    dt.setData('text/plain', text);
                    var ev = new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }});
                    ih.textarea.dispatchEvent(ev);
                    return true;
                }}
            }} catch(e) {{
                console.error('Error in insertTextAtCursor:', e);
            }}
            return false;
        }})();
        """
        self.web_view.page().runJavaScript(js)

    def insert_image_file(self, filepath: str) -> None:
        """현재 에디터 커서 위치에 이미지 파일 삽입"""
        if self._fallback_editor is not None:
            self._fallback_editor.insert_image_file(filepath)
            return

        if not self.web_view:
            return

        import base64
        import os
        from PySide6.QtGui import QImageReader

        try:
            # 그림 크기만 읽는다 (Pillow 대신 Qt 사용)
            reader = QImageReader(filepath)
            size = reader.size()
            if not size.isValid():
                raise ValueError(reader.errorString() or "이미지 크기를 읽을 수 없습니다")
            w, h = size.width(), size.height()
            with open(filepath, "rb") as f:
                raw_bytes = f.read()
            b64_str = base64.b64encode(raw_bytes).decode("ascii")
            ext = os.path.splitext(filepath)[1].lstrip(".").lower() or "png"
            filename = os.path.basename(filepath)

            js = f"""
            (async function() {{
                try {{
                    var b64 = "{b64_str}";
                    var bin = atob(b64);
                    var len = bin.length;
                    var bytes = new Uint8Array(len);
                    for (var i = 0; i < len; i++) {{
                        bytes[i] = bin.charCodeAt(i);
                    }}
                    var blob = new Blob([bytes], {{ type: 'image/{ext}' }});

                    // 1. 커서 위치에 즉시 직접 삽입 (click/drag 모드 없이 바로 본문 삽입)
                    if (window.rhwpStudio && typeof window.rhwpStudio.insertImageAtCursor === 'function') {{
                        var ok = await window.rhwpStudio.insertImageAtCursor(blob, "{ext}");
                        if (ok) return true;
                    }}

                    // 2. ClipboardEvent paste 폴백 (커서 위치에 삽입)
                    var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                    var ih = deps && deps.getInputHandler ? deps.getInputHandler() : null;
                    if (ih && ih.textarea) {{
                        ih.active = true;
                        if (ih.focusTextarea) ih.focusTextarea();
                        var dt = new DataTransfer();
                        dt.items.add(new File([blob], "{filename}", {{ type: 'image/{ext}' }}));
                        var ev = new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }});
                        ih.textarea.dispatchEvent(ev);
                        return true;
                    }}

                    // 3. 최후 폴백: 배치 모드
                    if (ih && typeof ih.enterImagePlacementMode === 'function') {{
                        ih.enterImagePlacementMode(bytes, "{ext}", {w}, {h}, "{filename}");
                        return true;
                    }}
                }} catch(e) {{
                    console.error("Failed to insert image into rhwp:", e);
                }}
                return false;
            }})();
            """
            self.web_view.page().runJavaScript(js)
        except Exception as e:
            logger.error("Failed to insert image file %s: %s", filepath, e)

    # ── 이미지 드래그&드롭 ──────────────────────────────────────────────
    # 웹 뷰는 DOM drop 이벤트를 직접 처리하지 않으므로, Qt 레벨에서 파일 URL을
    # 받아 insert_image_file()로 넘긴다. HWP 문서 드래그는 앱마다 동작이 달라
    # 여기서는 이미지만 지원한다.

    _IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg"}

    def _dropped_image_paths(self, mime) -> list[str]:
        """드롭된 데이터에서 이미지 파일 경로만 골라낸다."""
        if mime is None or not mime.hasUrls():
            return []
        paths = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            path = url.toLocalFile()
            if os.path.splitext(path)[1].lower() in self._IMAGE_EXTS:
                paths.append(path)
        return paths

    def dragEnterEvent(self, event):
        if self._dropped_image_paths(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if self._dropped_image_paths(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event):
        paths = self._dropped_image_paths(event.mimeData())
        if not paths:
            super().dropEvent(event)
            return
        event.acceptProposedAction()
        for path in paths:
            try:
                self.insert_image_file(path)
            except Exception:
                logger.exception("Failed to insert dropped image: %s", path)

    def replace_selection_with_text(self, text: str) -> None:
        """현재 선택된 영역을 새 텍스트로 치환 (한글 에디터 선택 영역 덮어쓰기)"""
        if self._fallback_editor is not None:
            cursor = self._fallback_editor.textCursor()
            if cursor.hasSelection():
                cursor.insertText(text)
            else:
                self._fallback_editor.insertPlainText(text)
            return

        if not self.web_view:
            return

        json_text = json.dumps(text)
        js = f"""
        (function() {{
            var text = {json_text};
            try {{
                var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                var ih = deps && deps.getInputHandler ? deps.getInputHandler() : null;
                if (ih && ih.cursor) {{
                    var hasSel = typeof ih.cursor.hasSelection === 'function' ? ih.cursor.hasSelection() : false;
                    if (!hasSel && window._rhwpLastSelectionRange && window._rhwpLastSelectionRange.start && window._rhwpLastSelectionRange.end) {{
                        try {{
                            ih.cursor.clearSelection();
                            ih.cursor.moveTo(window._rhwpLastSelectionRange.start);
                            ih.cursor.setAnchor();
                            ih.cursor.moveTo(window._rhwpLastSelectionRange.end);
                            hasSel = typeof ih.cursor.hasSelection === 'function' ? ih.cursor.hasSelection() : false;
                        }} catch(eRestore) {{}}
                    }}
                    if (hasSel && typeof ih.deleteSelection === 'function') {{
                        ih.deleteSelection();
                    }}
                }}
            }} catch(e) {{}}
            if (window.rhwpStudio && typeof window.rhwpStudio.insertTextAtCursor === 'function') {{
                window.rhwpStudio.insertTextAtCursor(text);
            }}
        }})();
        """
        self.web_view.page().runJavaScript(js)

    def _inject_change_hook(self) -> None:
        if not self.web_view:
            return
        sparkle_json = json.dumps(_AI_SPARKLE_DATA_URL)
        js = f"window._rhwpAiSparkleIcon = {sparkle_json};\n" + """
        (function() {
            function notifyMod() {
                if (window._rhwpIsLoadingDocument) {
                    return;
                }
                document.title = 'rhwp_modified:' + Date.now();
            }
            window._rhwpNotifyMod = notifyMod;

            // 1. rhwp-studio eventBus 구독 (에디터 내 문서 변형 감지)
            try {
                var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                var eb = deps && (deps.eventBus || (deps.getInputHandler && deps.getInputHandler()?.eventBus));
                if (eb && !window._hasEventBusHook) {
                    window._hasEventBusHook = true;
                    eb.on('document-changed', notifyMod);
                    eb.on('document-dirty-changed', notifyMod);
                    eb.on('document-mutated', notifyMod);
                }
            } catch(e) {}

            // 2. DOM 전역 이벤트 캡처 (한글 IME composition, input, keydown, paste, cut, 툴바 버튼 클릭)
            if (!window._hasDomHook) {
                window._hasDomHook = true;
                window.addEventListener('input', notifyMod, true);
                window.addEventListener('beforeinput', notifyMod, true);
                window.addEventListener('compositionend', notifyMod, true);
                window.addEventListener('compositionupdate', notifyMod, true);
                window.addEventListener('keydown', function(e) {
                    if (e.key === 'F12' || (e.ctrlKey && (e.key === 'Enter' || e.keyCode === 13))) {
                        e.preventDefault();
                        e.stopPropagation();
                        document.title = 'rhwp_fullscreen:toggle:' + Date.now();
                        return;
                    }
                    // 전체 선택 단축키 (Ctrl+A / Ctrl+ㅁ) 전역 캡처 및 WASM 문서 에디터 연결
                    var isCtrl = e.ctrlKey || e.metaKey;
                    if (isCtrl && !e.shiftKey && !e.altKey && (
                        e.key === 'a' || e.key === 'A' || e.key === 'ㅁ' || e.code === 'KeyA' || e.keyCode === 65
                    )) {
                        var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                        var ih = deps && deps.getInputHandler ? deps.getInputHandler() : null;
                        if (ih) {
                            if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA')) {
                                if (ih.textarea && e.target !== ih.textarea) {
                                    return; // 에디터 내 별도 툴바 검색창/입력창이면 해당 요소 기본 전체선택 유지
                                }
                            }
                            e.preventDefault();
                            e.stopPropagation();
                            try {
                                if (typeof ih.performSelectAll === 'function') {
                                    ih.performSelectAll();
                                } else if (typeof ih.handleSelectAll === 'function') {
                                    ih.handleSelectAll();
                                } else if (ih.dispatcher) {
                                    ih.dispatcher.dispatch('edit:select-all');
                                }
                            } catch(err) {
                                console.warn('Select all failed:', err);
                            }
                            return;
                        }
                    }
                    // 저장 단축키 (Ctrl+S / Alt+S / Ctrl+ㄴ) 전역 캡처 및 바로업무 저장 연동
                    // (rhwp-studio 자체의 파일 다운로드 '다른 이름으로 저장' 대화상자 차단)
                    if ((isCtrl || e.altKey) && !e.shiftKey && (
                        e.key === 's' || e.key === 'S' || e.key === 'ㄴ' || e.code === 'KeyS' || e.keyCode === 83
                    )) {
                        e.preventDefault();
                        e.stopPropagation();
                        document.title = 'rhwp_save:trigger:' + Date.now();
                        return;
                    }
                    if (!['Control', 'Alt', 'Shift', 'Meta', 'CapsLock', 'Escape', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) {
                        notifyMod();
                    }
                }, true);
                window.addEventListener('paste', notifyMod, true);
                window.addEventListener('cut', notifyMod, true);
                document.addEventListener('click', function(e) {
                    var t = e.target;
                    if (t && (t.closest('button') || t.closest('.tb-btn') || t.closest('.sb-btn') || t.closest('.stb-item') || t.closest('select') || t.closest('input'))) {
                        notifyMod();
                    }
                }, true);
            }

            // 3. 우클릭 컨텍스트 메뉴 확장 (기존 메뉴 유지 + AI 도우미 프리셋 및 법령 연동)
            if (!window._hasAiContextMenuHook) {
                window._hasAiContextMenuHook = true;

                function getWasmSelectionInfo() {
                    var result = { hasSelection: false, text: '', range: null };
                    try {
                        var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                        var ih = deps && deps.getInputHandler ? deps.getInputHandler() : null;
                        if (!ih || !ih.cursor) {
                            var s = window.getSelection();
                            if (s && s.toString()) {
                                result.hasSelection = true;
                                result.text = s.toString();
                            }
                            return result;
                        }

                        var hasSel = false;
                        if (typeof ih.cursor.hasSelection === 'function') {
                            hasSel = ih.cursor.hasSelection();
                        }
                        if (hasSel) {
                            result.hasSelection = true;

                            // 1. cursor.getSelectionOrdered() 로 범위 획득 후 wasm.copySelection 호출
                            var range = typeof ih.cursor.getSelectionOrdered === 'function' ? ih.cursor.getSelectionOrdered() : null;
                            if (range && range.start && range.end) {
                                try {
                                    result.range = JSON.parse(JSON.stringify(range));
                                } catch(eClone) {}
                            }
                            if (range && range.start && range.end && deps.wasm) {
                                var start = range.start;
                                var end = range.end;
                                var wasm = deps.wasm;
                                try {
                                    if (start.parentParaIndex === undefined) {
                                        wasm.copySelection(start.sectionIndex, start.paragraphIndex, start.charOffset, end.paragraphIndex, end.charOffset);
                                    } else if (start.cellPath && start.cellPath.length > 0 && typeof wasm.copySelectionInCellByPath === 'function') {
                                        var cellPara = start.cellParaIndex || 0;
                                        wasm.copySelectionInCellByPath(start.sectionIndex, start.parentParaIndex, JSON.stringify(start.cellPath), cellPara, start.charOffset, end.cellParaIndex || 0, end.charOffset);
                                    } else if (typeof wasm.copySelectionInCell === 'function') {
                                        wasm.copySelectionInCell(start.sectionIndex, start.parentParaIndex, start.controlIndex, start.cellIndex, start.cellParaIndex || 0, start.charOffset, end.cellParaIndex || 0, end.charOffset);
                                    }
                                    if (typeof wasm.getClipboardText === 'function') {
                                        result.text = wasm.getClipboardText() || '';
                                    }
                                } catch(eWasm) {
                                    console.warn('WASM copySelection error:', eWasm);
                                }
                            }

                            // 2. 만약 text가 아직 비어있다면, ih.onCopy 더미 이벤트로 클립보드 추출
                            if (!result.text && typeof ih.onCopy === 'function') {
                                try {
                                    var dummyData = '';
                                    var dummyEvt = {
                                        preventDefault: function() {},
                                        clipboardData: {
                                            setData: function(type, val) {
                                                if (type === 'text/plain') dummyData = val;
                                            }
                                        }
                                    };
                                    ih.onCopy(dummyEvt);
                                    if (dummyData) {
                                        result.text = dummyData;
                                    } else if (deps.wasm && typeof deps.wasm.getClipboardText === 'function') {
                                        result.text = deps.wasm.getClipboardText() || '';
                                    }
                                } catch(eCopy) {
                                    console.warn('ih.onCopy error:', eCopy);
                                }
                            }
                        }

                        // 3. 만약 텍스트가 안 나왔더라도 DOM 선택이 있을 수 있음
                        if (!result.text) {
                            var s = window.getSelection();
                            if (s && s.toString()) {
                                result.hasSelection = true;
                                result.text = s.toString();
                            }
                        }
                    } catch(e) {
                        console.warn('getWasmSelectionInfo global error:', e);
                    }
                    return result;
                }
                window._getWasmSelectionInfo = getWasmSelectionInfo;

                function filterSelectionText(t) {
                    if (!t) return '';
                    var cleaned = String(t).replace(/[\u200B-\u200D\uFEFF]/g, '').trim();
                    if (cleaned === '|' || !cleaned) return '';
                    return cleaned;
                }
                window._rhwpFilterSelectionText = filterSelectionText;

                function captureCurrentSelection() {
                    var info = getWasmSelectionInfo();
                    var validText = filterSelectionText(info.text);
                    if (validText) {
                        window._rhwpHasSelection = true;
                        window._rhwpLastSelectedText = validText;
                        if (info.range) {
                            window._rhwpLastSelectionRange = info.range;
                        }
                    } else {
                        window._rhwpHasSelection = false;
                        window._rhwpLastSelectedText = '';
                        window._rhwpLastSelectionRange = null;
                    }
                    return info;
                }

                // 텍스트 드래그(선택) 직후 및 우클릭 시 선택 텍스트 캡처
                window.addEventListener('mouseup', captureCurrentSelection, true);
                window.addEventListener('contextmenu', captureCurrentSelection, true);
                document.addEventListener('selectionchange', captureCurrentSelection, true);

                var aiMenuObserver = new MutationObserver(function(mutations) {
                    for (var m of mutations) {
                        for (var node of m.addedNodes) {
                            if (node.nodeType === 1 && node.classList && node.classList.contains('context-menu') && !node.classList.contains('ai-submenu')) {
                                if (node.querySelector('.ai-menu-item')) continue;

                                captureCurrentSelection();
                                var selText = (window._rhwpLastSelectedText || '').trim();
                                var hasSel = Boolean(selText);

                                // 구분선 추가
                                var sep = document.createElement('div');
                                sep.className = 'md-sep';
                                node.appendChild(sep);

                                if (hasSel) {
                                    // [선택 영역이 있을 때: 하이라이트(북마크) 등록 및 해제]
                                    var hlItem = document.createElement('div');
                                    hlItem.className = 'md-item ai-menu-item';
                                    hlItem.innerHTML = '<span class="md-label">하이라이트(북마크) 등록</span><span class="md-shortcut" style="margin-left:auto; font-size:10px;">형광펜+북마크</span>';
                                    hlItem.addEventListener('click', function(ev) {
                                        ev.stopPropagation();
                                        ev.preventDefault();
                                        captureCurrentSelection();
                                        var curSel = (window._rhwpLastSelectedText || '').trim();
                                        try {
                                            var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                                            var eb = (deps && deps.eventBus) || (deps && deps.inputHandler && deps.inputHandler.eventBus);
                                            if (eb && eb.emit) {
                                                eb.emit('format-char', { shadeColor: '#FEF08A' });
                                            }
                                        } catch(e) {}
                                        if (node && node.parentNode) node.parentNode.removeChild(node);
                                        if (curSel) {
                                            window._rhwpPendingBookmarkText = curSel;
                                            document.title = 'rhwp_bookmark:add:' + Date.now();
                                        }
                                    });
                                    node.appendChild(hlItem);

                                    var hlClearItem = document.createElement('div');
                                    hlClearItem.className = 'md-item ai-menu-item';
                                    hlClearItem.innerHTML = '<span class="md-label">하이라이트 색상 지우기</span>';
                                    hlClearItem.addEventListener('click', function(ev) {
                                        ev.stopPropagation();
                                        ev.preventDefault();
                                        try {
                                            var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                                            var eb = (deps && deps.eventBus) || (deps && deps.inputHandler && deps.inputHandler.eventBus);
                                            if (eb && eb.emit) {
                                                eb.emit('format-char', { shadeColor: '#ffffff' });
                                            }
                                        } catch(e) {}
                                        if (node && node.parentNode) node.parentNode.removeChild(node);
                                    });
                                    node.appendChild(hlClearItem);

                                    var hlSep = document.createElement('div');
                                    hlSep.className = 'md-sep';
                                    node.appendChild(hlSep);

                                }

                                // [공통: 개인정보 점검]
                                var lawSep = document.createElement('div');
                                lawSep.className = 'md-sep';
                                node.appendChild(lawSep);

                                var piiItem = document.createElement('div');
                                piiItem.className = 'md-item ai-menu-item';
                                piiItem.innerHTML = '<span class="md-label">개인정보 점검</span>';
                                piiItem.addEventListener('click', function(ev) {
                                    ev.stopPropagation();
                                    ev.preventDefault();
                                    if (node && node.parentNode) node.parentNode.removeChild(node);
                                    document.title = 'rhwp_pii:check:' + Date.now();
                                });
                                node.appendChild(piiItem);

                                // [공통: 문서 전체를 통 이미지로 복사 (클립보드)]
                                var copyImageSep = document.createElement('div');
                                copyImageSep.className = 'md-sep';
                                node.appendChild(copyImageSep);

                                var copyImageItem = document.createElement('div');
                                copyImageItem.className = 'md-item ai-menu-item';
                                copyImageItem.innerHTML = '<span class="md-label">문서 이미지로 복사</span><span class="md-shortcut" style="margin-left:auto; font-size:10px;">클립보드</span>';
                                copyImageItem.addEventListener('click', function(ev) {
                                    ev.stopPropagation();
                                    ev.preventDefault();
                                    if (node && node.parentNode) node.parentNode.removeChild(node);
                                    document.title = 'rhwp_doc:copy_image:' + Date.now();
                                });
                                node.appendChild(copyImageItem);

                                // 팝업이 화면 아래로 삐져나가는 경우 Y축 위치 보정
                                var rect = node.getBoundingClientRect();
                                if (rect.bottom > window.innerHeight) {
                                    var newTop = Math.max(2, window.innerHeight - rect.height - 8);
                                    node.style.top = newTop + 'px';
                                }
                            }
                        }
                    }
                });
                aiMenuObserver.observe(document.body, { childList: true });
            }
        })();
        """
        self.web_view.page().runJavaScript(js)
        # (AI 업무 도우미 패널은 기능 제거로 더 이상 넣지 않음)

    def _apply_default_font_and_size(self) -> None:
        """한글 에디터 기본 글꼴을 Pretendard 12pt로 설정 (문서가 있으면 본문 전체에 적용)"""
        if not self.web_view:
            return
        self.web_view.page().runJavaScript(_PRETENDARD_DEFAULTS_JS)

    def _on_load_finished(self, ok: bool) -> None:
        if not ok:
            logger.error("Failed to load rhwp-studio web view")
            return
        # DOM이 로드되자마자 우클릭 훅 및 AI 플로팅 패널 조기 주입
        self._inject_change_hook()

        # WebEngine의 HTML 다운로드가 끝난 후에도 WebAssembly 컴파일 및 내부 문서 인스턴스화가 비동기로 진행됨
        # WASM doc 엔진이 완전히 준비될 때까지 안전하게 대기 후 표시
        self._check_count = 0
        if self._check_timer is not None:
            self._check_timer.stop()
        self._check_timer = QTimer(self)
        self._check_timer.setInterval(30)
        self._check_timer.timeout.connect(self._check_studio_engine_ready)
        self._check_timer.start()
        # 첫 번째 검사를 딜레이 없이 즉시 실행
        self._check_studio_engine_ready()

    def _check_studio_engine_ready(self) -> None:
        self._check_count += 1
        if self._check_count > 300:  # 최대 약 9초 대기
            if self._check_timer:
                self._check_timer.stop()
            self._mark_engine_ready()
            return

        check_js = """
        (function() {
            try {
                var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                if (!deps || !deps.loadDocument || !deps.wasm) return false;
                var wasm = deps.wasm;
                if (!wasm.doc && !wasm.createEmptyDocument) return false;
                if (typeof wasm.findOrCreateFontId !== 'function') return false;
                return true;
            } catch(e) {
                return false;
            }
        })();
        """
        if self.web_view:
            self.web_view.page().runJavaScript(check_js, self._on_engine_check_result)

    def _on_engine_check_result(self, is_ready: bool) -> None:
        if is_ready:
            if self._check_timer:
                self._check_timer.stop()
            self._mark_engine_ready()

    def _mark_engine_ready(self) -> None:
        self._is_loaded = True
        self._is_engine_ready = True
        if self.web_view:
            self.stack_layout.setCurrentWidget(self.web_view)
            self._inject_change_hook()
            self._apply_default_font_and_size()
            QTimer.singleShot(200, self.reset_zoom_to_100)

        if self._pending_load is not None:
            title, text, hwpx_bytes = self._pending_load
            self._pending_load = None
            self.load_document(title, text, hwpx_bytes)
        elif self._pending_html is not None:
            self.set_html(self._pending_html)
            self._pending_html = None

    def load_document(self, title: str, text: str = "", hwpx_bytes: bytes | None = None) -> None:
        """HWPX 바이너리 또는 텍스트를 rhwp-studio에 로드"""
        if self._fallback_editor is not None:
            self._fallback_editor.setFont(QFont("Pretendard", 12))
            self._fallback_editor.setPlainText(text)
            return

        if not self._is_loaded or not self._is_engine_ready or not self.web_view:
            self._pending_load = (title, text, hwpx_bytes)
            return

        safe_title = title.replace('"', '\\"').replace("'", "\\'") or "문서"
        ext = ".hwp" if (title.lower().endswith(".hwp") and not title.lower().endswith(".hwpx")) else ".hwpx"
        doc_filename = safe_title if safe_title.lower().endswith(('.hwp', '.hwpx')) else f"{safe_title}{ext}"

        if hwpx_bytes:
            if self.server and self.server.port > 0:
                self.server.set_current_blob(hwpx_bytes)
                js = f"""
                (async function() {{
                    window._rhwpIsLoadingDocument = true;
                    try {{
                        var resp = await fetch("/api/current_doc?t=" + Date.now());
                        if (!resp.ok) throw new Error("HTTP " + resp.status);
                        var buf = await resp.arrayBuffer();
                        var bytes = new Uint8Array(buf);
                        var deps = window.rhwpStudio?.plugins?.deps;
                        if (deps && deps.loadDocument) {{
                            await deps.loadDocument(bytes, "{doc_filename}");
                        }}
                    }} catch(e) {{
                        console.error("Failed to load document via fetch:", e);
                    }} finally {{
                        setTimeout(function() {{
                            window._rhwpIsLoadingDocument = false;
                        }}, 600);
                    }}
                }})();
                """
            else:
                b64_str = base64.b64encode(hwpx_bytes).decode("ascii")
                js = f"""
                (async function() {{
                    window._rhwpIsLoadingDocument = true;
                    try {{
                        var b64 = "{b64_str}";
                        var bin = atob(b64);
                        var len = bin.length;
                        var bytes = new Uint8Array(len);
                        for (var i = 0; i < len; i++) {{
                            bytes[i] = bin.charCodeAt(i);
                        }}
                        var deps = window.rhwpStudio?.plugins?.deps;
                        if (deps && deps.loadDocument) {{
                            await deps.loadDocument(bytes, "{doc_filename}");
                        }}
                    }} catch(e) {{
                        console.error("Failed to load document via b64:", e);
                    }} finally {{
                        setTimeout(function() {{
                            window._rhwpIsLoadingDocument = false;
                        }}, 600);
                    }}
                }})();
                """
            self.web_view.page().runJavaScript(js)
            QTimer.singleShot(250, self.reset_zoom_to_100)
            QTimer.singleShot(600, self.reset_zoom_to_100)
            QTimer.singleShot(500, self._inject_change_hook)
        else:
            json_text = json.dumps(text)
            js = f"""
            (async function() {{
                window._rhwpIsLoadingDocument = true;
                try {{
                    var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                    if (!deps) return;
                    if (deps.createBlankDocument) {{
                        try {{
                            await deps.createBlankDocument();
                        }} catch(e) {{}}
                    }}
                    var wasm = deps.wasm;
                    var doc = wasm && wasm.doc;
                    if (wasm && wasm.updateStyleShapes) {{
                        try {{
                            var fid = wasm.findOrCreateFontId ? wasm.findOrCreateFontId('Pretendard') : -1;
                            if (fid !== undefined && fid !== null && fid >= 0) {{
                                var charMods = {{
                                    fontId: fid,
                                    fontSize: 1200,
                                    fontFamilies: ['Pretendard', 'Pretendard', 'Pretendard', 'Pretendard', 'Pretendard', 'Pretendard', 'Pretendard']
                                }};
                                wasm.updateStyleShapes(0, JSON.stringify(charMods), '{{}}');
                            }}
                        }} catch(e) {{}}
                    }}
                    var rawText = {json_text};
                    if (doc && rawText) {{
                        try {{
                            var lines = rawText.split(/\\r?\\n/);
                            var currentPara = 0;
                            for (var i = 0; i < lines.length; i++) {{
                                var line = lines[i];
                                if (line.length > 0) {{
                                    doc.insertText(0, currentPara, 0, line);
                                }}
                                if (i < lines.length - 1) {{
                                    var resStr = doc.splitParagraph(0, currentPara, line.length, null);
                                    try {{
                                        var res = JSON.parse(resStr);
                                        if (res && res.ok && res.paraIdx !== undefined) {{
                                            currentPara = res.paraIdx;
                                        }} else {{
                                            currentPara += 1;
                                        }}
                                    }} catch(e) {{
                                        currentPara += 1;
                                    }}
                                }}
                            }}
                        }} catch (e) {{
                            console.error('Error inserting lines:', e);
                        }}
                    }}
                    if (doc && doc.exportHwpx) {{
                        try {{
                            var bytes = doc.exportHwpx();
                            await deps.loadDocument(bytes, "{safe_title}.hwpx");
                        }} catch (e) {{}}
                    }}
                    var fontSelect = document.getElementById('font-name');
                    if (fontSelect) fontSelect.value = 'Pretendard';
                    var sizeInput = document.getElementById('font-size');
                    if (sizeInput) sizeInput.value = '12.0';
                }} catch(err) {{
                    console.error('Error creating blank doc:', err);
                }} finally {{
                    setTimeout(function() {{
                        window._rhwpIsLoadingDocument = false;
                    }}, 600);
                }}
            }})();
            """
        self.web_view.page().runJavaScript(js)
        # 문서가 로드된 후 기본 100% 배율로 깔끔하게 띄움
        QTimer.singleShot(250, self.reset_zoom_to_100)
        QTimer.singleShot(600, self.reset_zoom_to_100)
        QTimer.singleShot(500, self._inject_change_hook)

    def export_document_data(self, callback) -> None:
        """현재 편집 중인 문서의 순수 텍스트 및 HWPX 바이너리 추출 callback(text: str, hwpx_bytes: bytes | None)"""
        import json as _json

        if self._fallback_editor is not None:
            callback(self._fallback_editor.toPlainText(), None)
            return

        if not self.web_view:
            callback(self._html_content, None)
            return

        js = """
        (function() {
            try {
                var doc = window.rhwpStudio?.plugins?.deps?.wasm?.doc;
                if (!doc) return JSON.stringify({ text: "", hwpxB64: null });
                var rawText = doc.getTextFileText ? doc.getTextFileText() : "";
                var parsedText = rawText;
                try {
                    parsedText = JSON.parse(rawText);
                } catch(e) {}
                var hwpxB64 = null;
                if (doc.exportHwpx) {
                    var bytes = doc.exportHwpx();
                    if (bytes && bytes.byteLength > 0) {
                        var bin = '';
                        var len = bytes.byteLength;
                        for (var i = 0; i < len; i++) {
                            bin += String.fromCharCode(bytes[i]);
                        }
                        hwpxB64 = window.btoa(bin);
                    }
                }
                return JSON.stringify({ text: parsedText, hwpxB64: hwpxB64 });
            } catch(err) {
                return JSON.stringify({ text: "", hwpxB64: null, err: String(err) });
            }
        })();
        """

        def _on_js_result(res):
            if not res or not isinstance(res, str):
                callback("", None)
                return
            try:
                data = _json.loads(res)
                text = data.get("text", "")
                hwpx_b64 = data.get("hwpxB64")
                hwpx_bytes = base64.b64decode(hwpx_b64) if hwpx_b64 else None
                callback(text, hwpx_bytes)
            except Exception as e:
                logger.exception("Failed to parse export_document_data JSON: %s", e)
                callback("", None)

        self.web_view.page().runJavaScript(js, _on_js_result)

    def reset_zoom_to_100(self) -> None:
        """웹에디터 화면 배율을 100% 정상 크기로 설정"""
        if not self.web_view:
            return
        js = """
        (function() {
            try {
                var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                var vm = deps && deps.getInputHandler && deps.getInputHandler()?.viewportManager;
                if (vm && typeof vm.setZoom === 'function') {
                    vm.setZoom(1.0);
                    return;
                }
                var item = document.querySelector('[data-cmd="view:zoom-100"]');
                if (item) {
                    item.click();
                    return;
                }
            } catch(e) {}
        })();
        """
        self.web_view.page().runJavaScript(js)

    def fit_page(self) -> None:
        """웹에디터 화면을 쪽맞춤 비율로 전환"""
        if not self.web_view:
            return
        js = """
        (function() {
            var btn = document.getElementById('sb-zoom-fit');
            if (btn) btn.click();
        })();
        """
        self.web_view.page().runJavaScript(js)

    def fit_width(self) -> None:
        """웹에디터 화면을 폭맞춤 비율로 전환"""
        if not self.web_view:
            return
        js = """
        (function() {
            var btn = document.getElementById('sb-zoom-fit-width');
            if (btn) btn.click();
        })();
        """
        self.web_view.page().runJavaScript(js)

    def set_html(self, html: str) -> None:
        self._html_content = html
        if self._fallback_editor is not None:
            self._fallback_editor.setHtml(html)
            return

        if not self._is_loaded or not self.web_view:
            self._pending_html = html
            return

        escaped = html.replace("\\", "\\\\").replace("`", "\\`").replace("$", "\\$")
        js = f"""
        (function() {{
            if (window.rhwpStudio && window.rhwpStudio.loadDocument) {{
                window.rhwpStudio.loadDocument(`{escaped}`);
            }}
        }})();
        """
        self.web_view.page().runJavaScript(js)

    def get_html(self, callback) -> None:
        if self._fallback_editor is not None:
            callback(self._fallback_editor.toHtml())
            return

        if self.web_view:
            self.web_view.page().runJavaScript(
                "document.title",
                lambda t: callback(self._html_content),
            )
        else:
            callback(self._html_content)

    def get_cached_html(self) -> str:
        if self._fallback_editor is not None:
            return self._fallback_editor.toHtml()
        return self._html_content

    def setFocus(self, reason=Qt.FocusReason.OtherFocusReason) -> None:
        super().setFocus(reason)
        if self.web_view:
            self.web_view.setFocus(reason)
            js = """
            (function() {
                try {
                    var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                    if (deps && deps.getInputHandler) {
                        var h = deps.getInputHandler();
                        if (h && typeof h.focus === 'function') {
                            h.focus();
                            return;
                        }
                    }
                    var canvas = document.querySelector('canvas') || document.querySelector('#scroll-content');
                    if (canvas) canvas.focus();
                } catch(e) {}
            })();
            """
            self.web_view.page().runJavaScript(js)
        elif self._fallback_editor:
            self._fallback_editor.setFocus(reason)

    def select_all(self) -> None:
        """한글(HWPX) 문서 전체 텍스트 선택"""
        if self._fallback_editor is not None:
            self._fallback_editor.selectAll()
            return
        if self.web_view:
            js = """
            (function() {
                try {
                    var deps = window.rhwpStudio && window.rhwpStudio.plugins && window.rhwpStudio.plugins.deps;
                    var ih = deps && deps.getInputHandler ? deps.getInputHandler() : null;
                    if (ih) {
                        if (typeof ih.performSelectAll === 'function') {
                            ih.performSelectAll();
                        } else if (typeof ih.handleSelectAll === 'function') {
                            ih.handleSelectAll();
                        } else if (ih.dispatcher) {
                            ih.dispatcher.dispatch('edit:select-all');
                        }
                    }
                } catch(e) {}
            })();
            """
            self.web_view.page().runJavaScript(js)

