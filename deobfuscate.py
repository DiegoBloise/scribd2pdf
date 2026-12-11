#!/usr/bin/env python3
"""
Deembaralha as fontes subset da Scribd e o texto das paginas.

A Scribd troca os contornos dos glifos: o cmap diz que o codepoint X e 'A',
mas o desenho e de outra letra. Identificamos o desenho real comparando com
a fonte Carlito (clone metrico da Calibri, usada no documento) e:

  1. geramos um mapa codepoint embaralhado -> caractere real, por fonte;
  2. corrigimos acentos ambiguos (e/ê, a/ã, o/õ...) com dicionario pt-BR;
  3. reescrevemos o texto das paginas com os caracteres reais;
  4. reconstruimos o cmap das fontes para apontar caractere real -> glifo.

Resultado: PDF visualmente identico e com texto selecionavel/copiavel correto.
"""
from __future__ import annotations

import gzip
import hashlib
import html as htmlmod
import os
import re
import shutil
from collections import Counter, defaultdict
from itertools import product
from pathlib import Path

import lap
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from fontTools.ttLib import TTFont
from fontTools.ttLib.tables._c_m_a_p import CmapSubtable

# --------------------------------------------------------------------------
# Configuracao
# --------------------------------------------------------------------------
DATA_DIR = Path(__file__).resolve().parent / "data"
REF_DIR = DATA_DIR / "fonts"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "scribd2pdf"

# Se o melhor casamento de forma for pior que isso, provavelmente a fonte nao
# e uma variante da Calibri/Carlito: melhor nao mexer.
MIN_FONT_SCORE = 0.18

STYLES = {
    "regular": REF_DIR / "carlito.ttf",
    "bold": REF_DIR / "carlito-Bold.ttf",
    "italic": REF_DIR / "carlito-Italic.ttf",
    "bolditalic": REF_DIR / "carlito-BoldItalic.ttf",
}

CANDIDATE_CHARS = (
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    ".,;:!?\"'`´-–—_()[]{}/\\|@#$%&*+=<>~^"
    "ÁÀÂÃÄÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇÑ"
    "áàâãäéèêëíìîïóòôõöúùûüçñ"
    "ºª°§©®™€£¥•·…«»“”‘’"
)

# grupos de acentos que o classificador de forma confunde entre si
ACCENT_GROUPS = {
    "a": "àáâãä", "e": "èéêë", "i": "ìíîï",
    "o": "òóôõö", "u": "ùúûü", "c": "ç", "n": "ñ",
    "A": "ÀÁÂÃÄ", "E": "ÈÉÊË", "I": "ÌÍÎÏ",
    "O": "ÒÓÔÕÖ", "U": "ÙÚÛÜ", "C": "Ç", "N": "Ñ",
}

# Correcoes pontuais para glifos ambiguos, indexadas pelo sha256 do woff2
# original. Assim o ajuste vale so para o subconjunto exato que o gerou e nao
# contamina outros documentos.
OVERRIDES: dict[str, dict[int, str]] = {
    # 0002.woff2 (regular): o cortado virou U+00DA na classificacao
    "dc439b15cd96a95fff041a12f2388404f80ab3c6ae13aa8aaf49268c34c7bca5": {
        0x60: "ø",
    },
    # 0004.woff2 (italico): f/6/parenteses confundidos com [ / u-acento / chaves
    "5437e70256dbd7fc726c9f66b4ec0117727bf5b4f8170ed975734ab1d2d93a40": {
        0x54: "f",
        0x36: "6",
        0x43: "(",
        0x44: ")",
    },
}

EM = 128
OX, OY = 220, 300
CANVAS = 420
FEAT = 40


