#!/usr/bin/env python3
"""
scribd2pdf.py - reconstroi um documento do Scribd em PDF.

Uso:
    python3 scribd2pdf.py <url-ou-html-salvo> [-o saida.pdf]

Exemplos:
    python3 scribd2pdf.py "https://www.scribd.com/document/622268766/..."
    python3 scribd2pdf.py "pagina-salva.html"
    python3 scribd2pdf.py "https://www.scribd.com/document/123/abc" -o "meu.pdf"

Como funciona:
  1. Abre a pagina em um Chromium controlado pelo Playwright.
  2. Rola o visualizador para carregar todas as paginas (JSONP), imagens e fontes.
  3. Remonta um HTML limpo (texto vetorial + imagens) com as fontes originais.
  4. Exporta esse HTML para PDF usando o proprio motor de impressao do Chrome.

Requisitos:
    pip install playwright
    # caso o navegador do Playwright nao esteja instalado:
    python3 -m playwright install chromium

Para um HTML salvo localmente, o script tenta ler a URL canonica (og:url) do
arquivo e reabrir o documento ao vivo. Se nao houver URL, tenta remontar a
partir do proprio DOM salvo.
"""

from __future__ import annotations

import argparse
import html as htmlmod
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urljoin

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit(
        "Playwright nao encontrado.\n"
        "Instale com:\n"
        "  python3 -m pip install --user playwright\n"
        "  python3 -m playwright install chromium"
    )


PAGE_RE = re.compile(r"/pages/(\d+)-([0-9a-f]+)\.jsonp")
IMG_RE = re.compile(r"/images/(\d+)-([0-9a-f]+)\.(jpg|jpeg|png|webp)", re.I)
FONT_RE = re.compile(r"/fonts/(\d{4})\.woff2")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FONT_PATCH = r"""
(() => {
  window.__scribd2pdf_fonts = [];
  try {
    const OF = window.FontFace;
    if (!OF) return;
    window.FontFace = new Proxy(OF, {
      construct(target, args) {
        try {
          const family = String(args[0]);
          const src = typeof args[1] === 'string' ? args[1] : '';
          window.__scribd2pdf_fonts.push({ family, source: src });
        } catch (e) {}
        return new target(...args);
      }
    });
  } catch (e) {}
})();
"""


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    print(msg, flush=True)


def die(msg: str, code: int = 1):
    print(msg, file=sys.stderr, flush=True)
    raise SystemExit(code)


def find_chrome(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit

    env = os.environ.get("SCRIBD2PDF_CHROME")
    if env and os.path.exists(env):
        return env

    candidates: list[str] = []

    # Playwright cache (Linux / macOS)
    home = Path.home()
    for base in (
        home / ".cache" / "ms-playwright",
        home / "Library" / "Caches" / "ms-playwright",
        Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright",
    ):
        if not base.exists():
            continue
        candidates += [str(p) for p in base.glob("chromium-*/chrome-linux*/chrome")]
        candidates += [str(p) for p in base.glob("chromium-*/chrome-win*/chrome.exe")]
        candidates += [str(p) for p in base.glob("chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium")]
        candidates += [str(p) for p in base.glob("chromium_headless_shell-*/chrome-linux*/headless_shell")]

    # Sistema
    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
        "msedge",
    ):
        p = shutil.which(name)
        if p:
            candidates.append(p)

    candidates += [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]

    existing = [c for c in candidates if c and os.path.exists(c)]
    if not existing:
        return None
    # Prefer full chromium over headless_shell
    existing.sort(key=lambda p: ("headless_shell" in p, p))
    return existing[-1]


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name[:150] or "documento")


def read_meta_tag(text: str, prop: str) -> str | None:
    for m in re.finditer(r"<meta\b[^>]*>", text, re.I):
        tag = m.group(0)
        if re.search(r'property\s*=\s*["\']' + re.escape(prop) + r'["\']', tag, re.I) or \
           re.search(r'name\s*=\s*["\']' + re.escape(prop) + r'["\']', tag, re.I):
            cm = re.search(r'content\s*=\s*["\']([^"\']*)["\']', tag, re.I)
            if cm:
                return htmlmod.unescape(cm.group(1)).strip()
    return None


