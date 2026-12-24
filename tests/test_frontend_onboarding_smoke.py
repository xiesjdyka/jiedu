"""Small onboarding DOM and archive progress card smoke checks.

Aligned with the non-blocking onboarding shell (no blocking #firstRunGuide modal;
direct entry via #brandSequence / #homeOnboarding / #updateNotice) and the retained
archiveProgressLine / archiveProgressCard helpers in static/app.js.
"""
from __future__ import annotations

import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / "review"


def _read_static() -> tuple[str, str]:
    html = (ROOT / "static/index.html").read_text(encoding="utf-8")
    app = (ROOT / "static/app.js").read_text(encoding="utf-8")
    return html, app


def _extract_js_function(source: str, name: str) -> str:
    marker = f"function {name}("
    start = source.index(marker)
    brace_start = source.index("{", start)
    depth = 0
    in_single = False
    in_double = False
    template_expr_depths: list[int] = []
    in_template = False
    escaped = False
    index = brace_start
    length = len(source)
    while index < length:
        ch = source[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if ch == "\\" and (in_single or in_double or in_template):
            escaped = True
            index += 1
            continue
        if in_template:
            if ch == "`":
                in_template = False
            elif ch == "$" and index + 1 < length and source[index + 1] == "{":
                template_expr_depths.append(depth)
                depth += 1
                in_template = False
                index += 2
                continue
            index += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            index += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            index += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "`":
            in_template = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if template_expr_depths and depth == template_expr_depths[-1]:
                template_expr_depths.pop()
                in_template = True
            elif depth == 0:
                return source[start:index + 1]
        index += 1
    raise ValueError(f"Unclosed JavaScript function: {name}")


def _progress_script(app: str) -> str:
    return _extract_js_function(app, "archiveProgressLine") + "\n" + _extract_js_function(app, "archiveProgressCard")


class FrontendOnboardingStaticTests(unittest.TestCase):
    def test_non_blocking_onboarding_dom_and_progress_helpers_present(self):
        html, app = _read_static()
        self.assertNotIn('id="firstRunGuide"', html)
        for dom_id in ("brandSequence", "openAboutJiedu", "openJieduGuide", "homeOnboarding", "updateNotice"):
            self.assertIn(f'id="{dom_id}"', html)
        progress = _progress_script(app)
        self.assertIn("function archiveProgressLine(", progress)
        self.assertIn("function archiveProgressCard(", progress)
        self.assertIn('aria-label="历史检查进度，总量待确定"', progress)


def _make_fixture_handler(html_body: bytes, css_body: bytes):
    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/static/style.css":
                body = css_body
                content_type = "text/css"
            else:
                body = html_body
                content_type = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    return Fixture


def initialize(page, progress_script: str):
    page.evaluate(
        """([progress]) => {
          window.$ = s => document.querySelector(s);
          window.esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
          window.formatTime = s => String(s || '');
          window.compactText = (s, n) => String(s || '').slice(0, n || 100);
          window.showToast = s => { const el = document.querySelector('#toast'); if (el) el.textContent = s; };
          eval(progress);
          window.progressCard = archiveProgressCard;
        }""",
        [progress_script],
    )


def main():
    from playwright.sync_api import sync_playwright

    html, app = _read_static()
    assert 'id="firstRunGuide"' not in html
    for dom_id in ("brandSequence", "openAboutJiedu", "openJieduGuide", "homeOnboarding", "updateNotice"):
        assert f'id="{dom_id}"' in html, f"missing #{dom_id}"
    progress = _progress_script(app)
    css = (ROOT / "static/style.css").read_bytes()
    shell_html = (
        "<!doctype html><link rel='stylesheet' href='/static/style.css'>"
        "<body><div id='brandSequence' class='brand-sequence done'></div>"
        "<main id='appMain'></main><div id='toast'></div></body>"
    ).encode("utf-8")

    REVIEW.mkdir(exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_fixture_handler(shell_html, css))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/"
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_context().new_page()
            page.goto(url)
            initialize(page, progress)
            page.evaluate(
                """() => {
                  document.querySelector('#appMain').innerHTML =
                    `<section id="archiveProgress" class="archive-progress-overview">`
                    + `<div class="archive-progress-title"><div><h2>自动归档进度</h2><p>合成数据 · 历史补齐与新消息监听分别计算</p></div></div>`
                    + `<div class="archive-progress-grid">`
                    + `${progressCard('ChatGPT 工作（Codex）',{detected:true,readable:true,history:{status:'running',by_source:[{source:'jsonl',unit:'files',checked:3,known_total:6,archived:14,failed_missing:1,excluded:0},{source:'sqlite',unit:'records',checked:8,known_total:null,archived:6,failed_missing:0,excluded:2}]},live:{status:'watching',saved_messages:4}})}`
                    + `${progressCard('Hermes',{detected:true,readable:true,history:{status:'running',unit:'records',checked:9,known_total:12,archived:7,failed_missing:1,excluded:1},live:{status:'watching',saved_messages:2}})}`
                    + `</div></section>`;
                }"""
            )
            known = page.evaluate("progressCard('Codex',{detected:true,readable:true,history:{checked:4,known_total:8,archived:3,failed_missing:1,excluded:0},live:{status:'watching'}})")
            unknown = page.evaluate("progressCard('Hermes',{detected:true,readable:true,history:{checked:4,known_total:null,archived:3,failed_missing:1,excluded:0},live:{status:'watching'}})")
            assert "50%" in known and 'max="8"' in known
            assert "50%" not in unknown and 'aria-label="历史检查进度，总量待确定"' in unknown
            mixed = page.evaluate("progressCard('Codex',{detected:true,readable:true,history:{by_source:[{source:'jsonl',unit:'files',checked:2,known_total:4,archived:11},{source:'sqlite',unit:'records',checked:3,known_total:null,archived:2}]},live:{status:'watching'}})")
            assert "份来源文件" in mixed and "条消息" in mixed and "条来源记录" in mixed
            browser.close()
    finally:
        server.shutdown()
    print("frontend onboarding/progress smoke: OK")


if __name__ == "__main__":
    main()