# --------------------------------------------------------------------------
# Features
# --------------------------------------------------------------------------
def render(ch: str, font: ImageFont.FreeTypeFont) -> dict:
    img = Image.new("L", (CANVAS, CANVAS), 0)
    ImageDraw.Draw(img).text((OX, OY), ch, font=font, fill=255, anchor="ls")
    bb = img.getbbox()
    adv = font.getlength(ch) / EM
    if not bb:
        return dict(shape=None, aspect=1.0, h=0.0, top=0.0, bottom=0.0, adv=adv)
    x0, y0, x1, y1 = bb
    w, h = x1 - x0, y1 - y0
    crop = img.crop(bb)
    scale = (FEAT - 4) / max(w, h)
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    small = crop.resize((nw, nh), Image.LANCZOS)
    canvas = Image.new("L", (FEAT, FEAT), 0)
    canvas.paste(small, ((FEAT - nw) // 2, (FEAT - nh) // 2))
    return dict(
        shape=np.asarray(canvas, dtype=np.float32) / 255.0,
        aspect=w / max(1, h),
        h=float(h),
        top=float(OY - y0),
        bottom=float(OY - y1),
        adv=adv,
    )


def stats(feats: dict) -> tuple[float, float]:
    hs = [f["h"] for f in feats.values() if f["h"] > 0]
    advs = [f["adv"] for f in feats.values()]
    return float(np.median(hs)) or 1.0, float(np.median(advs)) or 1.0


def shape_dist(a, b) -> float:
    mae = float(np.abs(a - b).mean())
    aa = a.ravel() - a.mean()
    bb = b.ravel() - b.mean()
    den = (np.linalg.norm(aa) * np.linalg.norm(bb)) or 1e-9
    corr = 1.0 - float(aa @ bb / den)
    return 0.6 * mae + 0.4 * corr


def feature_dist(f, g, medh, medadv, rmedh, rmedadv) -> float:
    d = 0.0
    if f["shape"] is not None and g["shape"] is not None:
        d += 0.55 * shape_dist(f["shape"], g["shape"])
    d += 0.12 * min(
        abs(np.log(max(f["aspect"], 1e-3) / max(g["aspect"], 1e-3))) / 0.7, 1.0
    )
    fh = f["h"] / medh if f["h"] > 0 else 0.0
    gh = g["h"] / rmedh if g["h"] > 0 else 0.0
    d += 0.16 * min(abs(fh - gh) / 0.5, 1.0)
    ft = (f["top"] / medh) if f["h"] > 0 else 0.0
    gt = (g["top"] / rmedh) if g["h"] > 0 else 0.0
    fb = (f["bottom"] / medh) if f["h"] > 0 else 0.0
    gb = (g["bottom"] / rmedh) if g["h"] > 0 else 0.0
    d += 0.09 * min(abs(ft - gt) / 0.5, 1.0)
    d += 0.05 * min(abs(fb - gb) / 0.5, 1.0)
    fa = f["adv"] / medadv
    ga = g["adv"] / rmedadv
    d += 0.03 * min(abs(fa - ga) / 0.3, 1.0)
    return d


# --------------------------------------------------------------------------
# Mapeamento por forma
# --------------------------------------------------------------------------
def build_refs():
    refs = {}
    for style, path in STYLES.items():
        if not path.exists():
            continue
        pil = ImageFont.truetype(str(path), EM)
        cmap = TTFont(str(path)).getBestCmap()
        feats = {ch: render(ch, pil) for ch in CANDIDATE_CHARS if ord(ch) in cmap}
        medh, medadv = stats(feats)
        refs[style] = (feats, medh, medadv)
    return refs


def build_subset(path: Path):
    pil = ImageFont.truetype(str(path), EM)
    cmap = TTFont(str(path)).getBestCmap()
    feats = {cp: render(chr(cp), pil) for cp in cmap}
    medh, medadv = stats(feats)
    return feats, medh, medadv


def solve(path: Path, refs):
    feats, medh, medadv = build_subset(path)
    cps = [
        cp for cp in sorted(feats)
        if feats[cp]["shape"] is not None and not (0xE000 <= cp <= 0xF8FF)
    ]
    best = None
    for style, (rfeats, rmedh, rmedadv) in refs.items():
        chars = [c for c in rfeats if rfeats[c]["shape"] is not None]
        m = np.empty((len(cps), len(chars)))
        for i, cp in enumerate(cps):
            for j, ch in enumerate(chars):
                m[i, j] = feature_dist(
                    feats[cp], rfeats[ch], medh, medadv, rmedh, rmedadv
                )
        x, _ = lap.lapjv(m, extend_cost=True)[1:]
        pairs = {}
        total, worst = 0.0, 0.0
        for i, j in enumerate(x):
            if j < 0:
                continue
            pairs[cps[i]] = (chars[j], float(m[i, j]))
            total += m[i, j]
            worst = max(worst, m[i, j])
        mean = total / max(1, len(pairs))
        if best is None or mean < best[0]:
            best = (mean, style, pairs, worst, feats)
    return best


# --------------------------------------------------------------------------
# HTML / paginas
# --------------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]*>")


def split_pages(doc: str) -> list[str]:
    return re.findall(r'<div class="page">(.*?)</div>\s*(?=<div class="page">|</body>)',
                      doc, re.S)


def rewrite_pages(doc: str, new_pages: list[str]) -> str:
    """Mantem o head/CSS original e troca so o interior de cada .page."""
    pat = re.compile(r'(<div class="page">)(.*?)(</div>\s*(?=<div class="page">|</body>))',
                     re.S)
    matches = list(pat.finditer(doc))
    if len(matches) != len(new_pages):
        raise SystemExit(f"paginas divergentes: {len(matches)} no HTML, "
                         f"{len(new_pages)} decodificadas")
    parts, last = [], 0
    for m, new in zip(matches, new_pages):
        parts.append(doc[last:m.start(2)])
        parts.append(new)
        last = m.end(2)
    parts.append(doc[last:])
    return "".join(parts)


def split_tokens(page_html: str):
    pos = 0
    for m in TAG_RE.finditer(page_html):
        if m.start() > pos:
            yield ("text", page_html[pos:m.start()])
        yield ("tag", m.group(0))
        pos = m.end()
    if pos < len(page_html):
        yield ("text", page_html[pos:])


def walk_text(page_html: str):
    """Produz (familia_da_fonte, texto_bruto) para cada trecho de texto."""
    stack: list[str | None] = []
    for kind, tok in split_tokens(page_html):
        if kind == "text":
            fam = next((c for c in reversed(stack) if c), None)
            if fam and tok:
                yield fam, tok
            continue
        m = re.match(r"<(/?)div\b([^>]*)>", tok, re.I)
        if m:
            if m.group(1):
                if stack:
                    stack.pop()
            else:
                cm = re.search(r'class\s*=\s*["\']?([^"\'\s>]+)', m.group(2), re.I)
                stack.append(cm.group(1) if cm else None)


def apply_mapping(page_html: str, mappings: dict[str, dict[int, str]]) -> str:
    stack: list[str | None] = []
    out = []
    for kind, tok in split_tokens(page_html):
        if kind == "text":
            fam = next((c for c in reversed(stack) if c), None)
            if fam and fam in mappings and tok:
                plain = htmlmod.unescape(tok)
                mapping = mappings[fam]
                plain = "".join(mapping.get(ord(c), c) for c in plain)
                tok = htmlmod.escape(plain, quote=False)
            out.append(tok)
            continue
        m = re.match(r"<(/?)div\b([^>]*)>", tok, re.I)
        if m:
            if m.group(1):
                if stack:
                    stack.pop()
            else:
                cm = re.search(r'class\s*=\s*["\']?([^"\'\s>]+)', m.group(2), re.I)
                stack.append(cm.group(1) if cm else None)
        out.append(tok)
    return "".join(out)


def extract_text(page_html: str) -> str:
    out = []
    for kind, tok in split_tokens(page_html):
        if kind == "text":
            t = htmlmod.unescape(tok)
            if t.strip():
                out.append(t)
    return " ".join(x.strip() for x in out)


# --------------------------------------------------------------------------
# Correcao por dicionario
# --------------------------------------------------------------------------
def load_dict(path: Path) -> set[str]:
    words = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        w = line.strip().split("/")[0].lower()
        if w:
            words.add(w)
    return words


def display_len(w: str) -> int:
    return len(w)


def hunspell_misspelled(words: set[str], dic_path: Path) -> set[str]:
    """Retorna o subconjunto de `words` que o hunspell considera incorreto."""
    import shutil
    import subprocess

    if not words:
        return set()
    if not shutil.which("hunspell"):
        return set()  # sem hunspell: nao filtra
    aff = dic_path.with_suffix(".aff")
    if not aff.exists():
        return set()
    payload = "\n".join(sorted(words)) + "\n"
    try:
        out = subprocess.run(
            ["hunspell", "-d", str(dic_path.with_suffix("")), "-i", "utf-8", "-l"],
            input=payload, capture_output=True, text=True, timeout=120,
        ).stdout
        return {w.strip() for w in out.splitlines() if w.strip()}
    except Exception:
        return set()


ACCENTED = {ch for group in ACCENT_GROUPS.values() for ch in group} - set(ACCENT_GROUPS)


def base_of(ch: str) -> str:
    """Chave do grupo de acentos a que `ch` pertence."""
    for base, group in ACCENT_GROUPS.items():
        if ch in group:
            return base
    return ch


def accent_variants(word: str):
    positions = [(i, c) for i, c in enumerate(word) if c in ACCENTED]
    if not positions:
        return [word]
    if len(positions) > 6:
        positions = positions[:6]
    choices = [[(i, c)] + [(i, a) for a in ACCENT_GROUPS[base_of(c)] if a != c]
               for i, c in positions]
    out = []
    for combo in product(*choices):
        w = list(word)
        for i, c in combo:
            w[i] = c
        out.append("".join(w))
    return out


def split_core(word: str) -> tuple[str, str, str]:
    core = word
    pre = post = ""
    while core and not core[0].isalnum():
        pre += core[0]
        core = core[1:]
    while core and not core[-1].isalnum():
        post = core[-1] + post
        core = core[:-1]
    return pre, core, post


def correct_word(word: str, valid_lower: set[str]) -> tuple[str, list[tuple[int, str]]] | None:
    """Retorna (palavra_corrigida, [(pos_no_core, novo_char), ...]) ou None."""
    pre, core, post = split_core(word)
    if len(core) < 2:
        return None
    if core.lower() in valid_lower:
        return None
    candidates = []
    for var in accent_variants(core):
        if var == core:
            continue
        if var.lower() in valid_lower:
            changed = [(i, var[i]) for i, (a, b) in enumerate(zip(core, var)) if a != b]
            candidates.append((len(changed), var, changed))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    best = candidates[0]
    if len(candidates) > 1 and candidates[1][0] == best[0]:
        # empate: duas palavras validas, melhor nao arriscar
        return None
    return pre + best[1] + post, best[2]


def collect_votes(pages, mappings, valid_lower):
    votes = defaultdict(Counter)
    support = Counter()
    changed_samples = []
    for page in pages:
        for fam, tok in walk_text(page):
            if not mappings.get(fam):
                continue
            mapping = mappings[fam]
            plain = htmlmod.unescape(tok)
            for run in re.finditer(r"\S+", plain):
                raw = run.group(0)
                mapped_word = "".join(mapping.get(ord(c), c) for c in raw)
                _, core, _ = split_core(mapped_word)
                if len(core) >= 2 and core.lower() in valid_lower:
                    # palavra valida: conta evidencia a favor do mapa atual
                    for p, ch in enumerate(mapped_word):
                        if ch in ACCENTED and p < len(raw):
                            support[(fam, ord(raw[p]))] += 1
                    continue
                res = correct_word(mapped_word, valid_lower)
                if not res:
                    continue
                corrected, changes = res
                pre, _, _ = split_core(mapped_word)
                for core_pos, newch in changes:
                    p = len(pre) + core_pos
                    if p < len(raw):
                        votes[(fam, ord(raw[p]))][newch] += 1
                        changed_samples.append((mapped_word, corrected))
    return votes, support, changed_samples


def build_candidate_words(pages, mappings) -> set[str]:
    cands: set[str] = set()
    for page in pages:
        for fam, tok in walk_text(page):
            if not mappings.get(fam):
                continue
            mapping = mappings[fam]
            plain = htmlmod.unescape(tok)
            for run in re.finditer(r"\S+", plain):
                mapped_word = "".join(mapping.get(ord(c), c) for c in run.group(0))
                _, core, _ = split_core(mapped_word)
                if len(core) < 2:
                    continue
                cands.add(core.lower())
                for var in accent_variants(core):
                    cands.add(var.lower())
    return cands


# --------------------------------------------------------------------------
# Fontes
# --------------------------------------------------------------------------
def remap_font(src: Path, mapping: dict[int, str], dst: Path, keep_symbols: bool):
    f = TTFont(str(src))
    old = f.getBestCmap()
    new = {}
    for cp, gname in old.items():
        true = mapping.get(cp)
        if true is not None:
            key = ord(true)
            if key in new and new[key] != gname:
                log(f"    [colisao] U+{key:04X} {true!r}: "
                    f"{new[key]} (mantido) vs {gname} (perdido, cp 0x{cp:02X})")
            new.setdefault(key, gname)
        elif 0xE000 <= cp <= 0xF8FF or keep_symbols:
            new.setdefault(cp, gname)
    sub = CmapSubtable.newSubtable(4)
    sub.platformID, sub.platEncID, sub.language = 3, 1, 0
    sub.cmap = new
    f["cmap"].tables = [sub]
    f.flavor = "woff2" if dst.suffix == ".woff2" else None
    f.save(str(dst))


# --------------------------------------------------------------------------
# API publica
# --------------------------------------------------------------------------
_LOG = print


def log(*a):
    _LOG(*a)


def is_symbolic_font(path: Path) -> bool:
    cmap = TTFont(str(path)).getBestCmap() or {}
    letters = sum(1 for cp in cmap if chr(cp).isascii() and chr(cp).isalpha())
    return letters < 8


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def ensure_dictionary() -> Path | None:
    """Devolve o caminho de pt_BR.dic, descompactando o bundle se preciso."""
    plain = DATA_DIR / "pt_BR.dic"
    if plain.exists():
        return plain
    packed = DATA_DIR / "pt_BR.dic.gz"
    if not packed.exists():
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    dst = CACHE_DIR / "pt_BR.dic"
    aff_dst = CACHE_DIR / "pt_BR.aff"
    aff_packed = DATA_DIR / "pt_BR.aff.gz"
    if not (dst.exists() and aff_dst.exists()):
        log("[i] Descompactando dicionario pt-BR...")
        with gzip.open(packed, "rb") as src, open(dst, "wb") as out:
            shutil.copyfileobj(src, out)
        if aff_packed.exists():
            with gzip.open(aff_packed, "rb") as src, open(aff_dst, "wb") as out:
                shutil.copyfileobj(src, out)
    return dst if dst.exists() else None


def discover_families(doc: str) -> dict[str, str]:
    """Le os pares font-family -> arquivo woff2 do CSS do build."""
    fams: dict[str, str] = {}
    for m in re.finditer(
        r"@font-face\s*\{[^}]*font-family:\s*([\w-]+);[^}]*"
        r"src:\s*url\(['\"]?fonts/(\d{4}\.woff2)",
        doc, re.S,
    ):
        fams[m.group(1)] = m.group(2)
    return fams


def deobfuscate_build(build_dir, family_files: dict[str, str] | None = None,
                      log_fn=print) -> dict:
    """Deembaralha as fontes e o texto de um build, in place.

    Em caso de dados faltando, devolve ok=False e deixa o build intacto (o
    PDF continua com a aparencia certa, apenas com o texto embaralhado).
    """
    global _LOG
    _LOG = log_fn
    build_dir = Path(build_dir)
    fonts_dir = build_dir / "fonts"
    doc_path = build_dir / "document.html"
    if not doc_path.exists() or not fonts_dir.is_dir():
        return {"ok": False, "reason": "build incompleto"}

    doc = doc_path.read_text(encoding="utf-8")
    if family_files is None:
        family_files = discover_families(doc)
    file_family = {fn: fam for fam, fn in family_files.items()}

    font_paths = sorted(fonts_dir.glob("*.woff2"))
    if not font_paths:
        return {"ok": False, "reason": "sem fontes"}

    refs = build_refs()
    if not refs:
        log("[!] Fontes de referencia ausentes em data/fonts; mantendo o texto original.")
        return {"ok": False, "reason": "sem referencias"}
    log("[+] Referencias: " + ", ".join(refs))

    def fam_of(path: Path) -> str:
        return (file_family.get(path.name)
                or (f"ff{int(path.stem)}" if path.stem.isdigit() else path.stem))

    mappings: dict[str, dict[int, str]] = {}
    protected: set[str] = set()
    for path in font_paths:
        fam = fam_of(path)
        digest = sha256(path)
        if is_symbolic_font(path):
            protected.add(fam)
            mappings[fam] = {}
            log(f"[+] {fam}: simbolica, mantida intacta")
            continue
        log(f"[+] Analisando {fam} ({path.name})")
        mean, style, pairs, worst, feats = solve(path, refs)
        log(f"    estilo={style} custo medio={mean:.4f}")
        if mean > MIN_FONT_SCORE:
            protected.add(fam)
            mappings[fam] = {}
            log(f"    [!] casamento fraco; mantendo {fam} intacta")
            continue
        mapping = {cp: ch for cp, (ch, _c) in pairs.items()}
        for cp, f in feats.items():
            if f["shape"] is None and not (0xE000 <= cp <= 0xF8FF):
                mapping[cp] = " " if cp != 0xA0 else "\xa0"
        bad = sorted(((c, cp, ch) for cp, (ch, c) in pairs.items()), reverse=True)[:8]
        if bad:
            log("    duvidas: " + ", ".join(f"{chr(cp)}->{ch}({c:.3f})" for c, cp, ch in bad))
        mappings[fam] = mapping
        for cp, ch in OVERRIDES.get(digest, {}).items():
            if cp in mapping:
                log(f"    override {fam} {chr(cp)!r} -> {ch!r}")
                mapping[cp] = ch

    pages = split_pages(doc)
    log(f"[+] Paginas: {len(pages)}")

    dic_path = ensure_dictionary()
    dic = load_dict(dic_path) if dic_path else set()
    if dic:
        log(f"[+] Dicionario base: {len(dic)} palavras")
    else:
        log("[!] Dicionario pt-BR indisponivel; correcao de acentos limitada.")

    cands = build_candidate_words(pages, mappings)
    log(f"[+] Candidatos a palavra: {len(cands)}")
    if dic_path and shutil.which("hunspell") and dic_path.with_suffix(".aff").exists():
        misspelled = hunspell_misspelled(cands, dic_path)
        valid_lower = cands - misspelled
    elif dic:
        log("    (hunspell indisponivel: usando apenas radicais do .dic)")
        valid_lower = cands & dic
    else:
        valid_lower = set()
    log(f"[+] Palavras validas: {len(valid_lower)}")

    votes, support, samples = collect_votes(pages, mappings, valid_lower)
    log(f"[+] Correcoes de acento votadas: {len(samples)}")
    for (fam, cp), counter in sorted(votes.items()):
        newch, n = counter.most_common(1)[0]
        old = mappings[fam].get(cp, chr(cp))
        sup = support.get((fam, cp), 0)
        if newch != old and n > sup:
            mappings[fam][cp] = newch
        elif newch != old:
            log(f"    mantido {fam} {chr(cp)!r}->{old!r} "
                f"(votos {n} <= evidencia {sup})")
    seen = set()
    for a, b in samples:
        if (a, b) in seen:
            continue
        seen.add((a, b))
        if len(seen) <= 40:
            log(f"    {a} -> {b}")

    # Reescreve as fontes nao protegidas e o HTML, preservando CSS/head.
    for path in font_paths:
        fam = fam_of(path)
        if fam in protected:
            continue
        remap_font(path, mappings.get(fam, {}), path, keep_symbols=False)

    out_pages = [apply_mapping(page, mappings) for page in pages]
    html = rewrite_pages(doc, out_pages)
    doc_path.write_text(html, encoding="utf-8")
    log(f"[+] Texto decodificado em {doc_path}")
    return {"ok": True, "pages": len(pages), "fonts": len(mappings),
            "corrections": len(seen)}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Deembaralha um build do scribd2pdf.")
    ap.add_argument("build_dir")
    a = ap.parse_args()
    print(deobfuscate_build(a.build_dir))