def read_canonical(text: str) -> str | None:
    m = re.search(r'<link\b[^>]*rel\s*=\s*["\']canonical["\'][^>]*>', text, re.I)
    if not m:
        m = re.search(r'<link\b[^>]*href\s*=\s*["\']([^"\']+)["\'][^>]*rel\s*=\s*["\']canonical["\'][^>]*>', text, re.I)
        if m:
            return urljoin("https://www.scribd.com/", htmlmod.unescape(m.group(1)))
    if m:
        cm = re.search(r'href\s*=\s*["\']([^"\']+)["\']', m.group(0), re.I)
        if cm:
            return urljoin("https://www.scribd.com/", htmlmod.unescape(cm.group(1)))
    return None


def parse_jsonp(body: bytes) -> str | None:
    text = body.decode("utf-8", "replace")
    m = re.search(r"callback\s*\(\s*(\[.*\])\s*\)\s*;?\s*$", text, re.S)
    if not m:
        # fallback: first [ ... last ]
        i, j = text.find("["), text.rfind("]")
        if i == -1 or j == -1 or j <= i:
            return None
        raw = text[i:j + 1]
    else:
        raw = m.group(1)
    try:
        arr = json.loads(raw)
    except Exception:
        return None
    if not isinstance(arr, list):
        return None
    return "".join(x for x in arr if isinstance(x, str))


def parse_hypernova(text: str) -> dict:
    """Extrai o JSON *server-side* (wordDocument) da pagina do Scribd."""
    for m in re.finditer(r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>', text, re.S | re.I):
        raw = m.group(1).strip()
        if raw.startswith("<!--"):
            raw = raw[4:]
        if '"wordDocument"' not in raw:
            continue
        try:
            data, _ = json.JSONDecoder().raw_decode(raw)
        except Exception:
            continue
        wd = data.get("wordDocument") or {}
        return {
            "title": wd.get("title") or wd.get("short_title") or "",
            "page_count": wd.get("page_count") or wd.get("pageCount") or 0,
            "format_id": wd.get("format_id") or "",
            "raw": data,
        }
    return {}


def get_attr(tag: str, name: str) -> str | None:
    m = re.search(r'\b' + re.escape(name) + r'\s*=\s*["\']([^"\']*)["\']', tag, re.I)
    return htmlmod.unescape(m.group(1)) if m else None


def set_img_src(tag: str, local: str) -> str:
    tag = re.sub(r'\s+orig\s*=\s*["\'][^"\']*["\']', "", tag, flags=re.I)
    if re.search(r'\bsrc\s*=\s*["\'][^"\']*["\']', tag, flags=re.I):
        return re.sub(r'\bsrc\s*=\s*["\'][^"\']*["\']',
                      f'src="{local}"', tag, count=1, flags=re.I)
    return tag.replace("<img", f'<img src="{local}"', 1)


def detect_ext(body: bytes) -> str:
    if len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "webp"
    if body[:2] == b"\xff\xd8":
        return "jpg"
    if body[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if body[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return "jpg"


# --------------------------------------------------------------------------
# Captura
# --------------------------------------------------------------------------

class Capture:
    def __init__(self):
        self.pages: dict[int, str] = {}
        self.page_urls: dict[int, str] = {}
        self.images: dict[str, tuple[bytes, str, str]] = {}
        self.fonts: dict[str, bytes] = {}
        self.font_faces: list[dict] = []

    def handle_response(self, resp) -> None:
        try:
            url = resp.url
        except Exception:
            return

        try:
            if ".jsonp" in url:
                m = PAGE_RE.search(url)
                if m and resp.ok:
                    body = resp.body()
                    page_html = parse_jsonp(body)
                    if page_html:
                        n = int(m.group(1))
                        self.pages[n] = page_html
                        self.page_urls[n] = url
                return

            if "/images/" in url:
                m = IMG_RE.search(url)
                if m and resp.ok:
                    body = resp.body()
                    key = f"{int(m.group(1))}-{m.group(2)}"
                    self.images[key] = (body, detect_ext(body), url)
                return

            if "/fonts/" in url and url.split("?")[0].endswith(".woff2"):
                fn = url.split("?")[0].rsplit("/", 1)[-1]
                if re.fullmatch(r"\d{4}\.woff2", fn) and resp.ok:
                    self.fonts[fn] = resp.body()
        except Exception:
            return


# --------------------------------------------------------------------------
# Montagem
# --------------------------------------------------------------------------

def scroll_step(page) -> dict:
    """Rola o visualizador em ~1 tela. Retorna {moved, at_bottom}."""
    try:
        return page.evaluate(
            """() => {
                const sels = ['.document_scroller', '[class*="document_scroller"]',
                              '.document_container', '[class*="document_container"]'];
                let sc = null;
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.scrollHeight > el.clientHeight + 20) { sc = el; break; }
                }
                if (!sc) sc = document.scrollingElement || document.documentElement;
                const before = sc.scrollTop;
                const delta = Math.max(sc.clientHeight * 1.25, 1100);
                sc.scrollTop = Math.min(sc.scrollHeight, sc.scrollTop + delta);
                const after = sc.scrollTop;
                return {
                    moved: after > before + 1,
                    at_bottom: after + sc.clientHeight >= sc.scrollHeight - 8
                };
            }"""
        )
    except Exception:
        return {"moved": False, "at_bottom": False}


def scroll_until_loaded(page, capture: Capture, page_count: int, timeout: float) -> None:
    max_iter = min(1600, max(120, (page_count or 20) * 8 + 60))
    deadline = time.time() + timeout
    bottom_count = 0

    for _ in range(max_iter):
        if time.time() > deadline:
            break
        state = scroll_step(page)
        try:
            page.mouse.wheel(0, 1600)
        except Exception:
            pass
        page.wait_for_timeout(480)

        if state.get("at_bottom"):
            bottom_count += 1
        else:
            bottom_count = 0

        count = len(capture.pages)
        if page_count and count >= page_count and bottom_count >= 3:
            break
        if not page_count and bottom_count >= 8:
            break

    # Passe final: visita cada pagina para disparar imagens/fontes lazy
    try:
        n_dom = page.evaluate("document.querySelectorAll('.newpage').length")
        step = max(1, n_dom // 80)  # limita o custo em documentos enormes
        for i in range(0, n_dom, step):
            page.evaluate(
                "(i) => document.querySelectorAll('.newpage')[i].scrollIntoView({block:'center'})",
                i,
            )
            page.wait_for_timeout(120)
    except Exception:
        pass

    page.wait_for_timeout(2000)
    try:
        page.evaluate("document.fonts.ready")
    except Exception:
        pass
    try:
        page.evaluate(
            """() => Promise.all([...document.images].map(img =>
                img.complete ? 0 : new Promise(r => { img.onload = r; img.onerror = r; })
            ))"""
        )
    except Exception:
        pass
    page.wait_for_timeout(1200)


def collect_dom_pages(page) -> dict[int, str]:
    try:
        return page.evaluate(
            """() => {
                const out = {};
                for (const np of document.querySelectorAll('.newpage')) {
                    const m = (np.id || '').match(/page(\\d+)/);
                    const n = m ? parseInt(m[1], 10) : null;
                    if (!n) continue;
                    const clone = np.cloneNode(true);
                    clone.style.transform = 'none';
                    clone.style.transformOrigin = 'initial';
                    clone.querySelectorAll('img').forEach(img => {
                        const orig = img.getAttribute('orig');
                        if (orig && /\\/images\\//.test(orig)) {
                            img.setAttribute('src', orig);
                        } else if (!img.getAttribute('src') && orig) {
                            img.setAttribute('src', orig);
                        }
                        img.removeAttribute('orig');
                        img.style.display = 'block';
                    });
                    out[n] = clone.outerHTML;
                }
                return out;
            }"""
        )
    except Exception:
        return {}


def get_page_dims(pages: list[str]) -> tuple[int, int]:
    for html_text in pages:
        m = re.search(r"width\s*:\s*(\d+)px\s*;\s*height\s*:\s*(\d+)px", html_text, re.I)
        if m:
            return int(m.group(1)), int(m.group(2))
    return 902, 1274


def build_css(w: int, h: int, family_files: dict[str, str]) -> str:
    faces = []
    rules = []
    for family, fn in family_files.items():
        faces.append(
            f"@font-face {{ font-family: {family}; "
            f"src: url('fonts/{fn}') format('woff2'); "
            f"font-weight: normal; font-style: normal; }}"
        )
        rules.append(
            f"div.{family} span {{ font-family: {family}, Arial, Helvetica, sans-serif; "
            f"font-weight: normal; font-style: normal; }}"
        )

    return "\n".join(faces + rules) + f"""
@page {{ size: {w / 96:.6f}in {h / 96:.6f}in; margin: 0; }}
html, body {{ margin: 0; padding: 0; background: #fff; }}
.page {{
  width: {w}px; height: {h}px; position: relative; overflow: hidden;
  background: #fff; page-break-after: always; break-after: page;
}}
.page:last-child {{ page-break-after: auto; break-after: auto; }}
.newpage {{ white-space: nowrap; position: relative; top: 0; left: 0;
           text-rendering: auto; color: #000; }}
.text_layer {{ width: 0; height: 0; position: absolute; top: 0; left: 0; zoom: 0.2; }}
.text_layer div, .text_layer span {{ white-space: nowrap; padding: 0; margin: 0;
                                     border: none; line-height: 1; }}
.text_layer span {{ height: 1px; }}
.text_layer span.a, .text_layer span.g {{ position: absolute; border: none; left: 0; }}
.text_layer, .text_layer * {{ color: #000 !important; text-shadow: none !important; }}
.absimg {{ position: absolute; pointer-events: none; border: none; left: 0; }}
"""


# --------------------------------------------------------------------------
# Principal
# --------------------------------------------------------------------------

def run(args) -> int:
    target = args.target

    # Decide a URL efetiva
    local_file: Path | None = None
    saved_text = ""
    if re.match(r"^https?://", target, re.I):
        url = target
    else:
        local_file = Path(target).expanduser().resolve()
        if not local_file.exists():
            die(f"Arquivo nao encontrado: {local_file}")
        saved_text = local_file.read_text(encoding="utf-8", errors="replace")
        og = read_meta_tag(saved_text, "og:url") or read_canonical(saved_text)
        if not og:
            # fallback: o JSON server-side costuma guardar a URL do documento
            try:
                meta0 = parse_hypernova(saved_text)
                wd0 = (meta0.get("raw") or {}).get("wordDocument") or {}
                cand = wd0.get("url") or ""
                if "scribd.com/" in cand:
                    og = cand
            except Exception:
                pass
        if og and "scribd.com/" in og:
            url = og
            log(f"[i] HTML salvo contem a URL do documento, usando: {url}")
        else:
            url = local_file.as_uri()
            log("[i] Sem URL do documento; tentando remontar a partir do HTML local.")

    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else \
        Path(tempfile.mkdtemp(prefix="scribd2pdf-"))
    build_dir = workdir / "build"
    (build_dir / "images").mkdir(parents=True, exist_ok=True)
    (build_dir / "fonts").mkdir(parents=True, exist_ok=True)

    capture = Capture()
    browser = None

    try:
        with sync_playwright() as p:
            chrome = find_chrome(args.chrome)
            launch_kwargs = dict(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            try:
                browser = p.chromium.launch(**launch_kwargs)
            except Exception:
                if not chrome:
                    die(
                        "Nao foi possivel iniciar o Chromium.\n"
                        "Instale o navegador do Playwright:\n"
                        "  python3 -m playwright install chromium\n"
                        "ou passe o caminho do Chrome com --chrome."
                    )
                log(f"[i] Navegador padrao indisponivel, usando: {chrome}")
                try:
                    browser = p.chromium.launch(executable_path=chrome, **launch_kwargs)
                except Exception as exc2:
                    die(f"Nao foi possivel iniciar o Chromium:\n{exc2}")

            context = browser.new_context(
                viewport={"width": 1400, "height": 1000},
                user_agent=USER_AGENT,
                device_scale_factor=1,
            )
            page = context.new_page()
            page.add_init_script(FONT_PATCH)
            page.on("response", capture.handle_response)

            log(f"[+] Abrindo: {url}")
            wait_until = "commit" if url.startswith("file:") else "domcontentloaded"
            try:
                page.goto(url, wait_until=wait_until, timeout=args.timeout * 1000)
            except Exception as exc:
                log(f"[!] Aviso ao carregar a pagina: {exc}")
            page.wait_for_timeout(3000 if url.startswith("file:") else 5000)

            # Metadados
            meta = {}
            try:
                raw_json = page.evaluate(
                    """() => {
                        for (const s of document.querySelectorAll('script[type="application/json"]')) {
                            let t = s.textContent || '';
                            if (t.trim().startsWith('<!--')) t = t.trim().slice(4);
                            if (t.includes('"wordDocument"')) return t;
                        }
                        return '';
                    }"""
                )
                if raw_json:
                    raw_json = raw_json.strip()
                    if raw_json.startswith("{"):
                        try:
                            data, _ = json.JSONDecoder().raw_decode(raw_json)
                            wd = data.get("wordDocument") or {}
                            meta = {
                                "title": wd.get("title") or wd.get("short_title") or "",
                                "page_count": wd.get("page_count") or wd.get("pageCount") or 0,
                                "format_id": wd.get("format_id") or "",
                                "raw": data,
                            }
                        except Exception:
                            pass
                    else:
                        meta = parse_hypernova(raw_json)
            except Exception:
                pass

            if not meta and saved_text:
                meta = parse_hypernova(saved_text)

            page_count = int(meta.get("page_count") or 0)
            log(f"[i] Documento: {meta.get('title') or '(sem titulo)'} | paginas: {page_count or '?'}")

            # Rolagem para carregar tudo
            log("[+] Carregando paginas...")
            scroll_timeout = min(args.timeout, 30.0) if url.startswith("file:") else args.timeout
            scroll_until_loaded(page, capture, page_count, scroll_timeout)
            page.wait_for_timeout(1000)

            # Paginas do DOM (fallback / HTML local)
            dom_pages = collect_dom_pages(page)

            if not page_count:
                page_count = max(len(capture.pages), len(dom_pages))
            if page_count <= 0:
                die("Nao foi possivel encontrar paginas do documento.\n"
                    "Verifique se a URL e um documento do Scribd acessivel.")

            log(f"[i] Capturadas: {len(capture.pages)} via JSONP, "
                f"{len(dom_pages)} via DOM, {len(capture.images)} imagens, "
                f"{len(capture.fonts)} fontes")
            if not capture.fonts:
                log("[!] Nenhuma fonte capturada; o texto pode nao sair com a aparencia original.")

            # Mapeamento de fontes (family -> arquivo)
            family_files: dict[str, str] = {}
            for fn in capture.fonts:
                m = re.fullmatch(r"(\d{4})\.woff2", fn)
                if m:
                    family_files[f"ff{int(m.group(1))}"] = fn

            try:
                faces = page.evaluate("window.__scribd2pdf_fonts || []")
                for f in faces:
                    fam = str(f.get("family") or "")
                    src = str(f.get("source") or "")
                    m = re.search(r"/fonts/(\d{4})\.woff2", src)
                    if fam and m and (m.group(1) + ".woff2") in capture.fonts:
                        family_files[fam] = m.group(1) + ".woff2"
            except Exception:
                pass

            # Escolhe a fonte das paginas
            have_jsonp = all(n in capture.pages for n in range(1, page_count + 1))
            have_dom = all(n in dom_pages for n in range(1, page_count + 1))

            if have_jsonp:
                source = "jsonp"
                pages = [capture.pages[n] for n in range(1, page_count + 1)]
            elif have_dom:
                source = "dom"
                pages = [dom_pages[n] for n in range(1, page_count + 1)]
            else:
                source = "mixed"
                pages = [
                    capture.pages.get(n) or dom_pages.get(n) or
                    f'<div class="newpage" id="page{n}" style="width:902px;height:1274px"></div>'
                    for n in range(1, page_count + 1)
                ]
                missing = [n for n in range(1, page_count + 1)
                           if n not in capture.pages and n not in dom_pages]
                if missing:
                    log(f"[!] Paginas nao capturadas: {missing}")

            log(f"[i] Montando a partir de: {source}")

            w, h = get_page_dims(pages)
            log(f"[i] Tamanho da pagina: {w}x{h}px")

            # Descobre URLs de imagens usadas e tenta baixar as que faltam
            missing_images: dict[str, str] = {}
            for n, page_html in enumerate(pages, 1):
                for tag in re.findall(r"<img\b[^>]*>", page_html, re.I):
                    src = get_attr(tag, "orig") or get_attr(tag, "src")
                    if not src:
                        continue
                    m = IMG_RE.search(src)
                    if m:
                        key = f"{int(m.group(1))}-{m.group(2)}"
                        if key not in capture.images and src.startswith("http"):
                            missing_images.setdefault(key, src)

            for key, src in missing_images.items():
                try:
                    resp = page.request.get(src, headers={"referer": url})
                    if resp.ok:
                        body = resp.body()
                        capture.images[key] = (body, detect_ext(body), src)
                        log(f"[i] Baixada imagem extra {key}")
                except Exception:
                    pass

            # Salva imagens
            image_local: dict[str, str] = {}
            for key, (body, ext, _src) in capture.images.items():
                fn = f"{key}.{ext}"
                (build_dir / "images" / fn).write_bytes(body)
                image_local[key] = f"images/{fn}"

            # Salva fontes
            for fn, body in capture.fonts.items():
                (build_dir / "fonts" / fn).write_bytes(body)
            family_files = {k: v for k, v in family_files.items() if v in capture.fonts}

            # Reescreve os <img> das paginas
            def rewrite_images(page_html: str, page_num: int) -> str:
                def repl(m):
                    tag = m.group(0)
                    src = get_attr(tag, "orig") or get_attr(tag, "src")
                    if not src:
                        return tag
                    im = IMG_RE.search(src)
                    local = None
                    if im:
                        key = f"{int(im.group(1))}-{im.group(2)}"
                        local = image_local.get(key)
                    if not local:
                        # fallback: unica imagem da pagina
                        candidates = [
                            k for k in image_local
                            if k.startswith(f"{page_num}-")
                        ]
                        if len(candidates) == 1:
                            local = image_local[candidates[0]]
                    if not local:
                        return ""
                    return set_img_src(tag, local)

                return re.sub(r"<img\b[^>]*>", repl, page_html, flags=re.I)

            pages = [rewrite_images(ph, n) for n, ph in enumerate(pages, 1)]

            # Monta HTML final
            css = build_css(w, h, family_files)
            doc = (
                '<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">'
                f"<title>{htmlmod.escape(meta.get('title') or 'documento')}</title>"
                f"<style>{css}</style></head><body>\n"
            )
            for ph in pages:
                doc += f'<div class="page">{ph}</div>\n'
            doc += "</body></html>\n"

            html_path = build_dir / "document.html"
            html_path.write_text(doc, encoding="utf-8")

            # Remove o embaralhamento de glifos (texto selecionavel correto)
            if not args.no_deobfuscate:
                try:
                    from deobfuscate import deobfuscate_build
                    res = deobfuscate_build(build_dir, family_files, log)
                    if not res.get("ok"):
                        log(f"[!] Deembaralhamento ignorado: {res.get('reason')}")
                except Exception as exc:  # nao impede a geracao do PDF
                    log(f"[!] Deembaralhamento falhou ({exc}); texto pode sair embaralhado.")

            # Exporta
            log("[+] Exportando PDF...")
            print_page = context.new_page()
            print_page.goto(html_path.as_uri(), wait_until="load")
            print_page.wait_for_timeout(800)
            try:
                print_page.evaluate("document.fonts.ready")
            except Exception:
                pass
            try:
                print_page.evaluate(
                    """() => Promise.all([...document.images].map(img =>
                        img.complete ? 0 : new Promise(r => { img.onload = r; img.onerror = r; })
                    ))"""
                )
            except Exception:
                pass
            print_page.wait_for_timeout(500)

            title = meta.get("title") or "documento"
            if args.output:
                out_path = Path(args.output).expanduser().resolve()
            else:
                out_path = Path.cwd() / (sanitize_filename(title) + ".pdf")
            out_path.parent.mkdir(parents=True, exist_ok=True)

            print_page.pdf(
                path=str(out_path),
                width=f"{w / 96:.6f}in",
                height=f"{h / 96:.6f}in",
                margin={"top": "0", "bottom": "0", "left": "0", "right": "0"},
                print_background=True,
                prefer_css_page_size=True,
            )

            log(f"[OK] PDF criado: {out_path}")
            log(f"     {page_count} paginas | {out_path.stat().st_size / 1024:.0f} KB")

            if args.keep:
                log(f"[i] Arquivos intermediarios em: {workdir}")
            else:
                shutil.rmtree(workdir, ignore_errors=True)

            return 0

    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Reconstroi um documento do Scribd em PDF.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exemplos:\n"
               "  python3 scribd2pdf.py https://www.scribd.com/document/622268766/...\n"
               "  python3 scribd2pdf.py pagina-salva.html -o documento.pdf\n",
    )
    ap.add_argument("target", help="URL do Scribd ou caminho de um HTML salvo")
    ap.add_argument("-o", "--output", help="arquivo PDF de saida")
    ap.add_argument("--chrome", help="caminho explicito para o Chromium/Chrome")
    ap.add_argument("--workdir", help="diretorio de trabalho (padrao: temporario)")
    ap.add_argument("--keep", action="store_true", help="manter arquivos intermediarios")
    ap.add_argument("--timeout", type=float, default=300.0,
                    help="timeout total em segundos (padrao: 300)")
    ap.add_argument("--no-deobfuscate", action="store_true",
                    help="nao corrigir o embaralhamento de glifos (texto fica ilegivel)")
    args = ap.parse_args()
    try:
        raise SystemExit(run(args))
    except KeyboardInterrupt:
        die("\nInterrompido.", 130)


if __name__ == "__main__":
    main()
