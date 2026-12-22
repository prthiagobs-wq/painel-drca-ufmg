#!/usr/bin/env python3
"""
Coletor e extrator de Instrucoes para Registro - DRCA / EBAP (UFMG).

Navega em https://www.ufmg.br/drca/educacao-basica-ebap/, entra em cada
processo seletivo, percorre todas as chamadas disponiveis, baixa e extrai
os PDFs de Instrucao para Registro, mantém cache local e gera relatorios
em Markdown separados por processo seletivo e por chamada.
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import io
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from pypdf import PdfReader

SOURCES = [
    {
        "id": "ebap",
        "nome": "Educação Básica (EBAP)",
        "url": "https://www.ufmg.br/drca/educacao-basica-ebap/",
    },
    {
        "id": "graduacao",
        "nome": "Graduação",
        "url": "https://www.ufmg.br/drca/graduacao/",
    },
]
BASE_URL = SOURCES[0]["url"]
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    )
}

# Pasta padrao de saida: <workspace>/relatorios_drca_ebap (na skill) ou ./docs (standalone/GitHub Pages)
SCRIPT_DIR = Path(__file__).resolve().parent
if SCRIPT_DIR.name == "scripts" and len(SCRIPT_DIR.parents) >= 4:
    WORKSPACE_DIR = SCRIPT_DIR.parents[3]
    DEFAULT_OUT_DIR = WORKSPACE_DIR / "relatorios_drca_ebap"
else:
    DEFAULT_OUT_DIR = SCRIPT_DIR / "docs"


def normalize_text(text: str) -> str:
    """Remove acentos, espacos extras e converte para minusculas."""
    text = text.replace("\xa0", " ")
    nfkd = unicodedata.normalize("NFKD", text)
    no_accents = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", no_accents).strip().lower()


def clean_display_text(text: str) -> str:
    """Limpa espacos nao-quebraveis e multiplos espacos mantendo acentos."""
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def slugify(text: str) -> str:
    """Gera slug seguro para nomes de arquivo."""
    norm = normalize_text(text)
    slug = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")
    return slug or "item"


def _enable_ipv4_preference() -> None:
    """Prefere IPv4 em servidores sem roteamento IPv6 (ex: GitHub Actions)."""
    import socket
    orig_getaddrinfo = socket.getaddrinfo
    if getattr(orig_getaddrinfo, "_drca_ipv4_patched", False):
        return

    def _ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
        res = orig_getaddrinfo(host, port, family, type, proto, flags)
        v4 = [r for r in res if r[0] == socket.AF_INET]
        return v4 if v4 else res

    _ipv4_first._drca_ipv4_patched = True  # type: ignore[attr-defined]
    socket.getaddrinfo = _ipv4_first


def fetch_bytes(url: str, timeout: int = 25, retries: int = 3) -> bytes:
    import time
    _enable_ipv4_preference()
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    assert last_exc is not None
    raise last_exc


def fetch_html(url: str, timeout: int = 25) -> str:
    return fetch_bytes(url, timeout=timeout).decode("utf-8", errors="replace")


def is_breadcrumb_or_home(text: str, url: str) -> bool:
    norm = normalize_text(text)
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    if norm in ("inicio", "home", "voltar"):
        return True
    if path in ("", "/drca", "/drca/educacao-basica-ebap", "/drca/graduacao"):
        return True
    return False


def extract_process_entries(html: str, page_url: str) -> list[dict[str, Any]]:
    """
    Extrai todos os processos seletivos de uma pagina de categoria (EBAP ou Graduacao),
    incluindo os que estao em cinza / sem link (url=None).
    """
    soup = BeautifulSoup(html, "html.parser")
    container = (
        soup.select_one("main")
        or soup.select_one(".entry-content")
        or soup.select_one("article")
        or soup
    )
    for tag in container.select("nav, .breadcrumb, .breadcrumbs, h1, script, style"):
        tag.decompose()

    entries: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for el in container.find_all(["p", "li"]):
        text = clean_display_text(el.get_text(" ", strip=True))
        if not text:
            continue
        norm = normalize_text(text)
        if not norm or norm in ("inicio", "home") or norm.startswith("inicio /"):
            continue
        a = el.find("a", href=True)
        href = urljoin(page_url, a["href"].strip()) if a else None
        if href and is_breadcrumb_or_home(text, href):
            continue
        if norm in seen_names:
            continue
        seen_names.add(norm)
        entries.append({"nome": text, "url": href})

    return entries


def extract_main_links(html: str, page_url: str) -> list[tuple[str, str]]:
    """Extrai links do container principal (<main>) ignorando breadcrumbs."""
    soup = BeautifulSoup(html, "html.parser")
    container = (
        soup.select_one("main")
        or soup.select_one(".entry-content")
        or soup.select_one("article")
        or soup
    )
    links: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for a in container.find_all("a", href=True):
        label = clean_display_text(a.get_text(" ", strip=True))
        href = urljoin(page_url, a["href"].strip())
        if not label or not href:
            continue
        if is_breadcrumb_or_home(label, href):
            continue
        if href in seen_urls:
            continue
        seen_urls.add(href)
        links.append((label, href))
    return links


def extract_chamada_topics(html: str, page_url: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Extrai todos os topicos listados na pagina da chamada (mesmo sem link)
    e separa os que trazem previsao de publicacao (ex: 'A PARTIR DO DIA ...').
    """
    soup = BeautifulSoup(html, "html.parser")
    container = soup.select_one("main") or soup.select_one("article") or soup

    # Remove elementos de navegacao/cabecalho para nao capturar breadcrumbs ou titulo
    for tag in container.select("nav, .breadcrumb, .breadcrumbs, h1, script, style"):
        tag.decompose()

    raw_blocks = container.find_all(["p", "li"])
    if not raw_blocks:
        # Fallback por linhas de texto
        lines = [
            clean_display_text(line)
            for line in container.get_text("\n").splitlines()
            if clean_display_text(line)
        ]
        raw_items = [(line, None) for line in lines]
    else:
        raw_items = []
        for el in raw_blocks:
            text = clean_display_text(el.get_text(" ", strip=True))
            if not text:
                continue
            a = el.find("a", href=True)
            href = urljoin(page_url, a["href"].strip()) if a else None
            if a and is_breadcrumb_or_home(text, href or ""):
                continue
            raw_items.append((text, href))

    previsao_regex = re.compile(
        r"(a\s+partir\s+d[eo]\s+dia\s+\d{1,2}/\d{1,2}/\d{2,4}[^\n]*|"
        r"a\s+partir\s+de\s+\d{1,2}/\d{1,2}/\d{2,4}[^\n]*|"
        r"a\s+partir\s+d[eo]\s+\d{1,2}\s+de\s+[a-zç]+(?:\s+de\s+\d{4})?[^\n]*|"
        r"em\s+breve[^\n]*|previs[aã]o[^\n]*|dispon[ií]vel\s+em[^\n]*|aguarde[^\n]*)",
        flags=re.IGNORECASE,
    )

    topicos: list[dict[str, Any]] = []
    previsoes: list[dict[str, Any]] = []
    seen: set[str] = set()

    for text, href in raw_items:
        norm = normalize_text(text)
        if not norm or norm in ("inicio", "home") or norm.startswith("inicio /"):
            continue
        if norm in seen:
            continue
        seen.add(norm)

        m = previsao_regex.search(text)
        previsao_str = clean_display_text(m.group(1)).strip("() ") if m else None

        # Separa o nome do topico removendo a parte de previsao e separadores/parenteses finais
        if m:
            nome = text[: m.start()] + text[m.end() :]
            nome = re.sub(r"[\s–—\-:|()]+$", "", nome)
            nome = re.sub(r"^[\s–—\-:|()]+", "", nome)
            nome = clean_display_text(nome) or text
        else:
            nome = text

        item = {
            "nome": nome,
            "texto_completo": text,
            "previsao": previsao_str,
            "url": href,
        }
        topicos.append(item)

        # Entra na lista de previsoes se tiver previsao explicita OU se nao tiver link clicavel
        if previsao_str or not href:
            previsoes.append(
                {
                    "nome": nome,
                    "previsao": previsao_str or "Ainda não publicado (sem data informada)",
                    "texto_completo": text,
                    "url": href,
                }
            )

    return topicos, previsoes


def is_chamada_link(label: str, url: str) -> bool:
    norm_label = normalize_text(label)
    norm_url = normalize_text(url)
    if "chamada" in norm_label or "chamada" in norm_url:
        return True
    if re.search(r"\b\d+\s*[aª°o]\b", norm_label):
        return True
    return False


def chamada_sort_key(label: str) -> tuple[int, str]:
    """Ordena chamadas numericamente (1a, 2a, ..., 10a, 15a)."""
    m = re.search(r"(\d+)", label)
    return (int(m.group(1)) if m else 9999, normalize_text(label))


def is_instrucao_pdf(label: str, url: str) -> bool:
    """Identifica links para PDFs de Instrucao / Protocolo / Regulamento para Registro."""
    norm_label = normalize_text(label)
    norm_url = normalize_text(url)
    is_pdf = urlparse(url).path.lower().endswith(".pdf")
    if not is_pdf:
        return False
    # Exclui listas de convocados, resultados, escalas etc.
    excluir = ("convocac", "convocados", "confirmad", "indeferid", "escala", "resultado", "classificad")
    if any(ex in norm_label for ex in excluir):
        return False
    incluir = ("instruc", "protocolo", "requerimento", "regulamento", "orientac")
    if any(inc in norm_label or inc in norm_url for inc in incluir):
        return True
    return False


def extract_pdf_text(pdf_bytes: bytes) -> tuple[str, int]:
    """Extrai texto de todas as paginas de um PDF usando pypdf."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages_text: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        raw = page.extract_text() or ""
        cleaned = re.sub(r"[ \t]+", " ", raw)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        if cleaned:
            pages_text.append(f"<!-- Pagina {idx} -->\n{cleaned}")
    return "\n\n".join(pages_text), len(reader.pages)


def strip_page_markers(text: str) -> str:
    """Remove comentarios <!-- Pagina N --> para facilitar parsers entre quebras de pagina."""
    return re.sub(r"<!--\s*Pagina\s+\d+\s*-->\s*", "", text)


def extract_registro_online_prazo(text: str) -> dict[str, Any]:
    """Extrai prazo (inicio, fim, horario limite) do Registro Academico online."""
    flat = clean_display_text(strip_page_markers(text))
    # Busca trecho proximo a 'Registro Acadêmico, via internet' (aceitando pontos em URLs como www.ufmg.br)
    m = re.search(
        r"Registro\s+Acad[êe]mico.{0,180}?"
        r"(do\s+dia\s+\d{1,2}\s+de\s+[a-zç]+(?:\s+de\s+\d{4})?\s+at[ée]\s+.{5,140}?\d{4})",
        flat,
        flags=re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r"Registro\s+Acad[êe]mico.{0,180}?"
            r"(de\s+\d{1,2}/\d{1,2}/\d{2,4}\s+a\s+\d{1,2}/\d{1,2}/\d{2,4}.{0,80}?)(?:\.\s|$)",
            flat,
            flags=re.IGNORECASE,
        )

    if not m:
        return {"resumo": None, "inicio": None, "fim": None, "horario_limite": None}

    trecho = clean_display_text(m.group(1))
    datas = re.findall(
        r"\d{1,2}\s+de\s+(?:janeiro|fevereiro|mar[çc]o|abril|maio|junho|"
        r"julho|agosto|setembro|outubro|novembro|dezembro)\s+de\s+\d{4}|"
        r"\d{1,2}/\d{1,2}/\d{2,4}",
        trecho,
        flags=re.IGNORECASE,
    )
    hora_m = re.search(
        r"(\d{1,2}\s*horas?\s*(?:e\s*\d{1,2}\s*minutos?)?|\d{1,2}:\d{2}\s*h?s?)",
        trecho,
        flags=re.IGNORECASE,
    )
    return {
        "resumo": trecho,
        "inicio": datas[0] if len(datas) >= 1 else None,
        "fim": datas[1] if len(datas) >= 2 else (datas[0] if datas else None),
        "horario_limite": clean_display_text(hora_m.group(1)) if hora_m else None,
    }


def extract_cronograma_graduacao(text: str) -> list[dict[str, str]]:
    """
    Extrai fielmente tabelas de CRONOGRAMA (ex: '2. CRONOGRAMA' com 'DATA:' e 'ATIVIDADE:'),
    sem resumir, suprimir ou trocar palavras.
    """
    clean = strip_page_markers(text)
    m_start = re.search(
        r"(?:^|\n)\s*(?:\d+\.?\s*)?CRONOGRAMA\b[^\n]*",
        clean,
        flags=re.IGNORECASE,
    )
    if not m_start:
        return []

    sub = clean[m_start.end() :]
    # Encerra no proximo titulo de secao numerado (ex: "3. CADASTRO INICIAL", "3. ORIENTACAO...")
    m_end = re.search(
        r"\n\s*\d+\.\s+[A-ZÁÉÍÓÚÂÊÔÃÕÇ]{3,}",
        sub,
    )
    if m_end:
        sub = sub[: m_end.start()]

    # Padroes de inicio de linha de data no cronograma
    date_prefix_re = re.compile(
        r"^("
        r"\d{1,2}/\d{1,2}/\d{2,4}\s*(?:a|A|à|À|-|–)\s*\d{1,2}/\d{1,2}/\d{2,4}"
        r"|\d{1,2}/\d{1,2}/\d{2,4}"
        r"|DATA\s+A\s+SER\s+DIVULGADA"
        r")\b\s*(.*)$",
        flags=re.IGNORECASE,
    )

    # Junta "DATA A SER\nDIVULGADA" quebrada em duas linhas antes de iterar
    sub = re.sub(
        r"DATA\s+A\s+SER\s*\n+\s*DIVULGADA",
        "DATA A SER DIVULGADA",
        sub,
        flags=re.IGNORECASE,
    )

    items: list[dict[str, str]] = []
    cur_data = ""
    cur_act: list[str] = []

    def flush():
        nonlocal cur_data, cur_act
        if cur_data and cur_act:
            atividade = clean_display_text(" ".join(cur_act))
            items.append(
                {
                    "mes": "",
                    "datas": cur_data,
                    "atividade": atividade,
                }
            )
        cur_data = ""
        cur_act = []

    for raw_line in sub.splitlines():
        line = clean_display_text(raw_line)
        if not line:
            continue
        if re.match(r"^data\s*:?\s*atividade\s*:?$", line, flags=re.IGNORECASE):
            continue
        m_date = date_prefix_re.match(line)
        if m_date:
            flush()
            cur_data = clean_display_text(m_date.group(1))
            rest = clean_display_text(m_date.group(2))
            if rest:
                cur_act.append(rest)
        else:
            if cur_data:
                cur_act.append(line)

    flush()
    return items


def extract_agenda(text: str) -> list[dict[str, str]]:
    """
    Extrai fielmente a tabela AGENDA (Mes, Datas, Atividade) ou CRONOGRAMA (Data, Atividade),
    sem resumir, suprimir ou trocar palavras.
    """
    # Primeiro verifica se ha tabela de CRONOGRAMA (padrao Graduacao)
    cron = extract_cronograma_graduacao(text)
    if cron:
        return cron

    clean = strip_page_markers(text)
    m_start = re.search(r"\bAGENDA\b", clean)
    if not m_start:
        return []

    sub = clean[m_start.end() :]
    m_end = re.search(
        r"(?:Os\s+procedimentos\s+para\s+o\s+Registro\s+Acad[êe]mico|"
        r"\n\s*1\.\s*REGISTRO\s+ACAD[ÊE]MICO)",
        sub,
        flags=re.IGNORECASE,
    )
    if m_end:
        sub = sub[: m_end.start()]

    meses = {
        "JANEIRO", "FEVEREIRO", "MARCO", "MARÇO", "ABRIL", "MAIO", "JUNHO",
        "JULHO", "AGOSTO", "SETEMBRO", "OUTUBRO", "NOVEMBRO", "DEZEMBRO",
    }
    date_line_re = re.compile(
        r"^(?:\d{1,2}\s*(?:a|A|à|À|e|E|-|–)\s*\d{1,2}(?:/\d{1,2}(?:/\d{2,4})?)?|"
        r"\d{1,2}/\d{1,2}/\d{2,4}\s*(?:a|A|à|À|e|E|-|–)\s*\d{1,2}/\d{1,2}/\d{2,4}|"
        r"\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{1,2})$"
    )
    inline_date_re = re.compile(
        r"^(\d{1,2}/\d{1,2}/\d{2,4}(?:\s*(?:a|à|e|-|–)\s*\d{1,2}/\d{1,2}/\d{2,4})?)\s+(.+)$",
        flags=re.IGNORECASE,
    )
    conn_re = re.compile(r"^(?:a|à|e|at[ée]|-|–)$", flags=re.IGNORECASE)
    header_re = re.compile(
        r"^(?:m[êe]s\s+datas?\s+atividade|datas?\s+atividade|datas?|atividade|m[êe]s)$",
        flags=re.IGNORECASE,
    )

    items: list[dict[str, str]] = []
    current_month = ""
    current_date = ""
    pending_conn = ""
    current_act_lines: list[str] = []

    def flush():
        nonlocal current_act_lines, pending_conn
        if current_date and current_act_lines:
            atividade = clean_display_text(" ".join(current_act_lines))
            # Corrige hifenizacao de quebra de linha (ex: "e- mail" -> "e-mail")
            atividade = re.sub(r"([A-Za-zÀ-ÿ])-\s+([A-Za-zÀ-ÿ])", r"\1-\2", atividade)
            items.append(
                {
                    "mes": current_month,
                    "datas": current_date,
                    "atividade": atividade,
                }
            )
        current_act_lines = []
        pending_conn = ""

    for raw_line in sub.splitlines():
        line = clean_display_text(raw_line)
        if not line:
            continue
        if header_re.match(line):
            continue
        if line.upper() in meses:
            flush()
            current_month = line.capitalize()
            continue

        # Conector isolado entre data de inicio e data de termino (ex: "14/01/2027" / "A" / "19/01/2027")
        if current_date and not current_act_lines and conn_re.match(line):
            pending_conn = line.lower()
            continue

        # Data isolada na linha (pode ser data unica ou segunda data apos conector A/E)
        if date_line_re.match(line):
            if current_date and not current_act_lines and pending_conn:
                current_date = f"{current_date} {pending_conn} {line}"
                pending_conn = ""
            else:
                flush()
                current_date = line
            continue

        # Data + atividade na mesma linha (ex: "15/01/2027 Divulgacao da escala...")
        m_inline = inline_date_re.match(line)
        if m_inline:
            flush()
            current_date = clean_display_text(m_inline.group(1))
            current_act_lines = [clean_display_text(m_inline.group(2))]
            continue

        # Algumas linhas de atividade comecam direto com outra atividade sob a mesma data
        # (ex: "Procedimento de apresentacao..." apos um ponto final)
        if (
            current_act_lines
            and current_act_lines[-1].rstrip().endswith(".")
            and re.match(
                r"^(?:Registro|Procedimento|Entrega|Matr[ií]cula|Banca|Divulga[çc][ãa]o|Envio)",
                line,
                flags=re.IGNORECASE,
            )
        ):
            flush()
        current_act_lines.append(line)

    flush()
    return items


def extract_documentos_obrigatorios(text: str) -> list[dict[str, Any]]:
    """
    Extrai fielmente a lista de documentos obrigatorios, suportando:
    - EBAP: '1.2 Encaminhar a documentacao...' (letras a), b) ou bullets)
    - Graduacao PEC-G Regular: '1.1. APRESENTACAO OBRIGATORIA DE DOCUMENTOS' (bullets)
    - Graduacao PEC-G Transferencia: 'V - DA DOCUMENTACAO' (itens 5.1.1 -)
    - Transferencia Especial: 'PROTOCOLO DE REQUERIMENTOS' (bullets)
    """
    clean = strip_page_markers(text)
    sub = None

    # Padrao 1: EBAP ("1.2 Encaminhar a documentação...")
    m1 = re.search(
        r"1\.2\s+Encaminhar\s+a\s+documenta[çc][ãa]o[^\n]*?(?:[:\n])",
        clean,
        flags=re.IGNORECASE,
    )
    if m1:
        sub = clean[m1.start() :]
        colon_idx = sub.find(":")
        if colon_idx != -1 and colon_idx < 500:
            sub = sub[colon_idx + 1 :]
        m_end = re.search(
            r"\n\s*2\.\s*MATR[ÍI]CULA|\n\s*2\.\s+[A-ZÁÉÍÓÚÇ]{4,}",
            sub,
            flags=re.IGNORECASE,
        )
        if m_end:
            sub = sub[: m_end.start()]

    # Padrao 1B: EBAP SEI — Coltec / Teatro Universitario ("1. DO ENVIO DA DOCUMENTAÇÃO" / "1.1.1 Documentação...")
    if sub is None:
        m1b = re.search(
            r"(?:^|\n)\s*(?:1\.1\.1\s+Documenta[çc][ãa]o|1\.?\s+DO\s+ENVIO\s+DA\s+DOCUMENTA[ÇC][ÃA]O)",
            clean,
            flags=re.IGNORECASE,
        )
        if m1b:
            sub = clean[m1b.start() :]
            m_first_sub = re.search(
                r"(?:^|\n)\s*1\.1\.1\s+Documenta[çc][ãa]o",
                sub,
                flags=re.IGNORECASE,
            )
            if m_first_sub:
                sub = sub[m_first_sub.start() :]
            m_end = re.search(
                r"\n\s*(?:2\.?\s+DA\s+CONFIRMA[ÇC][ÃA]O|2\.?\s+CONFIRMA[ÇC][ÃA]O|2\.?\s+MATR[ÍI]CULA|3\.?\s+MATR[ÍI]CULA)",
                sub,
                flags=re.IGNORECASE,
            )
            if m_end:
                sub = sub[: m_end.start()]

    # Padrao 2: PEC-G Regular ("1.1. APRESENTAÇÃO OBRIGATÓRIA DE DOCUMENTOS")
    if sub is None:
        m2 = re.search(
            r"1\.1\.?\s+APRESENTA[ÇC][ÃA]O\s+OBRIGAT[ÓO]RIA\s+DE\s+DOCUMENTOS",
            clean,
            flags=re.IGNORECASE,
        )
        if m2:
            sub = clean[m2.end() :]
            # Pula frase introdutoria ate o primeiro bullet
            m_first_bullet = re.search(r"\n\s*[•●▪]", sub)
            if m_first_bullet:
                sub = sub[m_first_bullet.start() :]
            m_end = re.search(
                r"\n\s*(?:Antes\s+de\s+enviar\s+seus\s+documentos|1\.2\.?\s+REGISTRO\s+ONLINE)",
                sub,
                flags=re.IGNORECASE,
            )
            if m_end:
                sub = sub[: m_end.start()]

    # Padrao 3: PEC-G Transferencia ("V - DA DOCUMENTAÇÃO")
    if sub is None:
        m3 = re.search(
            r"(?:^|\n)\s*V\s*[-–]\s*DA\s+DOCUMENTA[ÇC][ÃA]O",
            clean,
            flags=re.IGNORECASE,
        )
        if m3:
            sub = clean[m3.end() :]
            m_end = re.search(
                r"\n\s*(?:OBSERVA[ÇC][ÃA]O\s*:|VI\s*[-–])",
                sub,
                flags=re.IGNORECASE,
            )
            if m_end:
                sub = sub[: m_end.start()]

    # Padrao 4: Transferencia Especial ("PROTOCOLO DE REQUERIMENTOS")
    if sub is None:
        m4 = re.search(
            r"(?:^|\n)\s*PROTOCOLO\s+DE\s+REQUERIMENTOS",
            clean,
            flags=re.IGNORECASE,
        )
        if m4:
            sub = clean[m4.end() :]
            m_first_bullet = re.search(r"\n\s*[•●▪]", sub)
            if m_first_bullet:
                sub = sub[m_first_bullet.start() :]
            m_end = re.search(
                r"\n\s*(?:Observa[çc][ãa]o\s*:|Aten[çc][ãa]o\s*:|RESULTADO\b)",
                sub,
                flags=re.IGNORECASE,
            )
            if m_end:
                sub = sub[: m_end.start()]

    if not sub:
        return []

    grupos: list[dict[str, Any]] = []
    grupo_atual = {"grupo": "Documentação geral", "itens": []}
    item_atual: list[str] = []
    in_mod_header = False

    def flush_item():
        nonlocal item_atual
        if item_atual:
            txt = clean_display_text(" ".join(item_atual))
            txt = re.sub(r"([A-Za-zÀ-ÿ])-\s+([A-Za-zÀ-ÿ])", r"\1-\2", txt)
            if txt:
                grupo_atual["itens"].append(txt)
            item_atual = []

    def start_group(nome: str, is_mod: bool = False):
        nonlocal grupo_atual, in_mod_header
        flush_item()
        if grupo_atual["itens"]:
            grupos.append(grupo_atual)
        grupo_atual = {"grupo": nome, "itens": []}
        in_mod_header = is_mod

    for raw_line in sub.splitlines():
        line = clean_display_text(raw_line)
        if not line:
            continue

        if re.match(r"^documenta[çc][ãa]o\s+espec[íi]fica$", line, flags=re.IGNORECASE):
            continue
        if re.match(r"^5\.1\s*[-–]?\s*DOCUMENTA[ÇC][ÃA]O\b", line, flags=re.IGNORECASE):
            continue
        # Subgrupos numerados do padrao SEI (1.1.1 Documentacao geral / 1.1.2 Reserva de vagas)
        m_sei_grp = re.match(r"^(1\.1\.\d+)\s+(Documenta[çc][ãa]o.+)$", line, flags=re.IGNORECASE)
        if m_sei_grp:
            start_group(m_sei_grp.group(2).rstrip(":"))
            continue
        # Subgrupos de modalidades de reserva de vagas (a) LB_PPI - ..., b) LB_EP - ..., etc.)
        m_mod_grp = re.match(r"^[a-z]\)\s+(L[BI]_[A-Z]+\s*[-–].+)$", line)
        if m_mod_grp:
            start_group(f"Modalidade {m_mod_grp.group(1).rstrip(':')}", is_mod=True)
            continue
        if re.match(r"^[►▶>]\s*", line) or re.match(r"^para\s+os\s+candidatos\s+", line, flags=re.IGNORECASE):
            titulo = re.sub(r"^[►▶>\s]+", "", line).rstrip(":")
            start_group(titulo)
            continue

        # Novo item: letra "a) ", numerado "5.1.1 - ", "ATENÇÃO:", ou bullet " ", "• ", "- "
        m_letter = re.match(r"^([a-z])\)\s+(.+)$", line)
        m_num = re.match(r"^(\d+\.\d+\.\d+)\s*[-–]\s*(.+)$", line)
        m_bullet = re.match(r"^[•●▪\-–]\s+(.+)$", line)
        m_atencao = re.match(r"^ATEN[ÇC][ÃA]O\s*:", line, flags=re.IGNORECASE)
        if m_letter:
            in_mod_header = False
            flush_item()
            item_atual.append(m_letter.group(2))
        elif m_num:
            in_mod_header = False
            flush_item()
            item_atual.append(f"{m_num.group(1)} - {m_num.group(2)}")
        elif m_bullet:
            in_mod_header = False
            flush_item()
            item_atual.append(m_bullet.group(1))
        elif m_atencao:
            in_mod_header = False
            flush_item()
            item_atual.append(line)
        elif in_mod_header:
            grupo_atual["grupo"] = clean_display_text(f"{grupo_atual['grupo']} {line}").rstrip(":")
        else:
            item_atual.append(line)

    flush_item()
    if grupo_atual["itens"]:
        grupos.append(grupo_atual)

    return grupos


def extract_proxima_chamada(text: str) -> str | None:
    """Extrai a previsao da proxima chamada (ex: 2a chamada, 3a chamada...)."""
    flat = clean_display_text(strip_page_markers(text))
    # Usa lookahead de fim de frase (ponto seguido de espaco ou fim) para nao cortar em URLs (www.ufmg.br)
    m = re.search(
        r"((?:A\s+eventual\s+)?convoca[çc][ãa]o\s+(?:em|para(?:\s+a)?)\s+\d+[ªa°]\s+chamada.+?\.)(?:\s|$)",
        flat,
        flags=re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r"((?:A\s+)?pr[óo]xima\s+chamada.+?\.)(?:\s|$)",
            flat,
            flags=re.IGNORECASE,
        )
    if not m:
        return None
    frase = clean_display_text(m.group(1))
    # Corrige typo eventual de duplicacao "de de"
    frase = re.sub(r"\bde\s+de\b", "de", frase, flags=re.IGNORECASE)
    return frase


def extract_structured_info(text: str) -> dict[str, Any]:
    """Extrai os 4 blocos pertinentes do PDF de Instrucao para Registro."""
    emails = sorted(
        set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text))
    )
    return {
        "registro_online": extract_registro_online_prazo(text),
        "agenda": extract_agenda(text),
        "documentos_obrigatorios": extract_documentos_obrigatorios(text),
        "proxima_chamada": extract_proxima_chamada(text),
        "emails": emails,
    }


def load_cache(cache_file: Path) -> dict[str, Any]:
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_cache(cache_file: Path, data: dict[str, Any]) -> None:
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def find_cached_pdf(
    old_cache: dict[str, Any], pdf_url: str
) -> dict[str, Any] | None:
    for proc in old_cache.get("processos", []):
        for cham in proc.get("chamadas", []):
            for pdf in cham.get("instrucoes", []):
                if pdf.get("url") == pdf_url and pdf.get("texto"):
                    return pdf
    return None


def collect_process_leaves(
    url: str,
    proc_slug: str,
    pdfs_dir: Path,
    old_cache: dict[str, Any],
    force: bool,
    trail: list[str] | None = None,
    depth: int = 0,
    max_depth: int = 3,
    visited: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Navega recursivamente (ate max_depth) pelos subniveis de um processo seletivo
    (ano / semestre / chamada) ate encontrar PDFs de instrucao ou previsoes.
    """
    trail = trail or []
    visited = visited if visited is not None else set()
    norm_url = url.rstrip("/")
    if norm_url in visited or depth > max_depth:
        return []
    visited.add(norm_url)

    try:
        page_html = fetch_html(url)
    except Exception as exc:
        return [
            {
                "nome": " › ".join(trail) if trail else "Geral",
                "slug": slugify("-".join(trail) if trail else "geral"),
                "url": url,
                "status": "erro",
                "instrucoes": [],
                "previsoes_publicacao": [],
                "topicos_pagina": [],
                "aviso_pagina": None,
                "erro": str(exc),
            }
        ]

    links = extract_main_links(page_html, url)
    topicos_pagina, previsoes_pub = extract_chamada_topics(page_html, url)

    inst_links = [
        (ilabel, iurl) for ilabel, iurl in links if is_instrucao_pdf(ilabel, iurl)
    ]

    # Subpaginas internas do DRCA (chamadas, anos, semestres etc.)
    subpages = [
        (slabel, surl)
        for slabel, surl in links
        if "ufmg.br/drca/" in surl
        and not urlparse(surl).path.lower().endswith(".pdf")
        and surl.rstrip("/") not in visited
    ]

    # Se existem subpaginas e estamos antes da folha (sem PDFs de instrucao nesta pagina), desce neles
    if subpages and not inst_links and depth < max_depth:
        # Ordena chamadas numericamente se aplicavel
        if any(is_chamada_link(sl, su) for sl, su in subpages):
            subpages.sort(key=lambda item: chamada_sort_key(item[0]))
        leaves: list[dict[str, Any]] = []
        for slabel, surl in subpages:
            print(f"  {'  ' * depth}-> [{slabel}] ({surl})")
            leaves.extend(
                collect_process_leaves(
                    url=surl,
                    proc_slug=proc_slug,
                    pdfs_dir=pdfs_dir,
                    old_cache=old_cache,
                    force=force,
                    trail=trail + [slabel],
                    depth=depth + 1,
                    max_depth=max_depth,
                    visited=visited,
                )
            )
        return leaves

    # Caso folha: registra instrucoes (se houver) e previsoes de publicacao
    cham_nome = " › ".join(trail) if trail else "Instruções / Geral"
    cham_slug = slugify("-".join(trail) if trail else "geral")
    cham_entry: dict[str, Any] = {
        "nome": cham_nome,
        "slug": cham_slug,
        "url": url,
        "status": "instrucao_nao_disponivel",
        "instrucoes": [],
        "previsoes_publicacao": previsoes_pub,
        "topicos_pagina": topicos_pagina,
        "aviso_pagina": None,
        "erro": None,
    }

    if not inst_links:
        for prev in previsoes_pub:
            if "instruc" in normalize_text(prev["nome"]):
                cham_entry["aviso_pagina"] = prev["previsao"]
                break
        if not cham_entry["aviso_pagina"] and previsoes_pub:
            cham_entry["aviso_pagina"] = previsoes_pub[0]["previsao"]
        print(
            f"     (Instrucao ainda nao disponivel | "
            f"{len(previsoes_pub)} topico(s) com previsao anotado(s))"
        )
    else:
        cham_entry["status"] = "disponivel"
        for ilabel, iurl in inst_links:
            cached_pdf = None if force else find_cached_pdf(old_cache, iurl)
            if cached_pdf:
                print(f"     [Cache] {ilabel}")
                inst_entry = dict(cached_pdf)
                inst_entry["titulo_link"] = ilabel
                inst_entry["estruturado"] = extract_structured_info(
                    inst_entry.get("texto", "")
                )
                cham_entry["instrucoes"].append(inst_entry)
                continue

            print(f"     [Baixando PDF] {ilabel} -> {iurl}")
            pdf_bytes = fetch_bytes(iurl)
            sha256 = hashlib.sha256(pdf_bytes).hexdigest()[:12]

            pdf_filename = (
                f"{proc_slug}__{cham_slug}__{slugify(ilabel)}_{sha256}.pdf"
            )
            pdf_local_path = pdfs_dir / pdf_filename
            pdf_local_path.write_bytes(pdf_bytes)

            texto, num_paginas = extract_pdf_text(pdf_bytes)
            estruturado = extract_structured_info(texto)

            cham_entry["instrucoes"].append(
                {
                    "titulo_link": ilabel,
                    "url": iurl,
                    "arquivo_local": str(pdf_local_path),
                    "sha256": sha256,
                    "num_paginas": num_paginas,
                    "estruturado": estruturado,
                    "texto": texto,
                }
            )

    return [cham_entry]


def collect_all(
    out_dir: Path,
    processo_filter: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    cache_file = out_dir / "cache" / "ebap_cache.json"
    pdfs_dir = out_dir / "cache" / "pdfs"
    pdfs_dir.mkdir(parents=True, exist_ok=True)

    old_cache = {} if force else load_cache(cache_file)
    old_by_key = {
        (p.get("categoria_id", "ebap"), p.get("slug", "")): p
        for p in old_cache.get("processos", [])
    }

    filter_norm = normalize_text(processo_filter) if processo_filter else None
    processos_data: list[dict[str, Any]] = []

    for src in SOURCES:
        cat_id = src["id"]
        cat_nome = src["nome"]
        src_url = src["url"]
        print(f"\n================ {cat_nome} ================")
        print(f"Acessando: {src_url}")
        try:
            main_html = fetch_html(src_url)
            process_entries = extract_process_entries(main_html, src_url)
        except Exception as exc:
            print(f"[ERRO] Falha ao acessar {src_url} — {exc}")
            continue

        for pinfo in process_entries:
            pname = pinfo["nome"]
            purl = pinfo["url"]
            pslug = f"{cat_id}-{slugify(pname)}"

            if filter_norm and filter_norm not in normalize_text(pname):
                if (cat_id, pslug) in old_by_key:
                    processos_data.append(old_by_key[(cat_id, pslug)])
                continue

            print(f"\n[{cat_nome}] {pname}")
            proc_entry: dict[str, Any] = {
                "categoria_id": cat_id,
                "categoria_nome": cat_nome,
                "nome": pname,
                "slug": pslug,
                "url": purl,
                "publicado": bool(purl),
                "chamadas": [],
                "erro": None,
            }

            if not purl:
                print("  -> (Link em cinza / ainda nao publicado, sem previsao)")
                proc_entry["chamadas"].append(
                    {
                        "nome": "Ainda não publicado",
                        "slug": "nao-publicado",
                        "url": src_url,
                        "status": "nao_publicado",
                        "instrucoes": [],
                        "previsoes_publicacao": [],
                        "topicos_pagina": [],
                        "aviso_pagina": "Link ainda não publicado (sem previsão informada)",
                        "erro": None,
                    }
                )
            else:
                proc_entry["chamadas"] = collect_process_leaves(
                    url=purl,
                    proc_slug=pslug,
                    pdfs_dir=pdfs_dir,
                    old_cache=old_cache,
                    force=force,
                )

            processos_data.append(proc_entry)

    if not processos_data:
        raise RuntimeError(
            "Nenhum processo coletado (verifique a conexao com a internet). "
            "Cache e relatorios anteriores foram preservados."
        )

    result = {
        "fonte": BASE_URL,
        "fontes": SOURCES,
        "atualizado_em": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "processos": processos_data,
    }

    save_cache(cache_file, result)
    atualizar_revisao_gemini(out_dir, result)
    gerar_pdfs_corrigidos(out_dir, result, force=force)
    generate_markdown_reports(out_dir, result)
    generate_html_dashboard(out_dir, result)
    return result


def _call_gemini_json(api_key: str, prompt: str, retries: int = 3) -> Any:
    """Chama a API do Gemini (gemini-3.5-flash-lite) esperando retorno em JSON, com retry para 503/429."""
    import time
    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-3.5-flash-lite:generateContent?key={api_key}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            parts = (
                raw.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [])
            )
            txt = "".join(p.get("text", "") for p in parts).strip()
            return json.loads(txt)
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(3 * attempt)
    assert last_exc is not None
    raise last_exc


def atualizar_revisao_gemini(out_dir: Path, data: dict[str, Any]) -> dict[str, Any]:
    """
    Revisa erros de portugues e inconsistencias (datas/anos/series) via API do Gemini
    apenas para PDFs novos ou modificados (cache por hash SHA-256).
    Se GEMINI_API_KEY nao estiver configurada, preserva o cache existente sem erro.
    """
    rev_file = out_dir / "cache" / "revisao_portugues.json"
    rev: dict[str, Any] = {
        "atualizado_em": "",
        "modelo": "gemini-3.5-flash-lite",
        "erros_pagina": {"ebap": [], "graduacao": [], "sisu": []},
        "pdfs": {},
    }
    if rev_file.exists():
        try:
            loaded = json.loads(rev_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                rev.update(loaded)
        except Exception:
            pass

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        local_key_file = out_dir / "cache" / ".env_gemini"
        if local_key_file.exists():
            try:
                api_key = local_key_file.read_text(encoding="utf-8").strip()
            except Exception:
                api_key = ""
    if not api_key:
        return rev

    changed = False
    pdfs_cache = rev.setdefault("pdfs", {})
    nova_chamada_detectada = False

    for proc in data.get("processos", []):
        pname = proc.get("nome", "")
        cat_nome = proc.get("categoria_nome", "")
        for ch in proc.get("chamadas", []):
            cname = ch.get("nome", "")
            for inst in ch.get("instrucoes", []):
                url = inst.get("url", "")
                texto = (inst.get("texto") or "").strip()
                if not url or not texto:
                    continue
                # Regra: so chama a API do Gemini quando surgir uma NOVA chamada/instrucao ainda nao revisada
                if url in pdfs_cache:
                    continue
                nova_chamada_detectada = True
                h = hashlib.sha256(texto.encode("utf-8")).hexdigest()[:16]
                prompt = (
                    "Você é um revisor oficial de língua portuguesa (PT-BR) do DRCA/UFMG.\n"
                    f"Analise o texto extraído do PDF '{inst.get('titulo_link', '')}' "
                    f"do processo '{pname}' ({cat_nome} — {cname}).\n"
                    "Liste SOMENTE erros reais de português (ortografia, digitação, acentuação, "
                    "crase, concordância, regência, pontuação grave, palavras duplicadas) e "
                    "erros evidentes de copia-e-cola em datas, anos ou séries.\n"
                    "NÃO acuse siglas oficiais (UFMG, DRCA, EBAP, CP, Coltec, PEC-G, CEPE, SISU, "
                    "CRNM, CPF, PDF, IES, ABI) nem quebras de linha de PDF.\n"
                    'Retorne EXCLUSIVAMENTE um JSON no formato: '
                    '[{"pagina":"1","trecho":"...","erro_exato":["palavra_errada"],"tipo":"Concordância","sugestao":"...",'
                    '"substituicoes":[{"de":"trecho literal curto no PDF com erro","para":"mesmo trecho corrigido"}]}]. '
                    "Em 'tipo', use um rótulo curto (2 a 4 palavras, ex.: 'Ortografia', 'Concordância', 'Crase', 'Pontuação', 'Digitação'). "
                    "Em 'erro_exato', informe exatamente a(s) palavra(s) ou trecho(s) errado(s) dentro de 'trecho' para destaque em vermelho. "
                    "Em 'substituicoes', informe SOMENTE trechos literais curtos exatamente como aparecem no PDF e sua versão corrigida, "
                    "mantendo todo o resto do documento intacto. NUNCA altere endereços de URL/links (http://, https://, www.) nem e-mails em 'substituicoes'. Se não houver erros reais, retorne [].\n\n"
                    "TEXTO DO PDF:\n" + texto[:28000]
                )
                try:
                    erros = _call_gemini_json(api_key, prompt)
                    if isinstance(erros, list):
                        pdfs_cache[url] = {"hash": h, "erros": erros}
                        changed = True
                        print(f"[Gemini] Nova chamada revisada: {pname} / {cname} ({len(erros)} apontamentos)")
                except Exception as exc:
                    print(f"[Gemini] Aviso ao revisar {url}: {exc}")

    # Revisa titulos das paginas apenas se uma nova chamada tiver sido adicionada
    if nova_chamada_detectada:
        titles_by_cat: dict[str, list[str]] = {"ebap": [], "graduacao": [], "sisu": []}
        for proc in data.get("processos", []):
            cid = proc.get("categoria_id", "ebap")
            titles_by_cat.setdefault(cid, []).append(proc.get("nome", ""))
        titles_hash = hashlib.sha256(
            json.dumps(titles_by_cat, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        if rev.get("titles_hash") != titles_hash:
            prompt_t = (
                "Verifique erros reais de digitação ou português nos nomes dos processos seletivos "
                "listados nas páginas do DRCA/UFMG abaixo. Retorne EXCLUSIVAMENTE um JSON no formato "
                '{"ebap":[{"processo":"...","trecho":"...","tipo":"...","sugestao":"..."}],'
                '"graduacao":[...],"sisu":[...]}. Se uma categoria não tiver erros, retorne lista vazia.\n\n'
                + json.dumps(titles_by_cat, ensure_ascii=False, indent=2)
            )
            try:
                res_t = _call_gemini_json(api_key, prompt_t)
                if isinstance(res_t, dict):
                    rev["erros_pagina"] = {
                        "ebap": res_t.get("ebap", []) if isinstance(res_t.get("ebap"), list) else [],
                        "graduacao": res_t.get("graduacao", []) if isinstance(res_t.get("graduacao"), list) else [],
                        "sisu": res_t.get("sisu", []) if isinstance(res_t.get("sisu"), list) else [],
                    }
                    rev["titles_hash"] = titles_hash
                    changed = True
            except Exception as exc:
                print(f"[Gemini] Aviso ao revisar titulos das paginas: {exc}")

    if changed:
        rev["atualizado_em"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rev["modelo"] = "gemini-3.5-flash-lite"
        rev_file.parent.mkdir(parents=True, exist_ok=True)
        rev_file.write_text(json.dumps(rev, ensure_ascii=False, indent=2), encoding="utf-8")
    return rev


def _parse_page_spec(page_spec: Any, total_pages: int) -> list[int]:
    """Converte especificacao de pagina ('1', '2-3', '1–4') em indices 0-based."""
    s = str(page_spec or "").strip()
    nums = [int(n) for n in re.findall(r"\d+", s)]
    if not nums:
        return list(range(total_pages))
    if len(nums) >= 2 and any(sep in s for sep in ("-", "–", "—", " a ")):
        a, b = max(1, min(nums[0], total_pages)), max(1, min(nums[1], total_pages))
        if a <= b:
            return list(range(a - 1, b))
    pages = [n - 1 for n in nums if 1 <= n <= total_pages]
    return pages or list(range(total_pages))


def _load_original_pdf_bytes(out_dir: Path, inst: dict[str, Any]) -> bytes | None:
    """Localiza os bytes do PDF original (cache local ou download em memoria)."""
    local_raw = inst.get("arquivo_local") or ""
    if local_raw:
        local_name = Path(local_raw).name
        cand_in_out = out_dir / "cache" / "pdfs" / local_name
        if cand_in_out.exists():
            return cand_in_out.read_bytes()
        cand_raw = Path(local_raw)
        if cand_raw.exists():
            return cand_raw.read_bytes()
    url = inst.get("url") or ""
    if url:
        try:
            return fetch_bytes(url, timeout=30)
        except Exception as exc:
            print(f"[PDF Corrigido] Aviso ao baixar PDF original {url}: {exc}")
    return None


def _build_visual_lines(page: Any) -> list[float]:
    """Retorna as coordenadas Y centrais das linhas visuais de texto da pagina (1-based)."""
    ys: list[float] = []
    tdict = page.get_text("dict")
    for blk in tdict.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            txt = "".join(sp.get("text", "") for sp in ln.get("spans", [])).strip()
            if not txt:
                continue
            bbox = ln.get("bbox")
            if not bbox:
                continue
            cy = (bbox[1] + bbox[3]) / 2.0
            ys.append(cy)
    ys.sort()
    grouped: list[float] = []
    for y in ys:
        if not grouped or abs(y - grouped[-1]) > 4.5:
            grouped.append(y)
        else:
            grouped[-1] = (grouped[-1] + y) / 2.0
    return grouped


def _locate_error_lines(pdf_bytes: bytes, erros: list[dict[str, Any]]) -> bool:
    """
    Calcula o numero exato da(s) linha(s) visual(is) de cada erro no PDF original
    e grava em err['localizacao'] no formato '1 (linha 3)'.
    """
    import pymupdf

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)
    page_lines = [_build_visual_lines(doc[i]) for i in range(total_pages)]
    updated = False

    for err in erros:
        queries: list[str] = []
        for sub in err.get("substituicoes") or []:
            q = str(sub.get("de") or "").strip()
            if q:
                queries.append(q)
        if not queries:
            ee = err.get("erro_exato")
            if isinstance(ee, list):
                queries.extend(str(x).strip() for x in ee if str(x).strip())
            elif isinstance(ee, str) and ee.strip():
                queries.append(ee.strip())
        if not queries and err.get("trecho"):
            queries.append(str(err["trecho"]).strip()[:40])

        target_pages = _parse_page_spec(err.get("pagina"), total_pages)
        hits_by_page: dict[int, list[int]] = {}

        def _search_on_pages(pages_to_check: list[int]) -> None:
            for p_idx in pages_to_check:
                page = doc[p_idx]
                vlines = page_lines[p_idx]
                if not vlines:
                    continue
                for q in queries:
                    rects = page.search_for(q)
                    for r in rects:
                        if q.lower() == "email":
                            ctx_r = pymupdf.Rect(
                                max(0, r.x0 - 12), r.y0 - 1,
                                min(page.rect.width, r.x1 + 12), r.y1 + 1,
                            )
                            ctx_t = page.get_text("text", clip=ctx_r).lower()
                            if "e-mail" in ctx_t or "@" in ctx_t:
                                continue
                        cy = (r.y0 + r.y1) / 2.0
                        best_ln = min(range(len(vlines)), key=lambda i: abs(vlines[i] - cy)) + 1
                        lst = hits_by_page.setdefault(p_idx + 1, [])
                        if best_ln not in lst:
                            lst.append(best_ln)

        _search_on_pages(target_pages)
        if not hits_by_page and len(target_pages) < total_pages:
            _search_on_pages(list(range(total_pages)))

        if hits_by_page:
            parts: list[str] = []
            for pno in sorted(hits_by_page.keys()):
                lns = sorted(hits_by_page[pno])
                if len(lns) == 1:
                    parts.append(f"{pno} (linha {lns[0]})")
                elif len(lns) <= 3:
                    parts.append(f"{pno} (linhas {', '.join(str(x) for x in lns)})")
                else:
                    parts.append(f"{pno} (linhas {', '.join(str(x) for x in lns[:3])}...)")
            loc_str = ", ".join(parts) if len(parts) <= 2 else ", ".join(parts[:2]) + "..."
            if err.get("localizacao") != loc_str:
                err["localizacao"] = loc_str
                updated = True

    doc.close()
    return updated


def _apply_pdf_corrections(pdf_bytes: bytes, erros: list[dict[str, Any]], out_path: Path) -> int:
    """
    Aplica somente as substituicoes apontadas em um PDF usando realinhamento
    (reflow) por paragrafo/linha afetada via insert_htmlbox, eliminando buracos
    e sobreposicoes enquanto mantem brasao, tabelas, bordas e todo o restante intactos.
    """
    import html as _html
    import pymupdf

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)
    applied_count = 0

    # Agrupa substituicoes por pagina
    replacements_by_page: dict[int, list[tuple[str, str]]] = {}
    for err in erros:
        subs = err.get("substituicoes") or []
        if not subs:
            continue
        target_pages = _parse_page_spec(err.get("pagina"), total_pages)
        for sub in subs:
            de_txt = str(sub.get("de") or "").strip()
            para_txt = str(sub.get("para") or "").strip()
            if not de_txt or de_txt == para_txt:
                continue
            for p_idx in target_pages:
                pair = (de_txt, para_txt)
                lst = replacements_by_page.setdefault(p_idx, [])
                if pair not in lst:
                    lst.append(pair)

    def _split_block_into_paragraphs(lines: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Divide um bloco de texto em sub-paragrafos (respeitando bullets, espacos verticais e colunas)."""
        if not lines:
            return []
        # Se houver linhas na mesma coordenada Y (tabela multi-coluna), trata cada linha isoladamente
        for i in range(len(lines) - 1):
            y_a = lines[i]["bbox"][1]
            y_b = lines[i + 1]["bbox"][1]
            if abs(y_a - y_b) <= 3.0:
                return [[ln] for ln in lines]

        groups: list[list[dict[str, Any]]] = []
        cur: list[dict[str, Any]] = []
        for ln in lines:
            txt = "".join(sp.get("text", "") for sp in ln.get("spans", [])).strip()
            if not txt:
                continue
            if not cur:
                cur.append(ln)
                continue
            prev = cur[-1]
            prev_h = max(8.0, prev["bbox"][3] - prev["bbox"][1])
            v_gap = ln["bbox"][1] - prev["bbox"][3]
            starts_bullet = bool(re.match(r"^(?:[•●▪■◦\-–—*]|\d+(?:\.\d+)*\s*[\-–—.)])", txt))
            indent_jump = abs(ln["bbox"][0] - prev["bbox"][0]) > 14.0
            if starts_bullet or v_gap > prev_h * 0.65 or (indent_jump and len(cur) > 1):
                groups.append(cur)
                cur = [ln]
            else:
                cur.append(ln)
        if cur:
            groups.append(cur)
        return groups

    def _apply_subs_to_styled_text(
        text: str,
        styles: list[tuple[bool, bool, str]],
        sub_list: list[tuple[str, str]],
    ) -> tuple[str, list[tuple[bool, bool, str]], int]:
        hits = 0
        cur_txt = text
        cur_sty = list(styles)
        for de_txt, para_txt in sub_list:
            if de_txt.lower() == "email":
                pattern = re.compile(r"(?<![A-Za-zÀ-ÿ0-9\-])email(?![A-Za-zÀ-ÿ0-9\-@])", re.IGNORECASE)
                matches = list(pattern.finditer(cur_txt))
                if not matches:
                    continue
                for m in reversed(matches):
                    s, e = m.start(), m.end()
                    orig_word = cur_txt[s:e]
                    rep = para_txt.upper() if orig_word.isupper() else (para_txt.capitalize() if orig_word[0].isupper() else para_txt)
                    st = cur_sty[s] if s < len(cur_sty) else (False, False, "#000000")
                    cur_txt = cur_txt[:s] + rep + cur_txt[e:]
                    cur_sty = cur_sty[:s] + [st] * len(rep) + cur_sty[e:]
                    hits += 1
            else:
                # Permite casar espacos multiplos ou quebras de linha entre palavras
                parts = re.split(r"\s+", de_txt.strip())
                pat_str = r"\s+".join(re.escape(p) for p in parts if p)
                if not pat_str:
                    continue
                pattern = re.compile(pat_str, re.IGNORECASE)
                matches = list(pattern.finditer(cur_txt))
                if not matches:
                    continue
                for m in reversed(matches):
                    s, e = m.start(), m.end()
                    orig_chunk = cur_txt[s:e]
                    rep_chunk = para_txt.upper() if orig_chunk.isupper() else para_txt
                    st = cur_sty[s] if s < len(cur_sty) else (False, False, "#000000")
                    cur_txt = cur_txt[:s] + rep_chunk + cur_txt[e:]
                    cur_sty = cur_sty[:s] + [st] * len(rep_chunk) + cur_sty[e:]
                    hits += 1
        return cur_txt, cur_sty, hits

    def _styled_text_to_html(text: str, styles: list[tuple[bool, bool, str]]) -> str:
        if not text:
            return ""
        out_parts: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            st = styles[i] if i < len(styles) else (False, False, "#000000")
            j = i + 1
            while j < n and (styles[j] if j < len(styles) else st) == st:
                j += 1
            chunk = _html.escape(text[i:j])
            is_b, is_i, col = st
            if col and col.lower() != "#000000":
                chunk = f'<span style="color:{col};">{chunk}</span>'
            if is_i:
                chunk = f"<i>{chunk}</i>"
            if is_b:
                chunk = f"<b>{chunk}</b>"
            out_parts.append(chunk)
            i = j
        return "".join(out_parts)

    for p_idx, sub_list in replacements_by_page.items():
        page = doc[p_idx]
        tdict = page.get_text("dict")

        # Coleta todos os sub-paragrafos da pagina ordenados de cima para baixo
        all_paras: list[list[dict[str, Any]]] = []
        for blk in tdict.get("blocks", []):
            if blk.get("type") != 0:
                continue
            for grp in _split_block_into_paragraphs(blk.get("lines", [])):
                all_paras.append(grp)
        all_paras.sort(key=lambda g: (g[0]["bbox"][1], g[0]["bbox"][0]))

        pending_htmlboxes: list[dict[str, Any]] = []

        for idx_p, para_lines in enumerate(all_paras):
            # Detecta marcador de lista (bullet) isolado no inicio da 1a linha para preserva-lo intacto no PDF original
            _BULLET_GLYPHS = {"\uf0b7", "\uf0a7", "\uf0d8", "\uf0fc", "\u2022", "\u25aa", "\u25cf", "•", "▪", "➢", "", ""}
            skip_leading_bullet = False
            bullet_skip_x0: float | None = None
            first_spans = [sp for sp in para_lines[0].get("spans", []) if (sp.get("text") or "").strip()]
            if len(first_spans) >= 2:
                sp0_txt = (first_spans[0].get("text") or "").strip()
                if len(sp0_txt) <= 2 and any(ch in _BULLET_GLYPHS for ch in sp0_txt):
                    sp0_x1 = float(first_spans[0]["bbox"][2])
                    sp1_x0 = float(first_spans[1]["bbox"][0])
                    if sp1_x0 >= sp0_x1 + 2.0:
                        skip_leading_bullet = True
                        bullet_skip_x0 = sp1_x0

            # Reconstroi texto continuo + estilo caractere a caractere
            plain_chars: list[str] = []
            char_styles: list[tuple[bool, bool, str]] = []
            sizes: list[float] = []
            font_is_serif = False
            text_line_bboxes: list[tuple[float, float, float, float]] = []

            for ln_i, ln in enumerate(para_lines):
                if ln_i > 0 and plain_chars and not plain_chars[-1].isspace():
                    plain_chars.append(" ")
                    char_styles.append(char_styles[-1] if char_styles else (False, False, "#000000"))
                ln_sp_bboxes: list[tuple[float, float, float, float]] = []
                skipped_this_bullet = False
                for sp in ln.get("spans", []):
                    sp_txt = sp.get("text") or ""
                    if not sp_txt:
                        continue
                    if ln_i == 0 and skip_leading_bullet and not skipped_this_bullet:
                        if sp_txt.strip() and len(sp_txt.strip()) <= 2 and any(ch in _BULLET_GLYPHS for ch in sp_txt.strip()):
                            skipped_this_bullet = True
                            continue
                    # Normaliza glifos PUA de bullet caso aparecam inline
                    for bg in ("\uf0b7", "\uf0a7", "\uf0d8", "\uf0fc", ""):
                        if bg in sp_txt:
                            sp_txt = sp_txt.replace(bg, "•")
                    fsize = float(sp.get("size") or 10.5)
                    sizes.append(fsize)
                    fname_l = str(sp.get("font") or "").lower()
                    if "times" in fname_l or "serif" in fname_l or "georgia" in fname_l or "cambria" in fname_l:
                        font_is_serif = True
                    flags = int(sp.get("flags") or 0)
                    is_b = bool((flags & 16) or ("bold" in fname_l) or ("black" in fname_l))
                    is_i = bool((flags & 2) or ("italic" in fname_l) or ("oblique" in fname_l))
                    c_int = int(sp.get("color") or 0)
                    col_hex = f"#{(c_int >> 16) & 255:02x}{(c_int >> 8) & 255:02x}{c_int & 255:02x}"
                    st = (is_b, is_i, col_hex)
                    for ch in sp_txt:
                        plain_chars.append(ch)
                        char_styles.append(st)
                    ln_sp_bboxes.append(tuple(float(v) for v in sp["bbox"]))
                if ln_sp_bboxes:
                    text_line_bboxes.append((
                        min(b[0] for b in ln_sp_bboxes),
                        min(b[1] for b in ln_sp_bboxes),
                        max(b[2] for b in ln_sp_bboxes),
                        max(b[3] for b in ln_sp_bboxes),
                    ))

            orig_text = "".join(plain_chars)
            if not orig_text.strip() or not text_line_bboxes:
                continue

            new_text, new_styles, hits = _apply_subs_to_styled_text(orig_text, char_styles, sub_list)
            if hits == 0:
                continue

            applied_count += hits

            # Calcula bounding box exato do texto do paragrafo (preservando eventual bullet a esquerda)
            x0 = min(b[0] for b in text_line_bboxes)
            if skip_leading_bullet and bullet_skip_x0 is not None:
                x0 = min(x0, bullet_skip_x0)
            y0 = min(b[1] for b in text_line_bboxes)
            x1 = max(b[2] for b in text_line_bboxes)
            y1 = max(b[3] for b in text_line_bboxes)
            para_rect = pymupdf.Rect(x0, y0, x1, y1)

            # Espaco disponivel abaixo antes do proximo paragrafo
            next_y0 = page.rect.height - 36.0
            for nxt in all_paras[idx_p + 1:]:
                ny = nxt[0]["bbox"][1]
                if ny > y1 - 2.0:
                    next_y0 = ny - 1.5
                    break

            dom_size = sorted(sizes)[len(sizes) // 2] if sizes else 10.5
            if len(text_line_bboxes) >= 2:
                gaps = [text_line_bboxes[i + 1][1] - text_line_bboxes[i][1] for i in range(len(text_line_bboxes) - 1)]
                avg_step = sum(gaps) / len(gaps)
                line_height = max(1.12, min(1.55, avg_step / max(6.0, dom_size)))
            else:
                line_height = 1.22

            # Detecta alinhamento real (evita falso-positivo de centralizado em bullets recuados a esquerda)
            page_cx = page.rect.width / 2.0
            line_centers = [((b[0] + b[2]) / 2.0) for b in text_line_bboxes]
            same_left_margin = (
                len(text_line_bboxes) >= 2
                and all(abs(b[0] - x0) < 4.5 for b in text_line_bboxes)
            )
            max_line_w = max((b[2] - b[0]) for b in text_line_bboxes)
            first_alnum = next((ch for ch in orig_text.strip() if ch.isalnum()), "")
            looks_like_continuation = bool(orig_text.strip().startswith("(") or (first_alnum and first_alnum.islower()))
            is_centered = (
                not skip_leading_bullet
                and not same_left_margin
                and not looks_like_continuation
                and all(abs(c - page_cx) < 10.0 for c in line_centers)
                and x0 > 90.0
                and max_line_w < (page.rect.width * 0.58)
            )
            if is_centered:
                text_align = "center"
            elif len(text_line_bboxes) >= 2 and all(abs(b[2] - x1) < 8.0 for b in text_line_bboxes[:-1]):
                text_align = "justify"
            else:
                text_align = "left"

            # Se linha unica curta cresceu um pouco, aproveita largura disponivel ate a margem direita da pagina
            box_x1 = x1
            if len(text_line_bboxes) == 1 and not is_centered and len(new_text) > len(orig_text):
                box_x1 = min(page.rect.width - 36.0, max(x1 + 24.0, x1 * 1.05))
            box_y1 = min(next_y0, y1 + max(4.0, dom_size * 0.45))

            # Redige SOMENTE os glifos de texto (fill=False preserva 100% marca-texto amarelo, fundos coloridos e bordas!)
            redact_rect = pymupdf.Rect(x0 - 0.5, y0 - 0.6, x1 + 0.8, y1 + 0.6)
            page.add_redact_annot(redact_rect, fill=False)

            font_family = "Times, serif" if font_is_serif else "Helvetica, Arial, sans-serif"
            html_inner = _styled_text_to_html(new_text, new_styles)
            css = (
                f"p {{ margin: 0; padding: 0; font-family: {font_family}; "
                f"font-size: {dom_size:.2f}pt; line-height: {line_height:.2f}; "
                f"text-align: {text_align}; color: #000000; }}"
            )
            pending_htmlboxes.append({
                "rect": pymupdf.Rect(x0, y0 - 0.5, box_x1, box_y1),
                "orig_rect": para_rect,
                "shortened": len(new_text) < len(orig_text) - 1,
                "html": f"<p>{html_inner}</p>",
                "css": css,
            })

        if pending_htmlboxes:
            # Salva TODOS os links clicaveis da pagina antes de aplicar redacoes (apply_redactions apaga links!)
            saved_links: list[tuple[dict[str, Any], str]] = []
            for lnk in page.get_links():
                lrect = lnk.get("from")
                ltxt = ""
                if lrect:
                    try:
                        ltxt = clean_display_text(page.get_text("text", clip=lrect))
                    except Exception:
                        ltxt = ""
                saved_links.append((dict(lnk), ltxt))

            # Mapeia retangulos de marca-texto colorido (para nunca cobrir marca-texto ao aparar sublinhado residual)
            page_drawings = page.get_drawings()
            highlight_rects: list[pymupdf.Rect] = []
            underline_rects: list[pymupdf.Rect] = []
            for dr in page_drawings:
                dr_r = dr.get("rect")
                if not dr_r:
                    continue
                fill_c = dr.get("fill")
                if fill_c and len(fill_c) >= 3 and dr_r.height >= 6.0:
                    r_c, g_c, b_c = fill_c[0], fill_c[1], fill_c[2]
                    if not (r_c > 0.95 and g_c > 0.95 and b_c > 0.95):
                        highlight_rects.append(pymupdf.Rect(dr_r))
                if dr_r.height <= 2.2 and dr_r.width >= 18.0:
                    underline_rects.append(pymupdf.Rect(dr_r))

            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            )
            for item in pending_htmlboxes:
                page.insert_htmlbox(item["rect"], item["html"], css=item["css"])

                # Apara eventual sobra de sublinhado vetorial a direita quando o texto corrigido ficou mais curto
                if item.get("shortened") and underline_rects:
                    oreg = item["orig_rect"]
                    new_words = page.get_text("words", clip=item["rect"])
                    if new_words:
                        for ul_r in underline_rects:
                            if not ul_r.intersects(pymupdf.Rect(oreg.x0 - 2, oreg.y0 - 1, oreg.x1 + 2, oreg.y1 + 3)):
                                continue
                            # Pula se estiver sobre marca-texto colorido
                            if any(ul_r.intersects(hr) for hr in highlight_rects):
                                continue
                            # Encontra a maior coordenada x1 das palavras na linha exatamente acima deste sublinhado
                            line_w = [w for w in new_words if abs(w[3] - ul_r.y0) <= 6.0 and w[0] >= ul_r.x0 - 4.0]
                            if line_w:
                                max_wx1 = max(w[2] for w in line_w)
                                if ul_r.x1 > max_wx1 + 3.0:
                                    trim_r = pymupdf.Rect(max_wx1 + 1.0, ul_r.y0 - 1.0, ul_r.x1 + 1.2, ul_r.y1 + 1.0)
                                    page.draw_rect(trim_r, color=None, fill=(1, 1, 1))

            # Restaura todos os links que foram removidos durante a redacao, realinhando a area clicavel
            surviving = page.get_links()
            for orig_lnk, ltxt in saved_links:
                orig_rect = orig_lnk.get("from")
                orig_uri = orig_lnk.get("uri")
                still_there = any(
                    (s.get("uri") == orig_uri)
                    and s.get("from")
                    and orig_rect
                    and abs(s["from"].x0 - orig_rect.x0) < 2.0
                    and abs(s["from"].y0 - orig_rect.y0) < 2.0
                    for s in surviving
                )
                if still_there:
                    continue

                restored = dict(orig_lnk)
                restored.pop("xref", None)
                restored.pop("id", None)
                # Tenta localizar o texto clicavel exato na nova posicao apos o reflow
                if ltxt and orig_rect:
                    search_zone = pymupdf.Rect(
                        max(0, orig_rect.x0 - 80),
                        max(0, orig_rect.y0 - 24),
                        min(page.rect.width, orig_rect.x1 + 80),
                        min(page.rect.height, orig_rect.y1 + 24),
                    )
                    found_rects = page.search_for(ltxt, clip=search_zone)
                    if found_rects:
                        # Une retangulos se o link estiver na mesma linha
                        best_r = found_rects[0]
                        for fr in found_rects[1:]:
                            if abs(fr.y0 - best_r.y0) <= 3.0 and (fr.x0 - best_r.x1) <= 12.0:
                                best_r = best_r | fr
                        restored["from"] = best_r
                try:
                    page.insert_link(restored)
                except Exception:
                    pass

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path), garbage=3, deflate=True)
    doc.close()
    return applied_count


def gerar_pdfs_corrigidos(
    out_dir: Path, data: dict[str, Any], force: bool = False
) -> dict[str, Any]:
    """
    Gera PDFs corrigidos SOMENTE para instrucoes em PDF (nunca para erros de pagina),
    uma unica vez por instrucao/revisao, e empacota um .zip por setor.
    """
    import zipfile

    rev_file = out_dir / "cache" / "revisao_portugues.json"
    if not rev_file.exists():
        return {}
    try:
        rev = json.loads(rev_file.read_text(encoding="utf-8"))
    except Exception:
        return {}

    try:
        import pymupdf  # noqa: F401
    except ImportError:
        print("[PDF Corrigido] PyMuPDF nao instalado; pulando geracao de PDFs corrigidos.")
        return rev

    pdfs_cache = rev.setdefault("pdfs", {})
    corr_dir = out_dir / "pdfs_corrigidos"
    corr_dir.mkdir(parents=True, exist_ok=True)
    changed = False

    sector_pdfs: dict[str, list[Path]] = {"ebap": [], "graduacao": [], "sisu": []}

    for proc in data.get("processos", []):
        cat_id = proc.get("categoria_id", "ebap")
        for ch in proc.get("chamadas", []):
            for inst in ch.get("instrucoes", []):
                url = inst.get("url", "")
                if not url or url not in pdfs_cache:
                    continue
                rec = pdfs_cache[url]
                erros = rec.get("erros") or []
                has_subs = any(bool(e.get("substituicoes")) for e in erros)
                if not erros or not has_subs:
                    continue

                # Nome unico por chamada + hash curto da URL (evita 2a Chamada sobrescrever 1a Chamada)
                raw_stem = Path(urlparse(url).path).stem or slugify(inst.get("titulo_link", "instrucao"))
                safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_stem).strip("_") or "instrucao"
                ch_tag = slugify(ch.get("nome", ""))
                url_tag = hashlib.sha256(url.encode("utf-8")).hexdigest()[:6]
                corr_filename = (
                    f"{safe_stem}__{ch_tag}_{url_tag}_corrigido.pdf"
                    if ch_tag and ch_tag != "geral"
                    else f"{safe_stem}_{url_tag}_corrigido.pdf"
                )
                rel_path = f"pdfs_corrigidos/{corr_filename}"
                out_pdf = out_dir / rel_path

                subs_sig = json.dumps(
                    [e.get("substituicoes") or [] for e in erros],
                    ensure_ascii=False,
                    sort_keys=True,
                )
                corr_hash = hashlib.sha256(
                    f"v4-bullets-align-underline|{rec.get('hash', '')}|{subs_sig}".encode("utf-8")
                ).hexdigest()[:16]

                # Preenche numero exato da linha de cada erro se ainda nao estiver salvo
                needs_lines = any(not e.get("localizacao") for e in erros)
                pdf_bytes: bytes | None = None
                if needs_lines:
                    pdf_bytes = _load_original_pdf_bytes(out_dir, inst)
                    if pdf_bytes:
                        try:
                            if _locate_error_lines(pdf_bytes, erros):
                                changed = True
                        except Exception as exc:
                            print(f"[PDF Corrigido] Aviso ao localizar linhas de {corr_filename}: {exc}")

                # Regra: gera apenas uma vez por instrucao (nao refaz se ja existe com o mesmo hash)
                if not force and out_pdf.exists() and rec.get("corrigido_hash") == corr_hash:
                    if rec.get("pdf_corrigido") != rel_path:
                        rec["pdf_corrigido"] = rel_path
                        changed = True
                    sector_pdfs.setdefault(cat_id, []).append(out_pdf)
                    continue

                if pdf_bytes is None:
                    pdf_bytes = _load_original_pdf_bytes(out_dir, inst)
                if not pdf_bytes:
                    continue
                try:
                    cnt = _apply_pdf_corrections(pdf_bytes, erros, out_pdf)
                    rec["pdf_corrigido"] = rel_path
                    rec["corrigido_hash"] = corr_hash
                    rec["corrigido_substituicoes"] = cnt
                    changed = True
                    sector_pdfs.setdefault(cat_id, []).append(out_pdf)
                    print(f"[PDF Corrigido] Gerado: {corr_filename} ({cnt} substituicoes aplicadas)")
                except Exception as exc:
                    print(f"[PDF Corrigido] Erro ao gerar {corr_filename}: {exc}")

    # Gera um ZIP por setor contendo apenas os PDFs corrigidos das instrucoes daquele setor
    zips_map = rev.setdefault("zips_corrigidos", {})
    for cat_id, pdf_list in sector_pdfs.items():
        unique_pdfs = list(dict.fromkeys(p for p in pdf_list if p.exists()))
        zip_rel = f"pdfs_corrigidos/pdfs_corrigidos_{cat_id}.zip"
        zip_path = out_dir / zip_rel
        if not unique_pdfs:
            if cat_id in zips_map:
                zips_map.pop(cat_id, None)
                changed = True
            continue
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for p in unique_pdfs:
                zf.write(p, arcname=p.name)
        if zips_map.get(cat_id) != zip_rel:
            zips_map[cat_id] = zip_rel
            changed = True

    if changed:
        rev_file.write_text(json.dumps(rev, ensure_ascii=False, indent=2), encoding="utf-8")
    return rev


def alpha_sort_key(nome: str) -> str:
    """Chave alfabetica limpa (corrigindo typos do site da UFMG como 'pedagaogico' e 'vestibuar')."""
    norm = normalize_text(nome)
    norm = norm.replace("pedagaogico", "pedagogico").replace("vestibuar", "vestibular")
    return norm


def process_sort_key(proc: dict[str, Any]) -> tuple[int, str]:
    """
    Ordena processos seletivos dentro de cada categoria:
    1) Primeiro os que possuem informacao/instrucao (PDF) em ordem alfabetica
    2) Depois os que possuem previsao de publicacao em ordem alfabetica
    3) Por ultimo os ainda nao publicados (sem instrucao) em ordem alfabetica
    Quando todos tiverem instrucao, ficam todos em ordem alfabetica.
    """
    chamadas = proc.get("chamadas", [])
    has_pdf = any(c.get("instrucoes") for c in chamadas)
    has_prev = any(
        c.get("previsoes_publicacao") or c.get("status") not in ("nao_publicado", "")
        for c in chamadas
    )
    if has_pdf:
        rank = 0
    elif has_prev:
        rank = 1
    else:
        rank = 2
    return (rank, alpha_sort_key(proc.get("nome", "")))


def generate_markdown_reports(out_dir: Path, data: dict[str, Any]) -> None:
    """
    Gera relatorios separados para EBAP e Graduacao:
    - RESUMO_EBAP.md e processos/ebap/*.md
    - RESUMO_GRADUACAO.md e processos/graduacao/*.md
    - RESUMO_GERAL.md (com duas secoes/tabelas separadas)
    """
    atualizado_em = data.get("atualizado_em", "")
    atualizado_br = atualizado_em
    try:
        dt_upd = datetime.strptime(atualizado_em[:19], "%Y-%m-%d %H:%M:%S")
        atualizado_br = dt_upd.strftime("%d/%m/%Y às %H:%M:%S")
    except Exception:
        pass
    rows_by_cat: dict[str, list[str]] = {"ebap": [], "graduacao": []}

    table_header = [
        "| Processo Seletivo | Chamada / Etapa | Status | Registro Online / Previsões | Próxima Chamada | Relatório |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    ordered_processos = sorted(
        data.get("processos", []),
        key=lambda p: (0 if p.get("categoria_id", "ebap") == "ebap" else 1, process_sort_key(p)),
    )

    for proc in ordered_processos:
        cat_id = proc.get("categoria_id", "ebap")
        cat_nome = proc.get("categoria_nome", "Educação Básica (EBAP)")
        pname = proc["nome"]
        pslug = proc["slug"]
        # Remove prefixo redundante do nome do arquivo dentro da subpasta da categoria
        file_slug = re.sub(rf"^{re.escape(cat_id)}-", "", pslug)
        purl = proc.get("url")

        cat_proc_dir = out_dir / "processos" / cat_id
        cat_proc_dir.mkdir(parents=True, exist_ok=True)
        proc_md_rel = f"processos/{cat_id}/{file_slug}.md"
        proc_md_path = cat_proc_dir / f"{file_slug}.md"

        plines: list[str] = [
            f"# {pname}",
            "",
            f"- **Categoria:** {cat_nome}",
            f"- **Página do processo:** {purl or 'Ainda não publicada (link em cinza)'}",
            f"- **Última atualização:** {atualizado_em}",
            f"- **Total de chamadas/etapas encontradas:** {len(proc.get('chamadas', []))}",
            "",
            "---",
            "",
        ]

        chamadas = proc.get("chamadas", [])
        if not chamadas:
            plines.append("_Nenhuma chamada encontrada no momento._\n")
            rows_by_cat.setdefault(cat_id, []).append(
                f"| {pname} | — | Nenhuma chamada | — | — | [{file_slug}.md](./{proc_md_rel}) |"
            )
        else:
            for cham in chamadas:
                cname = cham["nome"]
                instrucoes = cham.get("instrucoes", [])
                previsoes = cham.get("previsoes_publicacao", [])

                plines.append(f"## {cname}")
                plines.append("")
                plines.append(f"- **Página:** {cham['url']}")

                if cham.get("status") == "nao_publicado":
                    plines.append("- **Status:** Ainda não publicado (link em cinza, sem previsão informada)")
                    plines.append("")
                    plines.append("---")
                    plines.append("")
                    rows_by_cat.setdefault(cat_id, []).append(
                        f"| {pname} | — | Não publicado (sem previsão) | — | — | [{file_slug}.md](./{proc_md_rel}) |"
                    )
                    continue

                if not instrucoes:
                    status_label = "Aguardando publicação"
                    if cham.get("aviso_pagina"):
                        status_label = f"Aguardando ({cham['aviso_pagina']})"
                    elif cham.get("erro"):
                        status_label = f"Erro: {cham['erro']}"

                    plines.append(f"- **Status:** {status_label}")
                    plines.append("")

                    if previsoes:
                        plines.append("### Previsões de publicação na página")
                        plines.append("")
                        plines.append("| Tópico | Previsão de publicação | Link |")
                        plines.append("| :--- | :--- | :--- |")
                        for prev in previsoes:
                            link_col = (
                                f"[Acessar]({prev['url']})"
                                if prev.get("url")
                                else "Inacessível (aguardando publicação)"
                            )
                            plines.append(
                                f"| {prev['nome']} | {prev['previsao']} | {link_col} |"
                            )
                        plines.append("")

                    plines.append("---")
                    plines.append("")

                    prev_resumo = "; ".join(
                        f"{p['nome']}: {p['previsao']}" for p in previsoes[:2]
                    )
                    if len(previsoes) > 2:
                        prev_resumo += f" (+{len(previsoes) - 2})"
                    rows_by_cat.setdefault(cat_id, []).append(
                        f"| {pname} | {cname} | {status_label} | {prev_resumo or '—'} | — | [{file_slug}.md](./{proc_md_rel}) |"
                    )
                    continue

                reg_resumo_tabela = "—"
                prox_chamada_tabela = "—"

                for inst in instrucoes:
                    est = inst.get("estruturado") or extract_structured_info(
                        inst.get("texto", "")
                    )
                    reg = est.get("registro_online") or {}
                    agenda = est.get("agenda") or []
                    docs = est.get("documentos_obrigatorios") or []
                    prox = est.get("proxima_chamada")

                    plines.append(
                        f"- **PDF ({inst['titulo_link']}):** [{inst['titulo_link']}]({inst['url']}) ({inst.get('num_paginas', '?')} pág.)"
                    )
                    plines.append("")

                    # 1. Prazo Registro Online
                    plines.append("### 1. Prazos do Registro Acadêmico Online")
                    if reg.get("resumo"):
                        plines.append(f"- **Período:** {reg['resumo']}")
                        reg_resumo_tabela = reg["resumo"]
                    else:
                        plines.append("- _Não identificado automaticamente (ver texto integral)._")
                    plines.append("")

                    # 2. Agenda / Cronograma
                    plines.append("### 2. Agenda / Cronograma")
                    if agenda:
                        has_mes = any(item.get("mes") for item in agenda)
                        plines.append("")
                        if has_mes:
                            plines.append("| Mês | Datas | Atividade |")
                            plines.append("| :--- | :--- | :--- |")
                            for item in agenda:
                                plines.append(
                                    f"| {item['mes']} | {item['datas']} | {item['atividade']} |"
                                )
                        else:
                            plines.append("| Data | Atividade |")
                            plines.append("| :--- | :--- |")
                            for item in agenda:
                                plines.append(
                                    f"| {item['datas']} | {item['atividade']} |"
                                )
                    else:
                        plines.append("- _Agenda não identificada automaticamente._")
                    plines.append("")

                    # 3. Documentos Obrigatorios
                    plines.append("### 3. Documentos Obrigatórios")
                    if docs:
                        for grp in docs:
                            if len(docs) > 1 or grp["grupo"] != "Documentação geral":
                                plines.append(f"\n**{grp['grupo']}:**")
                            for doc_item in grp["itens"]:
                                plines.append(f"- {doc_item}")
                    else:
                        plines.append("- _Lista de documentos não identificada automaticamente._")
                    plines.append("")

                    # 4. Previsao da Proxima Chamada
                    plines.append("### 4. Previsão da Próxima Chamada")
                    if prox:
                        plines.append(f"- {prox}")
                        prox_chamada_tabela = prox
                    else:
                        plines.append("- _Não informada neste PDF._")
                    plines.append("")

                    # 5. Previsoes de publicacao na pagina (se houver)
                    if previsoes:
                        plines.append("### 5. Previsões de Publicação na Página")
                        plines.append("")
                        plines.append("| Tópico | Previsão de publicação | Link |")
                        plines.append("| :--- | :--- | :--- |")
                        for prev in previsoes:
                            link_col = (
                                f"[Acessar]({prev['url']})"
                                if prev.get("url")
                                else "Inacessível (aguardando publicação)"
                            )
                            plines.append(
                                f"| {prev['nome']} | {prev['previsao']} | {link_col} |"
                            )
                        plines.append("")

                    # Texto integral recolhido
                    plines.append("<details>")
                    plines.append("<summary>Ver texto integral do PDF</summary>")
                    plines.append("")
                    plines.append(inst.get("texto", "_(Sem texto extraído)_"))
                    plines.append("")
                    plines.append("</details>")
                    plines.append("")

                plines.append("---")
                plines.append("")

                rows_by_cat.setdefault(cat_id, []).append(
                    f"| {pname} | {cname} | Disponível ({len(instrucoes)} PDF) | {reg_resumo_tabela} | {prox_chamada_tabela} | [{file_slug}.md](./{proc_md_rel}) |"
                )

        proc_md_path.write_text("\n".join(plines), encoding="utf-8")

    # Resumo separado: EBAP
    ebap_md = [
        "# Processos Seletivos — Educação Básica (EBAP / DRCA-UFMG)",
        "",
        "- **Fonte:** https://www.ufmg.br/drca/educacao-basica-ebap/",
        f"- **Última atualização:** {atualizado_em}",
        "- **Painel Visual Interativo:** [painel_ebap.html](./painel_ebap.html)",
        "",
        *table_header,
        *rows_by_cat.get("ebap", []),
        "",
    ]
    (out_dir / "RESUMO_EBAP.md").write_text("\n".join(ebap_md), encoding="utf-8")

    # Resumo separado: Graduacao
    grad_md = [
        "# Processos Seletivos — Graduação (DRCA / UFMG)",
        "",
        "- **Fonte:** https://www.ufmg.br/drca/graduacao/",
        f"- **Última atualização:** {atualizado_em}",
        "- **Painel Visual Interativo:** [painel_ebap.html](./painel_ebap.html)",
        "",
        *table_header,
        *rows_by_cat.get("graduacao", []),
        "",
    ]
    (out_dir / "RESUMO_GRADUACAO.md").write_text("\n".join(grad_md), encoding="utf-8")

    # Resumo Geral com duas secoes distintas
    geral_md = [
        "# Relatório Geral — Processos Seletivos DRCA / UFMG",
        "",
        f"- **Última atualização:** {atualizado_em}",
        "- **Painel Visual Interativo:** [painel_ebap.html](./painel_ebap.html)",
        "- **Resumos separados:** [RESUMO_EBAP.md](./RESUMO_EBAP.md) | [RESUMO_GRADUACAO.md](./RESUMO_GRADUACAO.md)",
        "",
        "## Educação Básica (EBAP)",
        "",
        *table_header,
        *rows_by_cat.get("ebap", []),
        "",
        "## Graduação",
        "",
        *table_header,
        *rows_by_cat.get("graduacao", []),
        "",
    ]
    (out_dir / "RESUMO_GERAL.md").write_text("\n".join(geral_md), encoding="utf-8")
    print(f"\nRelatorios Markdown separados gerados em: {out_dir}")


MONTHS_PT = {
    "janeiro": 1,
    "fevereiro": 2,
    "marco": 3,
    "março": 3,
    "abril": 4,
    "maio": 5,
    "junho": 6,
    "julho": 7,
    "agosto": 8,
    "setembro": 9,
    "outubro": 10,
    "novembro": 11,
    "dezembro": 12,
}


def parse_last_date_in_str(text: str, default_year: int | None = None, default_month: int | None = None) -> date | None:
    """Retorna a maior data (date) encontrada em um texto (DD/MM/AAAA, 'DD de mes de AAAA' ou dia+mes)."""
    if not text:
        return None
    found: list[date] = []

    # 1. DD/MM/AAAA
    for d_s, m_s, y_s in re.findall(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b", text):
        try:
            y = int(y_s)
            if y < 100:
                y += 2000
            found.append(date(y, int(m_s), int(d_s)))
        except ValueError:
            pass

    # 2. DD de <mes> de AAAA
    for d_s, m_name, y_s in re.findall(
        r"\b(\d{1,2})\s+de\s+(janeiro|fevereiro|mar[çc]o|abril|maio|junho|"
        r"julho|agosto|setembro|outubro|novembro|dezembro)\s+de\s+(\d{4})\b",
        text,
        flags=re.IGNORECASE,
    ):
        m_num = MONTHS_PT.get(normalize_text(m_name))
        if m_num:
            try:
                found.append(date(int(y_s), m_num, int(d_s)))
            except ValueError:
                pass

    # 3. Apenas dia(s) com mes e ano de contexto (ex: Agenda "Dezembro" | "02 A 04")
    if not found and default_year and default_month:
        days = [int(x) for x in re.findall(r"\b(\d{1,2})\b", text) if 1 <= int(x) <= 31]
        if days:
            try:
                found.append(date(default_year, default_month, max(days)))
            except ValueError:
                pass

    return max(found) if found else None


def evaluate_chamada_deadline(cham: dict[str, Any], today: date) -> tuple[bool, date | None]:
    """
    Avalia se o prazo de uma chamada ja passou (comparado a `today`),
    considerando EXCLUSIVAMENTE o prazo do Registro Academico (e nao de matricula).
    Retorna (prazo_encerrado, data_limite_registro).
    """
    instrucoes = cham.get("instrucoes", [])
    if not instrucoes:
        return (False, None)

    registro_dates: list[date] = []
    has_tbd = False

    for inst in instrucoes:
        texto = inst.get("texto", "")
        est = inst.get("estruturado") or extract_structured_info(texto)
        reg = est.get("registro_online") or {}
        agenda = est.get("agenda") or []

        # 1. Prioridade maxima: data final explicita do Registro Academico Online
        reg_dt = parse_last_date_in_str(reg.get("fim") or reg.get("resumo") or "")
        if reg_dt:
            registro_dates.append(reg_dt)
            continue

        # 2. Fallback (ex.: PEC-G): linhas do Cronograma/Agenda referentes a Registro / Documentacao de registro
        # (exclui linhas de matricula ou envio/entrega de comprovante)
        for it in agenda:
            act_norm = normalize_text(it.get("atividade", ""))
            datas_str = it.get("datas", "")
            is_comprovante_ou_matricula = (
                "comprovante" in act_norm
                or ("matricula" in act_norm and "registro" not in act_norm)
            )
            is_registro = (
                "registro" in act_norm
                or "encaminhamento da documentacao" in act_norm
                or "apresentacao, por e-mail, dos documentos" in act_norm
            )
            if not is_registro or is_comprovante_ou_matricula:
                continue

            if "divulgada" in normalize_text(datas_str):
                has_tbd = True
                continue
            m_num = MONTHS_PT.get(normalize_text(it.get("mes", "")))
            d_item = parse_last_date_in_str(datas_str, default_month=m_num)
            if d_item:
                registro_dates.append(d_item)

    if has_tbd or not registro_dates:
        return (False, max(registro_dates) if registro_dates else None)

    max_dt = max(registro_dates)
    return (max_dt < today, max_dt)


def generate_html_dashboard(out_dir: Path, data: dict[str, Any]) -> None:
    """
    Gera o Painel HTML Interativo local (painel_ebap.html) com EBAP + Graduacao.
    Layout por Processo Seletivo:
      1) Documentos Obrigatorios fixos no topo (uma unica vez por processo)
      2) Abaixo, os blocos individuais de cada Chamada (so com datas/cronograma/previsoes)
    """
    esc = html_lib.escape
    processos = sorted(
        data.get("processos", []),
        key=lambda p: (0 if p.get("categoria_id", "ebap") == "ebap" else 1, process_sort_key(p)),
    )
    atualizado_em = data.get("atualizado_em", "")
    atualizado_br = atualizado_em
    try:
        dt_upd = datetime.strptime(atualizado_em[:19], "%Y-%m-%d %H:%M:%S")
        atualizado_br = dt_upd.strftime("%d/%m/%Y às %H:%M:%S")
    except Exception:
        pass
    today = date.today()

    total_proc = len(processos)
    total_disp = 0
    total_encerrado = 0
    total_prev = 0
    total_nao_pub = 0
    for p in processos:
        for c in p.get("chamadas", []):
            if c.get("status") == "nao_publicado":
                total_nao_pub += 1
            elif c.get("instrucoes"):
                is_exp, _ = evaluate_chamada_deadline(c, today)
                if is_exp:
                    total_encerrado += 1
                else:
                    total_disp += 1
            else:
                total_prev += 1

    def render_previsoes_rows(previsoes_list: list[dict[str, Any]], empty_label: str) -> str:
        rows_out = []
        for p in previsoes_list:
            if p.get("url"):
                link_html = f'<a href="{esc(p["url"])}" target="_blank">Acessar</a>'
            else:
                link_html = f'<span class="muted">{esc(empty_label)}</span>'
            rows_out.append(
                f"<tr><td>{esc(p['nome'])}</td>"
                f"<td><span class='date-chip'>{esc(p['previsao'])}</span></td>"
                f"<td>{link_html}</td></tr>"
            )
        return "".join(rows_out)

    def render_docs_box(docs_groups: list[dict[str, Any]]) -> str:
        if not docs_groups:
            return ""
        doc_html_parts = []
        for grp in docs_groups:
            if len(docs_groups) > 1 or grp["grupo"] != "Documentação geral":
                doc_html_parts.append(
                    f"<div class='doc-group-title'>{esc(grp['grupo'])}</div>"
                )
            lis = "".join(f"<li>{esc(d)}</li>" for d in grp["itens"])
            doc_html_parts.append(f"<ul class='doc-list'>{lis}</ul>")
        return f"""
        <div class="section-box docs-fixed-box">
          <div class="section-title">📎 Documentos Obrigatórios <span class="fixed-hint">(fixos para todas as chamadas)</span></div>
          {"".join(doc_html_parts)}
        </div>
        """

    # Botoes de filtro em ordem alfabetica real com numeracao (1 - ..., 2 - ...) dentro de cada categoria
    ebap_procs_alpha = sorted(
        [p for p in processos if p.get("categoria_id", "ebap") == "ebap"],
        key=lambda p: alpha_sort_key(p["nome"]),
    )
    grad_procs_alpha = sorted(
        [p for p in processos if p.get("categoria_id") == "graduacao"],
        key=lambda p: alpha_sort_key(p["nome"]),
    )
    sisu_procs_alpha = sorted(
        [p for p in processos if p.get("categoria_id") == "sisu"],
        key=lambda p: alpha_sort_key(p["nome"]),
    )
    ebap_pills = [
        f'<button class="pill" data-filter="{esc(proc["slug"])}" data-cat="ebap">'
        f'<span class="pill-num">{idx}</span><span class="pill-label">{esc(proc["nome"])}</span></button>'
        for idx, proc in enumerate(ebap_procs_alpha, start=1)
    ]
    grad_pills = [
        f'<button class="pill" data-filter="{esc(proc["slug"])}" data-cat="graduacao">'
        f'<span class="pill-num">{idx}</span><span class="pill-label">{esc(proc["nome"])}</span></button>'
        for idx, proc in enumerate(grad_procs_alpha, start=1)
    ]
    sisu_pills = [
        f'<button class="pill" data-filter="{esc(proc["slug"])}" data-cat="sisu">'
        f'<span class="pill-num">{idx}</span><span class="pill-label">{esc(proc["nome"])}</span></button>'
        for idx, proc in enumerate(sisu_procs_alpha, start=1)
    ]
    sisu_pills_html = (
        "".join(sisu_pills)
        if sisu_pills
        else '<span class="sisu-empty-note">Processos seletivos do SISU serão adicionados em breve.</span>'
    )

    cards_by_cat: dict[str, list[str]] = {"ebap": [], "graduacao": [], "sisu": []}
    for proc in processos:
        cat_id = proc.get("categoria_id", "ebap")
        cat_nome = proc.get("categoria_nome", "Educação Básica (EBAP)")
        pslug = proc["slug"]
        pname = proc["nome"]
        chamadas = proc.get("chamadas", [])

        cat_tag = (
            '<span class="cat-tag cat-ebap">EBAP</span>'
            if cat_id == "ebap"
            else '<span class="cat-tag cat-grad">Graduação</span>'
        )

        # Processo ainda nao publicado (link em cinza)
        is_all_unpub = bool(chamadas) and all(c.get("status") == "nao_publicado" for c in chamadas)
        if is_all_unpub:
            curl = chamadas[0]["url"]
            cards_by_cat.setdefault(cat_id, []).append(
                f"""
                <article class="chamada-card card-unpublished" data-cat="{esc(cat_id)}" data-processo="{esc(pslug)}" data-proc-name="{esc(pname)}" data-status="nao_publicado">
                  <div class="chamada-header">
                    <div>
                      <div class="eyebrow-row">{cat_tag}<span class="proc-eyebrow">{esc(cat_nome)}</span></div>
                      <h3>{esc(pname)}</h3>
                    </div>
                    <span class="badge badge-gray">Não publicado (sem previsão)</span>
                  </div>
                  <div class="chamada-body">
                    <p class="muted" style="margin:0;">
                      Este processo seletivo está listado em cinza na página do DRCA e ainda não possui link clicável nem previsão de publicação divulgada.
                      &nbsp;<a href="{esc(curl)}" target="_blank">Ver página de {esc(cat_nome)}</a>
                    </p>
                  </div>
                </article>
                """
            )
            continue

        # Extrai a lista de Documentos Obrigatorios uma unica vez para ficar fixa no topo do Processo
        fixed_docs: list[dict[str, Any]] = []
        for cham in chamadas:
            for inst in cham.get("instrucoes", []):
                est = inst.get("estruturado") or extract_structured_info(inst.get("texto", ""))
                if est.get("documentos_obrigatorios"):
                    fixed_docs = est["documentos_obrigatorios"]
                    break
            if fixed_docs:
                break

        # Monta os blocos de cada chamada (somente o que muda entre chamadas: datas/cronograma/previsoes)
        chamada_blocks_html: list[str] = []
        chamada_meta_list: list[dict[str, Any]] = []
        proc_statuses: set[str] = set()

        for cham_idx, cham in enumerate(chamadas):
            cname = cham["nome"]
            curl = cham["url"]
            instrucoes = cham.get("instrucoes", [])
            previsoes = cham.get("previsoes_publicacao", [])
            cham_expired, cham_deadline = evaluate_chamada_deadline(cham, today)
            deadline_attr = f' data-deadline="{cham_deadline.isoformat()}"' if cham_deadline else ""
            deadline_br_attr = f' data-deadline-br="{cham_deadline.strftime("%d/%m/%Y")}"' if cham_deadline else ""
            aviso_attr = f' data-aviso="{esc(cham.get("aviso_pagina") or "")}"' if cham.get("aviso_pagina") else ""

            if instrucoes:
                if cham_expired:
                    c_status = "encerrado"
                    c_badge = f'<span class="badge badge-expired">Prazo Encerrado ({cham_deadline.strftime("%d/%m/%Y")})</span>'
                    c_block_cls = "chamada-subcard subcard-expired"
                else:
                    c_status = "disponivel"
                    if cham_deadline:
                        c_badge = f'<span class="badge badge-ok">Registro até {cham_deadline.strftime("%d/%m/%Y")}</span>'
                    else:
                        c_badge = f'<span class="badge badge-ok">Instrução Disponível ({len(instrucoes)} PDF)</span>'
                    c_block_cls = "chamada-subcard subcard-active"
            else:
                c_status = "previsao"
                aviso = cham.get("aviso_pagina") or "Aguardando publicação"
                c_badge = f'<span class="badge badge-wait">{esc(aviso)}</span>'
                c_block_cls = "chamada-subcard subcard-wait"

            proc_statuses.add(c_status)
            sub_parts: list[str] = []

            if instrucoes:
                for idx_inst, inst in enumerate(instrucoes, start=1):
                    est = inst.get("estruturado") or extract_structured_info(inst.get("texto", ""))
                    reg = est.get("registro_online") or {}
                    agenda = est.get("agenda") or []
                    prox = est.get("proxima_chamada")

                    if len(instrucoes) > 1:
                        sub_parts.append(
                            f'<div class="pdf-subdivider">📄 Documento {idx_inst}: {esc(inst["titulo_link"])}</div>'
                        )

                    # Prazo Registro Online
                    reg_end_dt = parse_last_date_in_str(reg.get("fim") or reg.get("resumo") or "")
                    reg_expired = bool(reg_end_dt and reg_end_dt < today)
                    reg_box_cls = "section-box expired-box" if reg_expired else "section-box highlight-box"
                    reg_end_attr = f' data-deadline="{reg_end_dt.isoformat()}"' if reg_end_dt else ""
                    if reg.get("resumo"):
                        exp_tag = ' <span class="inline-expired-tag">Prazo encerrado</span>' if reg_expired else ""
                        sub_parts.append(
                            f"""
                            <div class="{reg_box_cls}"{reg_end_attr}>
                              <div class="section-title">📅 Prazos do Registro Acadêmico Online{exp_tag}</div>
                              <p class="reg-text">{esc(reg["resumo"])}</p>
                            </div>
                            """
                        )

                    # Cronograma / Agenda (com tracos grossos)
                    if agenda:
                        ref_year_ag = reg_end_dt.year if reg_end_dt else None
                        has_mes = any(it.get("mes") for it in agenda)

                        def _row_start_end_dates(
                            d_str: str, d_year: int | None, d_month: int | None
                        ) -> tuple[date | None, date | None]:
                            end_d = parse_last_date_in_str(d_str, default_year=d_year, default_month=d_month)
                            # Tenta extrair a primeira data do intervalo (ex: "14/01/2027 a 19/01/2027" ou "02 a 04")
                            start_d = end_d
                            parts_d = re.split(r"\s+(?:a|à|e|at[ée]|-|–)\s+", d_str.strip(), maxsplit=1, flags=re.IGNORECASE)
                            if len(parts_d) == 2:
                                cand_s = parse_last_date_in_str(
                                    parts_d[0],
                                    default_year=(end_d.year if end_d else d_year),
                                    default_month=(end_d.month if end_d else d_month),
                                )
                                if cand_s:
                                    start_d = cand_s
                            # Corrige erro de digitacao de ano da UFMG apenas no calculo de cor
                            # (ex: "25/01/2026" no meio de uma agenda de 2027) mantendo o texto original literal
                            if d_year and end_d and end_d.year < d_year and end_d.month <= 6:
                                try:
                                    end_d = end_d.replace(year=d_year)
                                    if start_d and start_d.year < d_year:
                                        start_d = start_d.replace(year=d_year)
                                except ValueError:
                                    pass
                            return start_d, end_d

                        if has_mes:
                            thead = "<tr><th>Mês</th><th>Datas</th><th>Atividade</th></tr>"
                            row_items = []
                            for it in agenda:
                                m_num = MONTHS_PT.get(normalize_text(it.get("mes", "")))
                                row_start, row_dt = _row_start_end_dates(it["datas"], ref_year_ag, m_num)
                                if row_dt and row_dt < today:
                                    r_cls = ' class="row-expired"'
                                elif row_start and row_dt and row_start <= today <= row_dt:
                                    r_cls = ' class="row-today"'
                                else:
                                    r_cls = ""
                                r_attr = ""
                                if row_start:
                                    r_attr += f' data-start="{row_start.isoformat()}"'
                                if row_dt:
                                    r_attr += f' data-deadline="{row_dt.isoformat()}"'
                                row_items.append(
                                    f"<tr{r_cls}{r_attr}><td class='col-mes'>{esc(it['mes'])}</td>"
                                    f"<td class='col-data'>{esc(it['datas'])}</td>"
                                    f"<td>{esc(it['atividade'])}</td></tr>"
                                )
                            rows = "".join(row_items)
                        else:
                            thead = "<tr><th>Data</th><th>Atividade</th></tr>"
                            row_items = []
                            for it in agenda:
                                row_start, row_dt = _row_start_end_dates(it["datas"], ref_year_ag, None)
                                if row_dt and row_dt < today:
                                    r_cls = ' class="row-expired"'
                                elif row_start and row_dt and row_start <= today <= row_dt:
                                    r_cls = ' class="row-today"'
                                else:
                                    r_cls = ""
                                r_attr = ""
                                if row_start:
                                    r_attr += f' data-start="{row_start.isoformat()}"'
                                if row_dt:
                                    r_attr += f' data-deadline="{row_dt.isoformat()}"'
                                row_items.append(
                                    f"<tr{r_cls}{r_attr}><td class='col-data-wide'>{esc(it['datas'])}</td>"
                                    f"<td>{esc(it['atividade'])}</td></tr>"
                                )
                            rows = "".join(row_items)
                        sub_parts.append(
                            f"""
                            <div class="section-box">
                              <div class="section-title">🗓️ Cronograma / Agenda</div>
                              <table class="data-table">
                                <thead>{thead}</thead>
                                <tbody>{rows}</tbody>
                              </table>
                            </div>
                            """
                        )

                    # Previsao da Proxima Chamada
                    if prox:
                        sub_parts.append(
                            f"""
                            <div class="section-box next-call-box">
                              <div class="section-title">⏭️ Previsão da Próxima Chamada</div>
                              <p>{esc(prox)}</p>
                            </div>
                            """
                        )

                    if not (reg.get("resumo") or agenda or prox or fixed_docs):
                        sub_parts.append(
                            '<div class="section-box"><p class="muted">Este PDF usa formato próprio (protocolo/regulamento). Abra o PDF original ou expanda "Ver texto integral do PDF" abaixo.</p></div>'
                        )

                    texto_integral = esc(inst.get("texto", ""))
                    sub_parts.append(
                        f"""
                        <div class="card-footer">
                          <div class="action-links jelly-group">
                            <a class="btn-link jelly-chip" href="{esc(inst['url'])}" target="_blank" rel="noopener noreferrer" title="Abrir PDF oficial: {esc(inst['titulo_link'])} ({inst.get('num_paginas', '?')} pág.)"><span class="jelly-dot" aria-hidden="true"></span><span>📄 Abrir Instrução do SITE OFICIAL</span></a>
                            <a class="btn-link btn-secondary jelly-chip" href="{esc(curl)}" target="_blank"><span class="jelly-dot" aria-hidden="true"></span><span>🌐 Página da Chamada</span></a>
                          </div>
                          <div class="card-nav-pdf" data-open="false">
                            <button type="button" class="card-nav-bar" aria-expanded="false">
                              <span class="card-nav-hamburger" aria-hidden="true">
                                <span class="cn-line cn-line-1"></span>
                                <span class="cn-line cn-line-2"></span>
                              </span>
                              <span class="card-nav-title">Ver texto integral do PDF ({esc(inst['titulo_link'])})</span>
                              <span class="card-nav-cta">
                                <span class="cn-cta-open">Abrir</span>
                                <span class="cn-cta-close">Fechar</span>
                              </span>
                            </button>
                            <div class="card-nav-drawer">
                              <div class="card-nav-drawer-inner">
                                <div class="card-nav-content-card">
                                  <div class="card-nav-content-head">
                                    <span>📄 Texto extraído do PDF ({esc(inst['titulo_link'])})</span>
                                    <span class="card-nav-pages">{inst.get('num_paginas', '?')} pág.</span>
                                  </div>
                                  <pre class="full-text-pre">{texto_integral}</pre>
                                </div>
                              </div>
                            </div>
                          </div>
                        </div>
                        """
                    )

                if previsoes:
                    prows = render_previsoes_rows(previsoes, "Inacessível")
                    sub_parts.append(
                        f"""
                        <div class="section-box">
                          <div class="section-title">⏳ Outros Tópicos com Previsão de Publicação</div>
                          <table class="data-table">
                            <thead><tr><th>Tópico</th><th>Previsão</th><th>Link</th></tr></thead>
                            <tbody>{prows}</tbody>
                          </table>
                        </div>
                        """
                    )
            else:
                if previsoes:
                    prows = render_previsoes_rows(previsoes, "Inacessível (aguardando)")
                    sub_parts.append(
                        f"""
                        <div class="section-box">
                          <div class="section-title">⏳ Previsões de Publicação na Página</div>
                          <table class="data-table">
                            <thead><tr><th>Tópico</th><th>Previsão de Publicação</th><th>Link</th></tr></thead>
                            <tbody>{prows}</tbody>
                          </table>
                        </div>
                        """
                    )
                else:
                    sub_parts.append(
                        '<p class="muted">Nenhuma instrução ou previsão publicada nesta página até o momento.</p>'
                    )
                sub_parts.append(
                    f"""
                    <div class="card-footer">
                      <div class="action-links jelly-group">
                        <a class="btn-link btn-secondary jelly-chip" href="{esc(curl)}" target="_blank"><span class="jelly-dot" aria-hidden="true"></span><span>🌐 Abrir Página</span></a>
                      </div>
                    </div>
                    """
                )

            short_date_txt = (
                f"até {cham_deadline.strftime('%d/%m/%Y')}"
                if cham_deadline
                else ("Aguardando" if c_status == "previsao" else "Disponível")
            )
            chamada_meta_list.append({
                "idx": cham_idx,
                "nome": cname,
                "status": c_status,
                "short_date": short_date_txt,
            })
            top_pdf_links: list[str] = []
            cham_insts = [i for i in cham.get("instrucoes", []) if i.get("url")]
            for i_idx, inst_top in enumerate(cham_insts, start=1):
                lbl_top = "Abrir Instrução do SITE OFICIAL" if len(cham_insts) == 1 else f"Abrir Instrução do SITE OFICIAL ({i_idx})"
                top_pdf_links.append(
                    f'<a class="subcard-pdf-top-btn jelly-chip" href="{esc(inst_top["url"])}" target="_blank" rel="noopener noreferrer" '
                    f'title="Abrir PDF oficial: {esc(inst_top.get("titulo_link", lbl_top))}">'
                    f'<span class="subcard-pdf-dot" aria-hidden="true"></span>'
                    f'<span>📄 {lbl_top}</span></a>'
                )
            top_pdf_btns_html = f'<div class="subcard-top-actions">{"".join(top_pdf_links)}</div>' if top_pdf_links else ""
            chamada_blocks_html.append(
                f"""
                <div class="{c_block_cls}" data-substatus="{esc(c_status)}" data-cham-idx="{cham_idx}" data-chamada-name="{esc(cname)}"{deadline_attr}{deadline_br_attr}{aviso_attr}>
                  <div class="subcard-header">
                    <div class="subcard-title-group">
                      <h4>{esc(cname)} <span class="subcard-proc-name">&mdash; {esc(pname)}</span></h4>
                      {top_pdf_btns_html}
                    </div>
                    {c_badge}
                  </div>
                  <div class="subcard-body">
                    {"".join(sub_parts)}
                  </div>
                </div>
                """
            )

        # Status agregado do Processo para o cabecalho e filtro
        n_cham = len(chamadas)
        cham_count_label = f"{n_cham} chamada" if n_cham == 1 else f"{n_cham} chamadas"
        if "disponivel" in proc_statuses:
            proc_badge = f'<span class="badge badge-ok">{cham_count_label} &bull; Em aberto</span>'
            proc_card_cls = ""
        elif "encerrado" in proc_statuses and "previsao" not in proc_statuses:
            proc_badge = f'<span class="badge badge-expired">{cham_count_label} &bull; Prazo Encerrado</span>'
            proc_card_cls = " card-expired"
        else:
            proc_badge = f'<span class="badge badge-wait">{cham_count_label} &bull; Aguardando publicação</span>'
            proc_card_cls = ""

        # Define qual chamada abre por padrao: a vigente mais recente (ou a mais recente disponivel)
        vigente_idxs = [m["idx"] for m in chamada_meta_list if m["status"] == "disponivel"]
        if n_cham >= 2:
            default_cham_idx = str(vigente_idxs[-1]) if vigente_idxs else str(chamada_meta_list[-1]["idx"])
        else:
            default_cham_idx = "all"

        # Monta os botoes de chamada em cascata dentro do processo seletivo (Ver todas fixo como 1o da esquerda)
        cascade_btns: list[str] = []
        if n_cham >= 2:
            cascade_btns.append(
                f'<button type="button" class="cham-cascade-pill pill-all" data-cham-idx="all" style="--i:0;">'
                f'<span>📋 Ver todas ({n_cham})</span></button>'
            )
        for m in chamada_meta_list:
            is_act = " is-active" if (str(m["idx"]) == default_cham_idx or (default_cham_idx == "all" and n_cham == 1)) else ""
            cascade_btns.append(
                f'<button type="button" class="cham-cascade-pill status-{esc(m["status"])}{is_act}" '
                f'data-cham-idx="{m["idx"]}" style="--i:{m["idx"] + (1 if n_cham >= 2 else 0)};">'
                f'<span class="cc-dot" aria-hidden="true"></span>'
                f'<span class="cc-name">{esc(m["nome"])}</span>'
                f'<span class="cc-date">{esc(m["short_date"])}</span>'
                f'</button>'
            )
        cascade_drawer_html = f"""
              <div class="card-nav-pdf card-nav-proc is-open" data-open="true">
                <button type="button" class="card-nav-bar proc-cascade-btn" aria-expanded="true" title="Clique para recolher ou exibir as chamadas publicadas">
                  <span class="card-nav-hamburger" aria-hidden="true">
                    <span class="cn-line cn-line-1"></span>
                    <span class="cn-line cn-line-2"></span>
                  </span>
                  <span class="card-nav-title proc-nav-title">{esc(pname)} <span class="proc-cascade-hint">Chamadas ({n_cham})</span></span>
                  <span class="card-nav-cta">
                    <span class="cn-cta-open">Abrir</span>
                    <span class="cn-cta-close">Fechar</span>
                  </span>
                </button>
                <div class="card-nav-drawer">
                  <div class="card-nav-drawer-inner">
                    <div class="proc-cascade-bar">
                      <span class="proc-cascade-label">Chamadas publicadas:</span>
                      <div class="proc-cascade-pills jelly-group">{"".join(cascade_btns)}</div>
                    </div>
                  </div>
                </div>
              </div>
        """

        statuses_attr = " ".join(sorted(proc_statuses))
        docs_top_html = render_docs_box(fixed_docs)
        # Na Educacao Basica (EBAP), as tabelas de chamadas ficam EM CIMA e os Documentos Obrigatorios fixos EMBAIXO (uma unica vez)
        if cat_id == "ebap":
            body_inner_html = f'<div class="chamadas-list">{"".join(chamada_blocks_html)}</div>\n{docs_top_html}'
        else:
            body_inner_html = f'{docs_top_html}\n<div class="chamadas-list">{"".join(chamada_blocks_html)}</div>'

        cards_by_cat.setdefault(cat_id, []).append(
            f"""
            <article class="chamada-card{proc_card_cls}" data-cat="{esc(cat_id)}" data-processo="{esc(pslug)}" data-proc-name="{esc(pname)}" data-statuses="{esc(statuses_attr)}" data-active-cham="{esc(default_cham_idx)}" data-default-cham="{esc(default_cham_idx)}">
              <div class="chamada-header proc-header-v2">
                <div class="proc-header-top-row">
                  <div class="eyebrow-row">{cat_tag}<span class="proc-eyebrow">{esc(cat_nome)}</span></div>
                  {proc_badge}
                </div>
                {cascade_drawer_html}
              </div>
              <div class="chamada-body">
                {body_inner_html}
              </div>
            </article>
            """
        )

    ebap_count = sum(1 for p in processos if p.get("categoria_id", "ebap") == "ebap")
    grad_count = sum(1 for p in processos if p.get("categoria_id") == "graduacao")
    sisu_count = sum(1 for p in processos if p.get("categoria_id") == "sisu")
    sisu_cards_content = (
        "".join(cards_by_cat.get("sisu", []))
        if cards_by_cat.get("sisu")
        else '<div class="sisu-placeholder-card" style="background:#fff;border:1.5px dashed #cbd5e1;border-radius:12px;padding:20px;"><p class="muted" style="margin:0;">Nenhum processo seletivo do <strong>SISU</strong> cadastrado ainda. Eles serão adicionados em breve nesta seção.</p></div>'
    )
    sections_html = f"""
    <section class="cat-section" data-section-cat="ebap">
      <div class="cat-section-header">
        <h2>🏫 Educação Básica (EBAP)</h2>
        <span class="cat-section-count">{ebap_count} processos seletivos</span>
      </div>
      <div class="cards-stack">{"".join(cards_by_cat.get("ebap", []))}</div>
    </section>
    <section class="cat-section" data-section-cat="graduacao">
      <div class="cat-section-header">
        <h2>🎓 Graduação</h2>
        <span class="cat-section-count">{grad_count} processos seletivos</span>
      </div>
      <div class="cards-stack">{"".join(cards_by_cat.get("graduacao", []))}</div>
    </section>
    <section class="cat-section" data-section-cat="sisu" style="display:none;">
      <div class="cat-section-header">
        <h2>🎯 SISU</h2>
        <span class="cat-section-count">{sisu_count} processos seletivos</span>
      </div>
      <div class="cards-stack">{sisu_cards_content}</div>
    </section>
    """

    cal_file = out_dir / "cache" / "calendario_escolar_ufmg.json"
    if not cal_file.exists():
        cal_file = out_dir / "cache" / "calendario_dezembro_2026.json"
    cal_data_json = "{}"
    if cal_file.exists():
        try:
            cal_obj = json.loads(cal_file.read_text(encoding="utf-8"))
            cal_data_json = json.dumps(cal_obj, ensure_ascii=False).replace("</", "<\\/")
        except Exception:
            cal_data_json = "{}"

    # Carrega revisao de erros de portugues por setor (Educacao Basica, Graduacao, SISU)
    rev_file = out_dir / "cache" / "revisao_portugues.json"
    rev_raw: dict[str, Any] = {}
    if rev_file.exists():
        try:
            rev_raw = json.loads(rev_file.read_text(encoding="utf-8"))
        except Exception:
            rev_raw = {}

    rev_by_sector: dict[str, Any] = {}
    sector_labels = {
        "ebap": "Educação Básica (EBAP)",
        "graduacao": "Graduação",
        "sisu": "SISU",
    }
    pdfs_rev_map = rev_raw.get("pdfs", {}) if isinstance(rev_raw, dict) else {}
    page_err_map = rev_raw.get("erros_pagina", {}) if isinstance(rev_raw, dict) else {}

    for sec_id, sec_label in sector_labels.items():
        sec_page_errs = page_err_map.get(sec_id, []) if isinstance(page_err_map, dict) else []
        sec_procs_out = []
        sec_corrected_pdfs: list[str] = []
        total_err_count = len(sec_page_errs)
        for proc in sorted(
            [p for p in processos if p.get("categoria_id") == sec_id],
            key=lambda p: alpha_sort_key(p["nome"]),
        ):
            chamadas_out = []
            for ch in proc.get("chamadas", []):
                insts_out = []
                for inst in ch.get("instrucoes", []):
                    url = inst.get("url", "")
                    rec = pdfs_rev_map.get(url, {})
                    errs = rec.get("erros", []) if isinstance(rec, dict) else []
                    pdf_corr = rec.get("pdf_corrigido") if isinstance(rec, dict) else None
                    if pdf_corr and not (out_dir / pdf_corr).exists():
                        pdf_corr = None
                    if pdf_corr:
                        sec_corrected_pdfs.append(pdf_corr)
                    total_err_count += len(errs)
                    insts_out.append({
                        "titulo_pdf": inst.get("titulo_link", "Instrução"),
                        "url": url,
                        "pdf_corrigido": pdf_corr,
                        "num_paginas": inst.get("num_paginas", "?"),
                        "revisado": bool(url in pdfs_rev_map),
                        "erros": errs,
                    })
                if insts_out:
                    chamadas_out.append({
                        "chamada": ch.get("nome", "Instruções / Geral"),
                        "instrucoes": insts_out,
                    })
            if chamadas_out:
                sec_procs_out.append({
                    "processo": proc.get("nome", ""),
                    "url": proc.get("url", ""),
                    "chamadas": chamadas_out,
                })
        zip_rel = f"pdfs_corrigidos/pdfs_corrigidos_{sec_id}.zip"
        zip_ok = zip_rel if (sec_corrected_pdfs and (out_dir / zip_rel).exists()) else None
        rev_by_sector[sec_id] = {
            "id": sec_id,
            "nome": sec_label,
            "atualizado_em": rev_raw.get("atualizado_em", atualizado_em),
            "modelo": rev_raw.get("modelo", "gemini-3.5-flash-lite"),
            "total_erros": total_err_count,
            "qtd_pdfs_corrigidos": len(sec_corrected_pdfs),
            "single_pdf_corrigido": sec_corrected_pdfs[0] if len(sec_corrected_pdfs) == 1 else None,
            "zip_corrigidos": zip_ok,
            "erros_pagina": sec_page_errs,
            "processos": sec_procs_out,
        }
    revisao_erros_json = json.dumps(rev_by_sector, ensure_ascii=False).replace("</", "<\\/")

    # Carrega base da Lista Telefonica UFMG (salva em cache/lista_telefonica_ufmg.json)
    phones_file = out_dir / "cache" / "lista_telefonica_ufmg.json"
    phones_data_json = "[]"
    if phones_file.exists():
        try:
            phones_obj = json.loads(phones_file.read_text(encoding="utf-8"))
            phones_data_json = json.dumps(phones_obj, ensure_ascii=False).replace("</", "<\\/")
        except Exception:
            phones_data_json = "[]"

    html_doc = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Painel DRCA / UFMG — EBAP & Graduação</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@500;700;800&display=swap" rel="stylesheet" />
  <style>
    :root {{
      --navy: #0f2b5b;
      --navy-light: #1c4485;
      --bg: #f4f6fa;
      --card: #ffffff;
      --text: #1e293b;
      --muted: #64748b;
      --border: #e2e8f0;
      --ok-bg: #dcfce7;
      --ok-fg: #166534;
      --wait-bg: #fef3c7;
      --wait-fg: #92400e;
      --gray-bg: #e2e8f0;
      --gray-fg: #475569;
      --exp-bg: #fef2f2;
      --exp-border: #dc2626;
      --exp-fg: #991b1b;
      --accent-bg: #eff6ff;
      --accent-border: #bfdbfe;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, Roboto, sans-serif;
      background-color: var(--bg);
      background-image: radial-gradient(rgba(15, 43, 91, 0.13) 1px, transparent 1px);
      background-size: 20px 20px;
      color: var(--text);
      line-height: 1.5;
      transition: background-color 0.25s ease, color 0.25s ease;
    }}
    /* Modo Escuro estilo Stitch: fundo grafite com grade de pontinhos, mantendo tabelas e caixas sempre brancas */
    body.dark-mode {{
      background-color: #16171a;
      background-image: radial-gradient(rgba(255, 255, 255, 0.085) 1px, transparent 1px);
      background-size: 20px 20px;
      color: #f1f5f9;
    }}
    body.dark-mode .sticky-search-bar {{
      background: rgba(22, 23, 26, 0.94);
      border-bottom-color: #2c2f38;
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.45);
    }}
    body.dark-mode .search-capsule {{
      background: linear-gradient(180deg, #222633 0%, #181b24 100%);
      border-color: #60a5fa;
      box-shadow: 0 6px 22px rgba(56, 189, 248, 0.2), inset 0 1px 0 rgba(255, 255, 255, 0.08);
    }}
    body.dark-mode .search-capsule:focus-within {{
      border-color: #93c5fd;
      box-shadow: 0 0 0 4px rgba(96, 165, 250, 0.25), 0 8px 24px rgba(56, 189, 248, 0.28);
    }}
    body.dark-mode .search-input {{
      background: transparent;
      color: #f8fafc;
    }}
    body.dark-mode .search-input::placeholder {{
      color: #94a3b8;
    }}
    body.dark-mode .search-btn {{
      border-left-color: #3b4559;
      color: #e2e8f0;
      background: transparent;
    }}
    body.dark-mode .search-btn:hover {{
      background: #93c5fd;
      color: #0f172a;
    }}
    body.dark-mode .search-clear-btn {{
      background: linear-gradient(120deg, #262936, #1e212b);
      color: #fca5a5;
      border-color: #f87171;
    }}
    body.dark-mode .search-clear-btn:hover {{
      background: linear-gradient(120deg, #b91c1c, #dc2626);
      color: #ffffff;
      border-color: #fca5a5;
    }}
    body.dark-mode .cat-pills-row {{
      background: #1e2027;
      border: 2px solid #343844;
      box-shadow: 0 4px 14px rgba(0, 0, 0, 0.35);
    }}
    body.dark-mode .cat-section-header {{
      border-bottom-color: #475569;
    }}
    body.dark-mode .cat-section-header h2 {{
      color: #f8fafc;
    }}
    body.dark-mode .cat-section-count {{
      color: #cbd5e1;
    }}
    body.dark-mode .empty-state {{
      color: #cbd5e1;
    }}
    /* Garante que caixas de informacoes e tabelas permanecam sempre brancas no modo escuro */
    body.dark-mode .chamada-card,
    body.dark-mode .stat-card {{
      color: var(--text);
      box-shadow: 0 6px 20px rgba(0, 0, 0, 0.35);
    }}
    .header-footer-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
    }}
    .theme-toggle-btn {{
      border: 2px solid rgba(255, 255, 255, 0.38);
      background: rgba(255, 255, 255, 0.1);
      color: #f8fafc;
      padding: 4px 12px;
      border-radius: 999px;
      font-size: 0.76rem;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.25s ease;
    }}
    .theme-toggle-btn:hover {{
      background: linear-gradient(120deg, #4f46e5, #06b6d4);
      border-color: #67e8f9;
      transform: translateY(-1px);
    }}
    header {{
      background-color: #09090d;
      background-image:
        repeating-radial-gradient(circle at 18% 120%, rgba(255, 255, 255, 0.045) 0, rgba(255, 255, 255, 0.045) 1px, transparent 1px, transparent 14px),
        repeating-radial-gradient(circle at 85% -20%, rgba(255, 255, 255, 0.035) 0, rgba(255, 255, 255, 0.035) 1px, transparent 1px, transparent 16px);
      color: #fff;
      padding: 18px 24px 12px;
      box-shadow: 0 4px 18px rgba(0, 0, 0, 0.35);
      border-bottom: 3px solid #1f1f27;
    }}
    .header-inner {{
      max-width: 1180px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }}
    .cal-ticker {{
      --cal-bg: #e11d68;
      --cal-border: #ff2470;
      --cal-block: #ff1e6b;
      --cal-bar: #ff4d8d;
      width: 100%;
      background-color: var(--cal-bg);
      background-image: linear-gradient(90deg, #09090d 0%, #0d0d12 34%, rgba(13, 13, 18, 0.56) 68%, rgba(13, 13, 18, 0.04) 100%);
      color: #ffffff;
      border: 3px solid var(--cal-border);
      border-radius: 14px;
      padding: 0;
      display: flex;
      align-items: stretch;
      position: relative;
      overflow: hidden;
      min-height: 112px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
      transition: background-color 0.95s ease, border-color 0.95s ease, box-shadow 0.95s ease;
    }}
    .cal-ticker.theme-today {{
      --cal-bg: #ea580c;
      --cal-border: #f97316;
      --cal-block: #ff5e00;
      --cal-bar: #fbbf24;
    }}
    .cal-ticker.cal-pal-0 {{
      --cal-bg: #db1b64;
      --cal-border: #ff2b78;
      --cal-block: #ec1868;
      --cal-bar: #fb7185;
    }}
    .cal-ticker.cal-pal-1 {{
      --cal-bg: #4f46e5;
      --cal-border: #818cf8;
      --cal-block: #4338ca;
      --cal-bar: #a5b4fc;
    }}
    .cal-ticker.cal-pal-2 {{
      --cal-bg: #0f766e;
      --cal-border: #2dd4bf;
      --cal-block: #0d9488;
      --cal-bar: #5eead4;
    }}
    .cal-ticker.cal-pal-3 {{
      --cal-bg: #0369a1;
      --cal-border: #38bdf8;
      --cal-block: #0284c7;
      --cal-bar: #7dd3fc;
    }}
    .cal-ticker.cal-pal-4 {{
      --cal-bg: #7e22ce;
      --cal-border: #c084fc;
      --cal-block: #9333ea;
      --cal-bar: #d8b4fe;
    }}
    .cal-ticker.cal-pal-5 {{
      --cal-bg: #be123c;
      --cal-border: #fb7185;
      --cal-block: #e11d48;
      --cal-bar: #fda4af;
    }}
    .cal-weekday-block {{
      flex: 0 0 112px;
      background-color: var(--cal-block);
      color: #ffffff;
      display: flex;
      flex-direction: column;
      justify-content: center;
      align-items: center;
      text-align: center;
      padding: 12px 10px;
      border-right: 3px solid #09090d;
      transition: background-color 0.95s ease;
    }}
    .cal-weekday-abbr {{
      font-size: 1.75rem;
      font-weight: 900;
      letter-spacing: 0.04em;
      line-height: 1;
      text-transform: uppercase;
    }}
    .cal-day-tag {{
      margin-top: 6px;
      font-size: 0.65rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      padding: 2px 8px;
      border-radius: 999px;
      background: rgba(0, 0, 0, 0.28);
      color: #ffffff;
    }}
    .cal-day-num-block {{
      flex: 0 0 118px;
      background: #09090d;
      display: flex;
      flex-direction: column;
      justify-content: center;
      align-items: center;
      padding: 10px 14px;
      border-right: 2px solid rgba(255, 255, 255, 0.14);
    }}
    .cal-date-num {{
      font-size: 2.5rem;
      font-weight: 900;
      color: #ffffff;
      line-height: 1;
      letter-spacing: -0.02em;
    }}
    .cal-month-sub {{
      font-size: 0.7rem;
      font-weight: 700;
      letter-spacing: 0.1em;
      text-transform: uppercase;
      color: #e2e8f0;
      margin-top: 4px;
    }}
    .cal-content-col {{
      flex: 1;
      min-width: 0;
      padding: 14px 20px 18px;
      display: flex;
      flex-direction: column;
      justify-content: center;
      gap: 8px;
    }}
    .cal-top-meta {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      font-size: 0.8rem;
      font-weight: 700;
      color: rgba(255, 255, 255, 0.86);
      border-bottom: 1.5px solid rgba(255, 255, 255, 0.2);
      padding-bottom: 6px;
    }}
    .cal-controls {{
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .cal-btn {{
      background: rgba(9, 9, 13, 0.45);
      border: 1.5px solid rgba(255, 255, 255, 0.35);
      color: #ffffff;
      border-radius: 6px;
      padding: 3px 9px;
      font-size: 0.78rem;
      font-weight: 700;
      cursor: pointer;
    }}
    .cal-btn:hover {{
      background: rgba(9, 9, 13, 0.72);
    }}
    .cal-event-text {{
      margin: 0;
      font-size: 1.14rem;
      font-weight: 700;
      line-height: 1.45;
      color: #ffffff;
      text-shadow: 0 1px 3px rgba(0, 0, 0, 0.45);
      min-height: 52px;
      transition: opacity 0.25s ease;
    }}
    .cal-progress-track {{
      position: absolute;
      left: 0;
      right: 0;
      bottom: 0;
      height: 5px;
      background: rgba(0, 0, 0, 0.35);
    }}
    .cal-progress-bar {{
      height: 100%;
      width: 0%;
      background-color: var(--cal-bar);
      transition: background-color 0.95s ease;
    }}
    .header-meta-footer {{
      margin: 0;
      font-size: 0.73rem;
      color: rgba(226, 232, 240, 0.62);
      text-align: left;
      padding-left: 2px;
    }}
    .header-meta-footer a {{
      color: rgba(226, 232, 240, 0.78);
      text-decoration: none;
    }}
    .header-meta-footer a:hover {{
      text-decoration: underline;
    }}
    header h1 {{
      margin: 0;
      font-size: 1.5rem;
      font-weight: 700;
      letter-spacing: -0.01em;
    }}
    .header-sub {{
      margin: 4px 0 0;
      font-size: 0.9rem;
      opacity: 0.9;
    }}
    .header-sub a {{ color: #bfdbfe; text-decoration: none; }}
    .header-sub a:hover {{ text-decoration: underline; }}
    /* Painel numerico superior em cards pilula sobrepostos na horizontal (transicao suave) */
    .stats-bar {{
      max-width: 1180px;
      margin: 14px auto 0;
      padding: 0 20px;
    }}
    .stats-panel {{
      display: flex;
      align-items: stretch;
      background: transparent;
      border: none;
      border-radius: 999px;
      padding: 2px 0;
      box-shadow: none;
      font-family: "Plus Jakarta Sans", "Montserrat", "Segoe UI", sans-serif;
    }}
    @keyframes statPillSlideIn {{
      0% {{
        opacity: 0;
        transform: translateX(-34px) scale(0.96);
      }}
      100% {{
        opacity: 1;
        transform: translateX(0) scale(1);
      }}
    }}
    .stat-card {{
      position: relative;
      flex: 1 1 0;
      min-width: 0;
      min-height: 64px;
      border-radius: 999px;
      padding: 10px 28px 10px 38px;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 12px;
      border: 2px solid var(--pill-border, rgba(255, 255, 255, 0.28));
      background-image:
        repeating-linear-gradient(135deg, var(--pill-tex-a, rgba(255, 255, 255, 0.08)) 0px, var(--pill-tex-a, rgba(255, 255, 255, 0.08)) 2px, transparent 2px, transparent 6px),
        linear-gradient(180deg, rgba(255, 255, 255, 0.16) 0%, rgba(255, 255, 255, 0.0) 48%, rgba(0, 0, 0, 0.08) 100%),
        var(--pill-bg, #243b6b);
      color: var(--pill-fg, #ffffff);
      box-shadow:
        0 5px 0 var(--pill-bevel, #13223d),
        -10px 4px 20px rgba(15, 23, 42, 0.18),
        0 10px 20px rgba(15, 23, 42, 0.13),
        inset 0 2px 1px rgba(255, 255, 255, 0.44),
        inset 0 -2px 4px rgba(0, 0, 0, 0.16);
      opacity: 0;
      animation: statPillSlideIn 0.65s cubic-bezier(0.22, 1, 0.36, 1) var(--pill-delay, 0ms) forwards;
      transition: transform 0.28s cubic-bezier(0.22, 1, 0.36, 1), box-shadow 0.28s ease, filter 0.28s ease;
    }}
    .stat-card:first-child {{
      padding-left: 24px;
      padding-right: 34px;
      box-shadow:
        0 5px 0 var(--pill-bevel, #13223d),
        0 10px 20px rgba(15, 23, 42, 0.14),
        inset 0 2px 1px rgba(255, 255, 255, 0.40),
        inset 0 -2px 4px rgba(0, 0, 0, 0.16);
    }}
    .stat-card:not(:first-child) {{
      margin-left: -26px;
    }}
    .stat-card:last-child {{
      padding-right: 24px;
    }}
    .stat-card:hover {{
      transform: translateY(-2px);
      filter: brightness(1.04);
      box-shadow:
        0 7px 0 var(--pill-bevel, #13223d),
        -12px 6px 24px rgba(15, 23, 42, 0.24),
        0 14px 26px rgba(15, 23, 42, 0.18),
        inset 0 2px 1px rgba(255, 255, 255, 0.52),
        inset 0 -2px 4px rgba(0, 0, 0, 0.18);
    }}
    body.dark-mode .stats-panel {{
      background: transparent;
      border: none;
      box-shadow: none;
    }}
    body.dark-mode .stat-card {{
      box-shadow:
        0 5px 0 var(--pill-bevel, #0d172a),
        -12px 4px 24px rgba(0, 0, 0, 0.48),
        0 12px 24px rgba(0, 0, 0, 0.38),
        inset 0 2px 1px rgba(255, 255, 255, 0.34),
        inset 0 -2px 4px rgba(0, 0, 0, 0.22);
    }}
    body.dark-mode .stat-card:first-child {{
      box-shadow:
        0 5px 0 var(--pill-bevel, #0d172a),
        0 12px 24px rgba(0, 0, 0, 0.38),
        inset 0 2px 1px rgba(255, 255, 255, 0.30),
        inset 0 -2px 4px rgba(0, 0, 0, 0.22);
    }}
    .stat-num {{
      font-size: 1.65rem;
      font-weight: 800;
      line-height: 1;
      letter-spacing: -0.04em;
      color: var(--pill-num, #ffffff);
      font-variant-numeric: tabular-nums;
      flex-shrink: 0;
      text-shadow: 0 1px 2px rgba(0, 0, 0, 0.14);
    }}
    .stat-text-col {{
      display: flex;
      flex-direction: column;
      min-width: 0;
    }}
    .stat-label {{
      font-size: 0.76rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.045em;
      color: var(--pill-fg, #ffffff);
      line-height: 1.15;
    }}
    .stat-desc {{
      font-size: 0.69rem;
      font-weight: 600;
      color: var(--pill-sub, rgba(255, 255, 255, 0.84));
      line-height: 1.15;
      margin-top: 2px;
    }}

    /* Paleta por status dos 4 cards pilula com relevo 3D e textura acetinada */
    .stat-c2 {{
      z-index: 1;
      --pill-delay: 40ms;
      --pill-bg: linear-gradient(135deg, #2c4a7c 0%, #1d3258 100%);
      --pill-border: #223b66;
      --pill-bevel: #11203a;
      --pill-tex-a: rgba(255, 255, 255, 0.075);
      --pill-num: #ffffff;
      --pill-fg: #f8fafc;
      --pill-sub: rgba(226, 232, 240, 0.86);
    }}
    .stat-c3 {{
      z-index: 2;
      --pill-delay: 160ms;
      --pill-bg: linear-gradient(135deg, #bbf7d0 0%, #86efac 100%);
      --pill-border: #4ade80;
      --pill-bevel: #16a34a;
      --pill-tex-a: rgba(255, 255, 255, 0.28);
      --pill-num: #065f46;
      --pill-fg: #064e3b;
      --pill-sub: #166534;
    }}
    .stat-c4 {{
      z-index: 3;
      --pill-delay: 280ms;
      --pill-bg: linear-gradient(135deg, #dc2638 0%, #b51a2b 100%);
      --pill-border: #9f1224;
      --pill-bevel: #780d1b;
      --pill-tex-a: rgba(255, 255, 255, 0.085);
      --pill-num: #ffffff;
      --pill-fg: #ffffff;
      --pill-sub: rgba(255, 228, 230, 0.88);
    }}
    .stat-c5 {{
      z-index: 4;
      --pill-delay: 400ms;
      --pill-bg: linear-gradient(135deg, #fde68a 0%, #fdba74 100%);
      --pill-border: #f59e0b;
      --pill-bevel: #c2650c;
      --pill-tex-a: rgba(255, 255, 255, 0.26);
      --pill-num: #7c2d12;
      --pill-fg: #78350f;
      --pill-sub: #9a3412;
    }}

    @media (max-width: 820px) {{
      .stats-panel {{
        display: grid;
        grid-template-columns: repeat(2, 1fr);
        gap: 10px;
      }}
      .stat-card,
      .stat-card:first-child,
      .stat-card:last-child,
      .stat-card:not(:first-child) {{
        margin-left: 0;
        padding: 10px 18px;
      }}
    }}
    @media (prefers-reduced-motion: reduce) {{
      .stat-card {{
        opacity: 1;
        animation: none;
      }}
    }}
    .selected-proc-banner {{
      max-width: 1180px;
      margin: 16px auto 0;
      padding: 0 20px;
      display: none;
    }}
    /* Banner infografico capsula arredondada com tons opacos e 2 tracos no canto direito */
    .sp-outer-shell {{
      --sp-accent: #2f6b5d;
      --sp-accent-dark: #235247;
      border-radius: 999px;
      padding: 7px;
      background: #ffffff;
      border: 2px solid #cbd5e1;
      border-right: 6px solid var(--sp-accent);
      box-shadow: 0 6px 20px rgba(15, 23, 42, 0.1);
      position: relative;
      transition: border-color 0.25s ease, background-color 0.25s ease;
    }}
    .sp-outer-shell.sp-state-vigente {{ --sp-accent: #2f6b5d; --sp-accent-dark: #1f4d42; --sp-dot: #2f855a; }}
    .sp-outer-shell.sp-state-encerrado {{ --sp-accent: #913726; --sp-accent-dark: #6b2518; --sp-dot: #c53030; }}
    .sp-outer-shell.sp-state-previsao {{ --sp-accent: #b57336; --sp-accent-dark: #8a5320; --sp-dot: #d9822b; }}
    .sp-outer-shell.sp-state-naopub {{ --sp-accent: #525866; --sp-accent-dark: #3b404c; --sp-dot: #64748b; }}
    body.dark-mode .sp-outer-shell {{
      background: #1b1e26;
      border-color: #343946;
      border-right-color: var(--sp-accent);
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
    }}
    .selected-proc-inner {{
      display: flex;
      align-items: stretch;
      border-radius: 999px;
      background: #ffffff;
      border: 5px solid var(--sp-accent);
      overflow: hidden;
      min-height: 92px;
      color: #0f172a;
      position: relative;
      transition: background-color 0.25s ease, color 0.25s ease;
    }}
    body.dark-mode .selected-proc-inner {{
      background: #242629;
      color: #ffffff;
    }}
    .selected-proc-inner.sp-state-vigente {{
      --sp-accent: #2f6b5d;
      --sp-accent-dark: #235247;
    }}
    .selected-proc-inner.sp-state-encerrado {{
      --sp-accent: #913726;
      --sp-accent-dark: #73291b;
    }}
    .selected-proc-inner.sp-state-previsao {{
      --sp-accent: #b57336;
      --sp-accent-dark: #945b26;
    }}
    .selected-proc-inner.sp-state-naopub {{
      --sp-accent: #525866;
      --sp-accent-dark: #3f4450;
    }}
    .sp-left-info {{
      flex: 1.15;
      min-width: 0;
      padding: 14px 20px 14px 36px;
      display: flex;
      flex-direction: column;
      justify-content: center;
      gap: 5px;
    }}
    .sp-label {{
      font-size: 0.7rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: #475569;
    }}
    body.dark-mode .sp-label {{
      color: #cbd5e1;
    }}
    .sp-value {{
      font-size: 1.1rem;
      font-weight: 800;
      color: #09090b;
      line-height: 1.25;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 5px;
    }}
    body.dark-mode .sp-value {{
      color: #ffffff;
    }}
    .sp-meta-strip {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 0.82rem;
      color: #334155;
    }}
    .sp-meta-strip strong {{
      color: #09090b;
    }}
    body.dark-mode .sp-meta-strip {{
      color: #e2e8f0;
    }}
    body.dark-mode .sp-meta-strip strong {{
      color: #ffffff;
    }}
    /* Bloco central: Chamada Vigente movida para o meio da capsula com status em fonte maior + transicao estilo Panko */
    .sp-mid-status {{
      flex: 0.95;
      min-width: 0;
      padding: 12px 22px;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      text-align: center;
      gap: 6px;
      border-left: 1.5px solid rgba(148, 163, 184, 0.28);
    }}
    body.dark-mode .sp-mid-status {{
      border-left-color: rgba(255, 255, 255, 0.12);
    }}
    .sp-mid-label {{
      font-size: 0.74rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.07em;
      color: #475569;
    }}
    body.dark-mode .sp-mid-label {{
      color: #cbd5e1;
    }}
    /* Efeito de chip e transicao de palavras estilo Panko (panko.dk) */
    @keyframes pankoChipPop {{
      0% {{
        opacity: 0;
        transform: translateY(8px) scale(0.94);
      }}
      100% {{
        opacity: 1;
        transform: translateY(0) scale(1);
      }}
    }}
    @keyframes pankoWordSlide {{
      0% {{
        opacity: 0;
        transform: translateY(115%);
        filter: blur(3px);
      }}
      100% {{
        opacity: 1;
        transform: translateY(0);
        filter: blur(0);
      }}
    }}
    .panko-chip {{
      display: inline-flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: center;
      gap: 0.28em;
      padding: 5px 14px;
      border-radius: 10px;
      background: #eef1f5;
      border: 1px solid rgba(15, 23, 42, 0.08);
      color: #09090b;
      overflow: hidden;
      animation: pankoChipPop 0.48s cubic-bezier(0.22, 1, 0.36, 1) both;
    }}
    body.dark-mode .panko-chip {{
      background: rgba(255, 255, 255, 0.11);
      border-color: rgba(255, 255, 255, 0.16);
      color: #ffffff;
    }}
    .panko-chip-proc {{
      padding: 4px 12px;
      justify-content: flex-start;
    }}
    .panko-chip-status {{
      font-size: 1.24rem;
      font-weight: 800;
      line-height: 1.18;
      letter-spacing: -0.015em;
      padding: 7px 18px;
      border-radius: 12px;
      box-shadow: 0 2px 8px rgba(15, 23, 42, 0.07);
    }}
    body.dark-mode .panko-chip-status {{
      box-shadow: 0 4px 14px rgba(0, 0, 0, 0.28);
    }}
    .panko-word-mask {{
      display: inline-block;
      overflow: hidden;
      vertical-align: bottom;
      padding-bottom: 1px;
    }}
    .panko-word-inner {{
      display: inline-block;
      opacity: 0;
      transform: translateY(115%);
      animation: pankoWordSlide 0.56s cubic-bezier(0.16, 1, 0.3, 1) forwards;
      animation-delay: var(--pk-delay, 0ms);
    }}
    @media (prefers-reduced-motion: reduce) {{
      .panko-chip, .panko-word-inner {{
        opacity: 1;
        transform: none;
        filter: none;
        animation: none;
      }}
    }}
    .sp-right-date {{
      flex: 0 0 240px;
      background: #f8fafc;
      position: relative;
      display: flex;
      flex-direction: column;
      justify-content: center;
      align-items: center;
      text-align: center;
      padding: 12px 26px 12px 34px;
      clip-path: polygon(12% 0%, 100% 0%, 100% 100%, 0% 100%);
      transition: background-color 0.25s ease;
    }}
    /* Preenchimento suave por status SOMENTE no canto direito onde aparece a data */
    .selected-proc-inner.sp-state-vigente .sp-right-date {{ background: #dcfce7; }}
    .selected-proc-inner.sp-state-previsao .sp-right-date {{ background: #fef3c7; }}
    .selected-proc-inner.sp-state-encerrado .sp-right-date {{ background: #fee2e2; }}
    .selected-proc-inner.sp-state-naopub .sp-right-date {{ background: #e2e8f0; }}
    body.dark-mode .sp-right-date {{
      background: #1b1d20;
    }}
    body.dark-mode .selected-proc-inner.sp-state-vigente .sp-right-date {{ background: #142a1e; }}
    body.dark-mode .selected-proc-inner.sp-state-previsao .sp-right-date {{ background: #2c2111; }}
    body.dark-mode .selected-proc-inner.sp-state-encerrado .sp-right-date {{ background: #2d1417; }}
    body.dark-mode .selected-proc-inner.sp-state-naopub .sp-right-date {{ background: #20232b; }}
    .sp-reveal-mask {{
      display: inline-block;
      overflow: hidden;
      vertical-align: bottom;
    }}
    .sp-reveal-inner {{
      display: inline-block;
      opacity: 0;
      transform: translateY(115%);
      animation: textRevealUp 0.62s cubic-bezier(0.16, 1, 0.3, 1) forwards;
      animation-delay: var(--sp-delay, 0ms);
    }}
    .sp-right-date::before {{
      content: "";
      position: absolute;
      left: 0;
      top: 0;
      bottom: 0;
      width: 30px;
      background: var(--sp-accent);
      clip-path: polygon(92% 0%, 100% 0%, 8% 100%, 0% 100%);
    }}
    .sp-date-caption {{
      font-size: 0.68rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: #475569;
      margin-bottom: 2px;
    }}
    body.dark-mode .sp-date-caption {{
      color: #cbd5e1;
    }}
    .sp-date-big {{
      font-size: 2rem;
      font-weight: 900;
      line-height: 1.05;
      color: #09090b;
      letter-spacing: -0.02em;
    }}
    body.dark-mode .sp-date-big {{
      color: #ffffff;
    }}
    .sp-date-year {{
      font-size: 0.78rem;
      font-weight: 700;
      color: #334155;
      margin-top: 2px;
    }}
    body.dark-mode .sp-date-year {{
      color: #e2e8f0;
    }}
    /* Destaque exclusivo para prazo finalizado: maior, vermelho, negrito e sublinhado */
    .selected-proc-inner.sp-state-encerrado .sp-date-year {{
      font-size: 0.96rem;
      font-weight: 900;
      color: #dc2626;
      text-decoration: underline;
      text-underline-offset: 3px;
      text-decoration-thickness: 2px;
      margin-top: 4px;
    }}
    body.dark-mode .selected-proc-inner.sp-state-encerrado .sp-date-year {{
      color: #f87171;
    }}
    @media (max-width: 860px) {{
      .sp-outer-shell, .selected-proc-inner {{ border-radius: 22px; }}
      .selected-proc-inner {{ flex-direction: column; }}
      .sp-left-info {{ padding: 14px 18px; align-items: center; text-align: center; }}
      .sp-value {{ justify-content: center; }}
      .sp-mid-status {{ border-left: none; border-top: 1.5px solid rgba(148, 163, 184, 0.28); padding: 12px 18px; }}
      .sp-right-date {{ flex: none; clip-path: none; padding: 14px; border-left: none; border-top: 3px solid var(--sp-accent); }}
      .sp-right-date::before {{ display: none; }}
    }}
    .controls {{
      max-width: 1180px;
      margin: 18px auto 0;
      padding: 0 20px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}
    .sticky-search-bar {{
      position: sticky;
      top: 0;
      z-index: 200;
      background: rgba(244, 246, 250, 0.96);
      backdrop-filter: blur(8px);
      border-bottom: 1px solid var(--border);
      box-shadow: 0 2px 10px rgba(15, 23, 42, 0.06);
      padding: 12px 20px;
      margin-top: 14px;
    }}
    .sticky-search-inner {{
      max-width: 1140px;
      margin: 0 auto;
      display: flex;
      gap: 10px;
      align-items: center;
    }}
    /* Barra de pesquisa capsula moderna (estilo Searchralism) com borda grossa e lupa integrada */
    .search-capsule {{
      flex: 1;
      display: flex;
      align-items: stretch;
      border-radius: 999px;
      border: 3px solid #3b82f6;
      background: linear-gradient(180deg, #ffffff 0%, #f1f5f9 100%);
      box-shadow: 0 6px 20px rgba(59, 130, 246, 0.22), inset 0 2px 4px rgba(255, 255, 255, 0.9);
      overflow: hidden;
      transition: border-color 0.2s ease, box-shadow 0.25s ease, transform 0.15s ease;
    }}
    .search-capsule:focus-within {{
      border-color: #1d4ed8;
      box-shadow: 0 0 0 4px rgba(59, 130, 246, 0.22), 0 8px 24px rgba(37, 99, 235, 0.28);
    }}
    .search-input {{
      flex: 1;
      border: none;
      background: transparent;
      padding: 13px 20px;
      font-size: 0.98rem;
      font-weight: 500;
      color: var(--text);
      outline: none;
      min-width: 0;
    }}
    .search-btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      padding: 0 24px;
      border: none;
      border-left: 2.5px solid #cbd5e1;
      background: transparent;
      color: var(--navy);
      font-size: 0.94rem;
      font-weight: 800;
      cursor: pointer;
      white-space: nowrap;
      transition: background 0.2s ease, color 0.2s ease;
    }}
    .search-btn:hover {{
      background: #dbeafe;
      color: #1d4ed8;
    }}
    .search-btn svg {{
      width: 20px;
      height: 20px;
      stroke: currentColor;
      stroke-width: 2.6;
      fill: none;
      transition: transform 0.2s ease;
    }}
    .search-btn:hover svg {{
      transform: scale(1.12);
    }}
    .search-clear-btn {{
      display: none;
      align-items: center;
      gap: 7px;
      padding: 11px 20px;
      border-radius: 999px;
      border: 3px solid #dc2626;
      background: linear-gradient(120deg, #fff5f5, #fee2e2);
      color: #991b1b;
      font-size: 0.9rem;
      font-weight: 800;
      cursor: pointer;
      white-space: nowrap;
      box-shadow: 0 4px 12px rgba(220, 38, 38, 0.18);
      transition: all 0.2s ease;
    }}
    .search-clear-btn:hover {{
      background: linear-gradient(120deg, #b91c1c, #dc2626);
      color: #ffffff;
      transform: translateY(-1px);
      box-shadow: 0 6px 16px rgba(220, 38, 38, 0.32);
    }}
    /* Botao especial LIMPAR em vermelho opaco moderno com relevo 3D e textura acetinada */
    .cat-tab-limpar {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      border-radius: 999px !important;
      border: 2.5px solid #9e3a3a !important;
      background-image:
        repeating-linear-gradient(135deg, rgba(255, 255, 255, 0.06) 0px, rgba(255, 255, 255, 0.06) 2px, transparent 2px, transparent 6px),
        linear-gradient(180deg, #b84a4a 0%, #993434 100%) !important;
      color: #ffffff !important;
      padding: 8px 18px 8px 10px !important;
      font-weight: 900 !important;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      box-shadow: 0 4px 0 #6e2222, 0 7px 16px rgba(138, 42, 42, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.28) !important;
      transition: transform 0.28s cubic-bezier(0.34, 1.56, 0.64, 1), box-shadow 0.2s ease, filter 0.2s ease !important;
    }}
    .cat-tab-limpar .limpar-icon {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 26px;
      height: 26px;
      border-radius: 50%;
      background: rgba(255, 255, 255, 0.94);
      color: #8f2d2d;
      font-size: 0.95rem;
      font-weight: 900;
      box-shadow: inset 0 -1px 2px rgba(0, 0, 0, 0.14);
      transition: transform 0.4s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.2s ease;
    }}
    .cat-tab-limpar:hover {{
      filter: brightness(1.06);
      color: #ffffff !important;
      transform: translateY(-2px) scale(1.03);
      box-shadow: 0 6px 0 #6e2222, 0 11px 22px rgba(138, 42, 42, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.36) !important;
    }}
    .cat-tab-limpar:hover .limpar-icon {{
      transform: rotate(-360deg) scale(1.08);
      background: #ffffff;
    }}
    .cat-tab-limpar:active {{
      transform: translateY(2px) scale(0.98) !important;
      box-shadow: 0 2px 0 #6e2222 !important;
    }}
    .cat-tab-limpar.active {{
      background-image:
        repeating-linear-gradient(135deg, rgba(255, 255, 255, 0.06) 0px, rgba(255, 255, 255, 0.06) 2px, transparent 2px, transparent 6px),
        linear-gradient(180deg, #a83e3e 0%, #872b2b 100%) !important;
      border-color: #c26464 !important;
      color: #ffffff !important;
    }}
    .cat-tab-limpar.active .limpar-icon {{
      background: #ffffff;
      color: #872b2b;
    }}
    body.dark-mode .cat-tab-limpar {{
      background-image:
        repeating-linear-gradient(135deg, rgba(255, 255, 255, 0.05) 0px, rgba(255, 255, 255, 0.05) 2px, transparent 2px, transparent 6px),
        linear-gradient(180deg, #963838 0%, #752626 100%) !important;
      border-color: #b85c5c !important;
      color: #fef2f2 !important;
      box-shadow: 0 4px 0 #4d1717, 0 6px 16px rgba(0, 0, 0, 0.42), inset 0 1px 0 rgba(255, 255, 255, 0.2) !important;
    }}
    body.dark-mode .cat-tab-limpar:hover {{
      filter: brightness(1.1);
      color: #ffffff !important;
    }}
    body.dark-mode .cat-tab-limpar.active {{
      background-image:
        repeating-linear-gradient(135deg, rgba(255, 255, 255, 0.05) 0px, rgba(255, 255, 255, 0.05) 2px, transparent 2px, transparent 6px),
        linear-gradient(180deg, #8c3232 0%, #6b2121 100%) !important;
      border-color: #c96b6b !important;
      color: #ffffff !important;
    }}
    .chamada-body.chamada-first .chamadas-list {{
      order: 1;
    }}
    .chamada-body.chamada-first .docs-fixed-box {{
      order: 2;
      opacity: 0.92;
    }}
    .top-filter-row {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-start;
      gap: 10px;
    }}
    .top-filter-main-grid {{
      display: flex;
      flex-wrap: wrap;
      align-items: flex-start;
      gap: 12px;
      flex: 1;
      min-width: 0;
    }}
    .top-tabs-and-status-col {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .cal-phone-stack {{
      display: flex;
      flex-direction: column;
      gap: 8px;
      align-items: stretch;
    }}
    .cal-phone-stack .cal-full-btn,
    .cal-phone-stack .phone-full-btn {{
      justify-content: flex-start;
      min-width: 172px;
    }}
    /* Botao fixo TELEFONES logo abaixo de CALENDARIO */
    .phone-full-btn {{
      display: inline-flex;
      align-items: center;
      gap: 9px;
      padding: 8px 18px 8px 10px;
      border-radius: 18px 4px 18px 4px;
      border: 2.5px solid #4338ca;
      background: linear-gradient(135deg, #4f46e5 0%, #3730a3 100%);
      color: #ffffff;
      font-size: 0.86rem;
      font-weight: 900;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      cursor: pointer;
      box-shadow: 0 4px 0 #312e81, 0 6px 16px rgba(79, 70, 229, 0.28);
      transition: transform 0.2s cubic-bezier(0.34, 1.56, 0.64, 1), box-shadow 0.2s ease, background 0.25s ease, border-color 0.25s ease;
      white-space: nowrap;
      user-select: none;
    }}
    .phone-full-btn .phone-btn-icon {{
      width: 26px;
      height: 26px;
      border-radius: 8px 2px 8px 2px;
      background: #ffffff;
      color: #4338ca;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-size: 0.92rem;
      box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.12);
    }}
    .phone-full-btn:hover {{
      transform: translateY(-2px);
      background: linear-gradient(135deg, #6366f1 0%, #4f46e5 100%);
      border-color: #6366f1;
      box-shadow: 0 6px 0 #312e81, 0 10px 20px rgba(99, 102, 241, 0.38);
    }}
    .phone-full-btn.is-active {{
      transform: translateY(1px);
      background: linear-gradient(135deg, #3730a3 0%, #1e1b4b 100%);
      border-color: #a5b4fc;
      box-shadow: 0 2px 0 #1e1b4b, 0 0 0 3px rgba(129, 140, 248, 0.42);
    }}
    body.dark-mode .phone-full-btn {{
      border-color: #818cf8;
      background: linear-gradient(135deg, #4f46e5 0%, #312e81 100%);
      box-shadow: 0 4px 0 #1e1b4b, 0 6px 18px rgba(129, 140, 248, 0.24);
    }}
    body.dark-mode .phone-full-btn:hover {{
      background: linear-gradient(135deg, #6366f1 0%, #4338ca 100%);
      box-shadow: 0 6px 0 #1e1b4b, 0 10px 22px rgba(129, 140, 248, 0.38);
    }}
    body.dark-mode .phone-full-btn.is-active {{
      border-color: #c7d2fe;
      background: linear-gradient(135deg, #4338ca 0%, #312e81 100%);
      box-shadow: 0 2px 0 #1e1b4b, 0 0 0 3px rgba(165, 180, 252, 0.4);
    }}

    /* Visao completa da Lista Telefonica UFMG */
    .phones-full-view {{
      display: none;
      max-width: 1180px;
      margin: 18px auto 48px;
      padding: 0 20px;
      flex-direction: column;
      gap: 18px;
    }}
    .phones-full-view.is-visible {{
      display: flex;
    }}
    .phones-hero {{
      background: #ffffff;
      border: 2.5px solid #4338ca;
      border-radius: 16px;
      padding: 18px 22px;
      box-shadow: 0 6px 20px rgba(15, 23, 42, 0.08);
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}
    .phones-hero-top {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }}
    .phones-hero h2 {{
      margin: 0;
      font-size: 1.25rem;
      font-weight: 900;
      color: #0f172a;
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .phones-hero-sub {{
      margin: 4px 0 0;
      font-size: 0.84rem;
      color: #475569;
      font-weight: 600;
    }}
    .phones-search-box {{
      display: flex;
      align-items: center;
      gap: 8px;
      width: 100%;
      max-width: 440px;
    }}
    .phones-search-input {{
      width: 100%;
      padding: 9px 15px;
      border-radius: 999px;
      border: 2px solid #94a3b8;
      background: #f8fafc;
      color: #0f172a;
      font-size: 0.86rem;
      font-weight: 600;
      outline: none;
      transition: border-color 0.2s ease, box-shadow 0.2s ease;
    }}
    .phones-search-input:focus {{
      border-color: #4f46e5;
      background: #ffffff;
      box-shadow: 0 0 0 3px rgba(79, 70, 229, 0.16);
    }}
    .phones-sector-bar {{
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 10px 12px;
      background: #f1f5f9;
      border: 2px solid #cbd5e1;
      border-radius: 22px;
      box-shadow: inset 0 2px 4px rgba(15, 23, 42, 0.05);
    }}
    .phones-master-col {{
      flex: 0 0 auto;
      display: flex;
      align-items: center;
      justify-content: flex-start;
    }}
    .phone-master-all-btn {{
      display: inline-flex;
      align-items: center;
      gap: 9px;
      padding: 11px 20px;
      border-radius: 999px;
      border: 2.5px solid #0c223f;
      background: linear-gradient(180deg, #1b3a6b 0%, #0f294a 100%);
      color: #ffffff;
      font-size: 0.86rem;
      font-weight: 800;
      letter-spacing: 0.01em;
      cursor: pointer;
      white-space: nowrap;
      box-shadow: 0 4px 10px rgba(15, 41, 74, 0.22), inset 0 1px 0 rgba(255, 255, 255, 0.24);
      transition: transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.24s ease, box-shadow 0.24s ease, border-color 0.24s ease;
      user-select: none;
    }}
    .phone-master-all-btn .p-dot {{
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: #60a5fa;
      box-shadow: 0 0 0 3px rgba(96, 165, 250, 0.3);
      flex-shrink: 0;
      transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.2s ease, box-shadow 0.2s ease;
    }}
    .phone-master-all-btn:hover {{
      background: linear-gradient(180deg, #224a87 0%, #143662 100%);
      transform: scale(1.045, 1.03);
      box-shadow: 0 7px 16px rgba(15, 41, 74, 0.3), inset 0 1px 0 rgba(255, 255, 255, 0.32);
    }}
    .phone-master-all-btn:hover .p-dot {{
      transform: scale(1.3);
      background: #93c5fd;
      box-shadow: 0 0 0 5px rgba(147, 197, 253, 0.36);
    }}
    .phone-master-all-btn.active {{
      border: 3px solid transparent;
      background:
        linear-gradient(180deg, #0d9488 0%, #0f766e 100%) padding-box,
        conic-gradient(
          from var(--cn-glow-angle),
          #115e59 0deg,
          #115e59 235deg,
          #5eead4 285deg,
          #ffffff 330deg,
          #2dd4bf 348deg,
          #115e59 360deg
        ) border-box;
      animation: cnBorderSpin 3s linear infinite;
      color: #ffffff;
      box-shadow: 0 5px 16px rgba(13, 148, 136, 0.36), 0 0 12px rgba(45, 212, 191, 0.28);
    }}
    .phone-master-all-btn.active .p-dot {{
      background: #99f6e4;
      box-shadow: 0 0 0 4px rgba(153, 246, 228, 0.35);
    }}
    .phones-sector-pills {{
      flex: 1;
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
      gap: 9px;
      align-items: stretch;
    }}
    .phone-sector-pill {{
      display: flex;
      align-items: center;
      gap: 9px;
      text-align: left;
      border: 2px solid #93c5fd;
      background: linear-gradient(180deg, #f8fbff 0%, #dbeafe 100%);
      color: #0f294a;
      padding: 9px 16px 9px 12px;
      border-radius: 999px;
      font-size: 0.82rem;
      font-weight: 700;
      line-height: 1.25;
      cursor: pointer;
      box-shadow: 0 3px 8px rgba(15, 23, 42, 0.07), inset 0 1px 0 #ffffff;
      transition: transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.24s ease, border-color 0.24s ease, box-shadow 0.24s ease, color 0.2s ease;
      user-select: none;
    }}
    .phone-sector-pill .p-dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #2563eb;
      box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.22);
      flex-shrink: 0;
      transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.2s ease, box-shadow 0.2s ease;
    }}
    .phone-sec-num {{
      flex: 0 0 auto;
      min-width: 24px;
      height: 24px;
      padding: 0 6px;
      border-radius: 999px;
      background: #bfdbfe;
      color: #0f294a;
      font-size: 0.75rem;
      font-weight: 900;
      display: inline-flex;
      align-items: center;
      justify-content: center;
    }}
    .phone-sector-pill:hover {{
      border-color: #2563eb;
      background: linear-gradient(180deg, #ffffff 0%, #bfdbfe 100%);
      color: #1e3a8a;
      transform: scale(1.028, 1.02);
      box-shadow: 0 6px 14px rgba(37, 99, 235, 0.2);
    }}
    .phone-sector-pill:hover .p-dot {{
      transform: scale(1.3);
      background: #1d4ed8;
      box-shadow: 0 0 0 5px rgba(37, 99, 235, 0.28);
    }}
    .phone-sector-pill:hover .phone-sec-num {{
      background: #93c5fd;
      color: #0f294a;
    }}
    .phone-sector-pill.active {{
      border: 3px solid transparent;
      background:
        linear-gradient(180deg, #2563eb 0%, #1d4ed8 100%) padding-box,
        conic-gradient(
          from var(--cn-glow-angle),
          #1e3a8a 0deg,
          #1e3a8a 235deg,
          #60a5fa 285deg,
          #ffffff 330deg,
          #38bdf8 348deg,
          #1e3a8a 360deg
        ) border-box;
      animation: cnBorderSpin 3s linear infinite;
      color: #ffffff;
      box-shadow: 0 5px 16px rgba(37, 99, 235, 0.36), 0 0 12px rgba(96, 165, 250, 0.3);
    }}
    .phone-sector-pill.active .p-dot {{
      background: #bfdbfe;
      box-shadow: 0 0 0 4px rgba(191, 219, 254, 0.35);
    }}
    .phone-sector-pill.active .phone-sec-num {{
      background: rgba(255, 255, 255, 0.24);
      color: #ffffff;
    }}
    @media (max-width: 780px) {{
      .phones-sector-bar {{ flex-direction: column; align-items: stretch; }}
      .phones-master-col {{ flex: none; width: 100%; }}
    }}
    .phones-sectors-grid {{
      display: flex;
      flex-direction: column;
      gap: 18px;
    }}
    .phone-sector-card {{
      background: #ffffff;
      border: 2.5px solid #cbd5e1;
      border-radius: 14px;
      overflow: hidden;
      box-shadow: 0 4px 14px rgba(15, 23, 42, 0.06);
    }}
    .phone-sector-head {{
      background: linear-gradient(90deg, #0f294a 0%, #4338ca 100%);
      color: #ffffff;
      padding: 12px 18px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}
    .phone-sector-head h3 {{
      margin: 0;
      font-size: 1.02rem;
      font-weight: 800;
      letter-spacing: 0.02em;
      text-transform: uppercase;
    }}
    .phone-sector-meta {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .phone-sector-count {{
      font-size: 0.76rem;
      font-weight: 800;
      padding: 3px 10px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.2);
      color: #ffffff;
    }}
    .phone-sector-origin {{
      font-size: 0.75rem;
      font-weight: 700;
      padding: 3px 10px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.14);
      color: #ffffff;
      text-decoration: none;
      border: 1px solid rgba(255, 255, 255, 0.32);
    }}
    .phone-sector-origin:hover {{
      background: rgba(255, 255, 255, 0.28);
    }}
    .phone-table-wrap {{
      width: 100%;
      overflow-x: auto;
    }}
    .phone-table {{
      width: 100%;
      border-collapse: collapse;
    }}
    .phone-table th {{
      background: #f1f5f9;
      color: #0f294a;
      font-size: 0.76rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      text-align: left;
      padding: 10px 12px;
      border-bottom: 2.5px solid #94a3b8;
      border-right: 2px solid #cbd5e1;
      white-space: nowrap;
    }}
    .phone-table th:last-child {{ border-right: none; }}
    .phone-table td {{
      padding: 10px 12px;
      vertical-align: top;
      border-bottom: 2px solid #cbd5e1;
      border-right: 2px solid #e2e8f0;
      font-size: 0.86rem;
      color: #0f172a;
      line-height: 1.45;
    }}
    .phone-table td:last-child {{ border-right: none; }}
    .phone-table tr:last-child td {{ border-bottom: none; }}
    .phone-table tr:nth-child(even) td {{ background: #fafcff; }}
    .phone-name-cell {{
      font-weight: 900;
      text-transform: uppercase;
      color: #0f294a;
      letter-spacing: 0.015em;
      min-width: 210px;
    }}
    .phone-num-chip {{
      display: inline-block;
      margin: 2px 4px 2px 0;
      padding: 3px 9px;
      border-radius: 7px;
      background: #eef2ff;
      border: 1.5px solid #c7d2fe;
      color: #1e1b4b;
      font-family: Consolas, "Courier New", monospace;
      font-size: 0.83rem;
      font-weight: 800;
      white-space: nowrap;
    }}
    .phone-email-link {{
      display: inline-block;
      margin: 2px 6px 2px 0;
      color: #1d4ed8;
      font-weight: 700;
      font-size: 0.82rem;
      text-decoration: none;
      word-break: break-all;
    }}
    .phone-email-link:hover {{ text-decoration: underline; }}
    .phone-links-group {{
      display: inline-flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
    }}
    .phone-ext-link {{
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 12px 5px 9px;
      border-radius: 999px;
      background: linear-gradient(180deg, #1b3a6b 0%, #0f294a 100%);
      border: 1.5px solid #0c223f;
      color: #ffffff !important;
      font-size: 0.74rem;
      font-weight: 800;
      text-decoration: none;
      white-space: nowrap;
      box-shadow: 0 2px 6px rgba(15, 41, 74, 0.22), inset 0 1px 0 rgba(255, 255, 255, 0.24);
      transform-origin: center center;
      transition: transform 0.34s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.22s ease, border-color 0.22s ease, box-shadow 0.22s ease, color 0.2s ease;
    }}
    .phone-ext-link .jelly-dot {{
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #60a5fa;
      box-shadow: 0 0 0 2.5px rgba(96, 165, 250, 0.28);
      flex-shrink: 0;
      transition: transform 0.28s cubic-bezier(0.34, 1.56, 0.64, 1);
    }}
    .phone-ext-link:hover {{
      background: linear-gradient(180deg, #244d8f 0%, #163a68 100%);
      transform: translateY(-1px) scale(1.045, 1.03);
      box-shadow: 0 5px 12px rgba(15, 41, 74, 0.32), inset 0 1px 0 rgba(255, 255, 255, 0.32);
    }}
    .phone-ext-link:hover .jelly-dot {{
      transform: scale(1.2);
    }}
    .phone-ext-link:active {{
      transform: scale(0.96);
    }}
    .phone-ext-link.src-link {{
      background: linear-gradient(180deg, #ffffff 0%, #eef2f7 100%);
      color: #0f294a !important;
      border: 1.5px solid #94a3b8;
      box-shadow: 0 2px 6px rgba(15, 23, 42, 0.08), inset 0 1px 0 #ffffff;
    }}
    .phone-ext-link.src-link .jelly-dot {{
      background: #3b82f6;
      box-shadow: 0 0 0 2.5px rgba(59, 130, 246, 0.2);
    }}
    .phone-ext-link.src-link:hover {{
      background: linear-gradient(180deg, #ffffff 0%, #e0e7ff 100%);
      border-color: #4f46e5;
      color: #0f294a !important;
      box-shadow: 0 5px 12px rgba(79, 70, 229, 0.16), inset 0 1px 0 #ffffff;
    }}
    /* Botao fixo CALENDARIO com formato diferenciado (chanfrado/folha) em destaque */
    .cal-full-btn {{
      display: inline-flex;
      align-items: center;
      gap: 9px;
      padding: 8px 18px 8px 10px;
      border-radius: 18px 4px 18px 4px;
      border: 2.5px solid #0f766e;
      background: linear-gradient(135deg, #0d9488 0%, #0f766e 100%);
      color: #ffffff;
      font-size: 0.86rem;
      font-weight: 900;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      cursor: pointer;
      box-shadow: 0 4px 0 #115e59, 0 6px 16px rgba(13, 148, 136, 0.28);
      transition: transform 0.2s cubic-bezier(0.34, 1.56, 0.64, 1), box-shadow 0.2s ease, background 0.25s ease, border-color 0.25s ease;
      white-space: nowrap;
      user-select: none;
    }}
    .cal-full-btn .cal-btn-icon {{
      width: 26px;
      height: 26px;
      border-radius: 8px 2px 8px 2px;
      background: #ffffff;
      color: #0f766e;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-size: 0.92rem;
      box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.12);
    }}
    .cal-full-btn:hover {{
      transform: translateY(-2px);
      background: linear-gradient(135deg, #14b8a6 0%, #0d9488 100%);
      border-color: #14b8a6;
      box-shadow: 0 6px 0 #115e59, 0 10px 20px rgba(20, 184, 166, 0.36);
    }}
    .cal-full-btn.is-active {{
      transform: translateY(1px);
      background: linear-gradient(135deg, #047857 0%, #065f46 100%);
      border-color: #34d399;
      box-shadow: 0 2px 0 #064e3b, 0 0 0 3px rgba(52, 211, 153, 0.38);
    }}
    body.dark-mode .cal-full-btn {{
      border-color: #2dd4bf;
      background: linear-gradient(135deg, #0d9488 0%, #115e59 100%);
      box-shadow: 0 4px 0 #042f2e, 0 6px 18px rgba(45, 212, 191, 0.22);
    }}
    body.dark-mode .cal-full-btn:hover {{
      background: linear-gradient(135deg, #14b8a6 0%, #0d9488 100%);
      box-shadow: 0 6px 0 #042f2e, 0 10px 22px rgba(45, 212, 191, 0.36);
    }}
    body.dark-mode .cal-full-btn.is-active {{
      border-color: #5eead4;
      background: linear-gradient(135deg, #059669 0%, #047857 100%);
      box-shadow: 0 2px 0 #022c22, 0 0 0 3px rgba(94, 234, 212, 0.35);
    }}

    /* Visao completa do Calendario Academico (todos os meses do ano) */
    .calendar-full-view {{
      display: none;
      max-width: 1180px;
      margin: 18px auto 48px;
      padding: 0 20px;
      flex-direction: column;
      gap: 18px;
    }}
    .calendar-full-view.is-visible {{
      display: flex;
    }}
    .cal-full-hero {{
      background: #ffffff;
      border: 2.5px solid #0f766e;
      border-radius: 16px;
      padding: 18px 22px;
      box-shadow: 0 6px 20px rgba(15, 23, 42, 0.08);
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}
    .cal-full-hero-top {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }}
    .cal-full-hero h2 {{
      margin: 0;
      font-size: 1.25rem;
      font-weight: 900;
      color: #0f172a;
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .cal-full-hero-sub {{
      margin: 4px 0 0;
      font-size: 0.84rem;
      color: #475569;
      font-weight: 600;
    }}
    .cal-full-pdf-link {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 8px 16px;
      border-radius: 999px;
      background: #0f294a;
      color: #ffffff;
      text-decoration: none;
      font-size: 0.82rem;
      font-weight: 700;
      transition: background 0.2s ease, transform 0.2s ease;
    }}
    .cal-full-pdf-link:hover {{
      background: #1d4ed8;
      transform: translateY(-1px);
    }}
    .cal-month-pills {{
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
    }}
    .cal-month-pill {{
      border: 2px solid #cbd5e1;
      background: #f8fafc;
      color: #0f172a;
      padding: 6px 13px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 800;
      cursor: pointer;
      transition: all 0.2s ease;
    }}
    .cal-month-pill:hover {{
      border-color: #0d9488;
      background: #ccfbf1;
      color: #115e59;
    }}
    .cal-month-pill.active {{
      background: #0f766e;
      border-color: #0f766e;
      color: #ffffff;
      box-shadow: 0 3px 10px rgba(15, 118, 110, 0.3);
    }}
    .cal-months-grid {{
      display: flex;
      flex-direction: column;
      gap: 18px;
    }}
    .cal-month-card {{
      background: #ffffff;
      border: 2.5px solid #cbd5e1;
      border-radius: 14px;
      overflow: hidden;
      box-shadow: 0 4px 14px rgba(15, 23, 42, 0.06);
    }}
    .cal-month-head {{
      background: linear-gradient(90deg, #0f294a 0%, #0f766e 100%);
      color: #ffffff;
      padding: 12px 18px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}
    .cal-month-head h3 {{
      margin: 0;
      font-size: 1.05rem;
      font-weight: 800;
      letter-spacing: 0.02em;
      text-transform: uppercase;
    }}
    .cal-month-count {{
      font-size: 0.76rem;
      font-weight: 800;
      padding: 3px 10px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.2);
      color: #ffffff;
    }}
    .cal-month-table {{
      width: 100%;
      border-collapse: collapse;
    }}
    .cal-month-table th {{
      background: #f1f5f9;
      color: #0f294a;
      font-size: 0.78rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      text-align: left;
      padding: 10px 14px;
      border-bottom: 2.5px solid #94a3b8;
      border-right: 2px solid #cbd5e1;
    }}
    .cal-month-table th:last-child {{ border-right: none; }}
    .cal-month-table td {{
      padding: 11px 14px;
      vertical-align: top;
      border-bottom: 2px solid #cbd5e1;
      border-right: 2px solid #e2e8f0;
      font-size: 0.88rem;
      color: #0f172a;
      line-height: 1.48;
    }}
    .cal-month-table td:last-child {{ border-right: none; }}
    .cal-month-table tr:last-child td {{ border-bottom: none; }}
    .cal-month-table tr.cal-row-past td {{
      background: #f8fafc;
      color: #64748b;
    }}
    .cal-month-table tr.cal-row-holiday td,
    .cal-month-table tr.cal-row-holiday .cal-date-cell {{
      color: #1d4ed8 !important;
      font-weight: 800 !important;
    }}
    .cal-month-table tr.cal-row-today {{
      outline: 3.5px solid #0f766e;
      outline-offset: -1px;
    }}
    .cal-month-table tr.cal-row-today td {{
      background: #fffbeb;
      color: #0f172a;
      font-weight: 800 !important;
      border-top: 3.5px solid #0f766e !important;
      border-bottom: 3.5px solid #0f766e !important;
    }}
    .cal-month-table tr.cal-row-today td:first-child {{
      border-left: 4.5px solid #0f766e !important;
    }}
    .cal-month-table tr.cal-row-today td:last-child {{
      border-right: 4.5px solid #0f766e !important;
    }}
    .cal-date-cell {{
      width: 195px;
      white-space: nowrap;
      font-weight: 800;
      color: #0f294a;
    }}
    .cal-weekday-sub {{
      display: block;
      font-size: 0.75rem;
      font-weight: 600;
      color: #64748b;
      text-transform: capitalize;
      margin-top: 2px;
    }}
    .cal-today-pill {{
      display: inline-block;
      margin-top: 4px;
      padding: 2px 8px;
      border-radius: 999px;
      background: #ea580c;
      color: #ffffff;
      font-size: 0.68rem;
      font-weight: 900;
      letter-spacing: 0.06em;
    }}
    .cal-events-list {{
      margin: 0;
      padding-left: 18px;
    }}
    .cal-events-list li {{
      margin-bottom: 5px;
    }}
    .cal-events-list li:last-child {{
      margin-bottom: 0;
    }}
    .status-and-collapse-row {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}
    @property --cn-glow-angle {{
      syntax: '<angle>';
      initial-value: 0deg;
      inherits: false;
    }}
    @keyframes cnBorderSpin {{
      0%   {{ --cn-glow-angle: 0deg; }}
      100% {{ --cn-glow-angle: 360deg; }}
    }}
    .collapse-pills-btn {{
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 10px;
      padding: 6px 10px 6px 7px;
      border-radius: 16px;
      border: 2.5px solid #cbd5e1;
      background: #ffffff;
      color: #0f172a;
      font-size: 0.85rem;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 4px 12px rgba(15, 23, 42, 0.07);
      transition: border-color 0.25s ease, box-shadow 0.28s ease, background 0.25s ease, transform 0.22s ease;
      white-space: nowrap;
      user-select: none;
    }}
    .collapse-pills-btn.is-collapsed {{
      border: 2.5px solid transparent;
      background:
        linear-gradient(#ffffff, #ffffff) padding-box,
        conic-gradient(
          from var(--cn-glow-angle),
          #cbd5e1 0deg,
          #cbd5e1 245deg,
          #64748b 290deg,
          #0f172a 328deg,
          #3b82f6 346deg,
          #cbd5e1 360deg
        ) border-box;
      animation: cnBorderSpin 3.2s linear infinite;
      box-shadow: 0 4px 16px rgba(15, 23, 42, 0.14), 0 0 12px rgba(59, 130, 246, 0.22);
    }}
    .collapse-pills-btn:hover {{
      border-color: #64748b;
      box-shadow: 0 6px 18px rgba(15, 23, 42, 0.12);
      transform: translateY(-1px);
    }}
    .collapse-pills-btn .cn-toggle-icon {{
      width: 32px;
      height: 32px;
      border-radius: 10px;
      background: #0f294a;
      border: 1.5px solid #0f294a;
      display: inline-flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 5px;
      flex-shrink: 0;
      transition: background 0.25s ease, border-color 0.25s ease;
    }}
    .collapse-pills-btn .cn-line {{
      background: #ffffff;
    }}
    .collapse-pills-btn .cn-line-1 {{
      transform: translateY(3.5px) rotate(45deg);
    }}
    .collapse-pills-btn .cn-line-2 {{
      transform: translateY(-3.5px) rotate(-45deg);
    }}
    .collapse-pills-btn.is-collapsed .cn-toggle-icon {{
      background: #f1f5f9;
      border-color: #cbd5e1;
    }}
    .collapse-pills-btn.is-collapsed .cn-line {{
      background: #0f172a;
    }}
    .collapse-pills-btn.is-collapsed .cn-line-1,
    .collapse-pills-btn.is-collapsed .cn-line-2 {{
      transform: none;
    }}
    .collapse-pills-btn .cn-toggle-pill {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 5px 12px;
      border-radius: 999px;
      background: #b91c1c;
      color: #ffffff;
      font-size: 0.74rem;
      font-weight: 800;
      letter-spacing: 0.02em;
      transition: background 0.25s ease, transform 0.28s cubic-bezier(0.34, 1.56, 0.64, 1);
    }}
    .collapse-pills-btn:hover .cn-toggle-pill {{
      transform: scale(1.05);
    }}
    .collapse-pills-btn.is-collapsed .cn-toggle-pill {{
      background: #0f172a;
    }}
    .collapse-pills-btn.is-collapsed:hover .cn-toggle-pill {{
      background: #1d4ed8;
    }}
    .collapse-pills-btn .cn-pill-closed {{ display: none; }}
    .collapse-pills-btn.is-collapsed .cn-pill-open {{ display: none; }}
    .collapse-pills-btn.is-collapsed .cn-pill-closed {{ display: inline; }}

    body.dark-mode .collapse-pills-btn {{
      background: #1e222b;
      border-color: #475569;
      color: #f8fafc;
      box-shadow: 0 4px 14px rgba(0, 0, 0, 0.35);
    }}
    body.dark-mode .collapse-pills-btn:hover {{
      border-color: #ffffff;
      box-shadow: 0 6px 18px rgba(0, 0, 0, 0.45);
    }}
    body.dark-mode .collapse-pills-btn.is-collapsed {{
      border: 2.5px solid transparent;
      background:
        linear-gradient(#1e222b, #1e222b) padding-box,
        conic-gradient(
          from var(--cn-glow-angle),
          #334155 0deg,
          #334155 245deg,
          #94a3b8 292deg,
          #f8fafc 334deg,
          #ffffff 348deg,
          #334155 360deg
        ) border-box;
      animation: cnBorderSpin 3.2s linear infinite;
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.42), 0 0 14px rgba(248, 250, 252, 0.2);
    }}
    body.dark-mode .collapse-pills-btn .cn-toggle-icon {{
      background: #ffffff;
      border-color: #ffffff;
    }}
    body.dark-mode .collapse-pills-btn .cn-line {{
      background: #0f172a;
    }}
    body.dark-mode .collapse-pills-btn.is-collapsed .cn-toggle-icon {{
      background: #111318;
      border-color: #64748b;
    }}
    body.dark-mode .collapse-pills-btn.is-collapsed .cn-line {{
      background: #f8fafc;
    }}
    body.dark-mode .collapse-pills-btn.is-collapsed .cn-toggle-pill {{
      background: #ffffff;
      color: #0f172a;
    }}
    body.dark-mode .collapse-pills-btn.is-collapsed:hover .cn-toggle-pill {{
      background: #e2e8f0;
    }}

    /* Card Nav spring drawer transition for the 3 button sections */
    .cat-pills-rows {{
      display: grid;
      grid-template-rows: 1fr;
      transition: grid-template-rows 0.48s cubic-bezier(0.22, 1.15, 0.36, 1), margin-top 0.36s ease;
    }}
    .cat-pills-rows-inner {{
      min-height: 0;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      gap: 10px;
      padding: 2px 0;
      transition: padding 0.36s ease;
    }}
    .cat-pills-rows .cat-pills-row {{
      opacity: 1;
      transform: translateY(0) scale(1);
      filter: blur(0);
      transition: opacity 0.32s ease, transform 0.44s cubic-bezier(0.22, 1.18, 0.36, 1), filter 0.32s ease;
    }}
    .cat-pills-rows .cat-pills-row:nth-child(1) {{ transition-delay: 0.03s; }}
    .cat-pills-rows .cat-pills-row:nth-child(2) {{ transition-delay: 0.07s; }}
    .cat-pills-rows .cat-pills-row:nth-child(3) {{ transition-delay: 0.11s; }}
    .cat-pills-rows.collapsed {{
      grid-template-rows: 0fr;
      margin-top: -12px;
      margin-bottom: 0;
      pointer-events: none;
    }}
    .cat-pills-rows.collapsed .cat-pills-rows-inner {{
      padding: 0;
    }}
    .cat-pills-rows.collapsed .cat-pills-row {{
      opacity: 0;
      transform: translateY(-14px) scale(0.985);
      filter: blur(4px);
      transition-delay: 0s;
    }}
    .sisu-empty-note {{
      font-size: 0.86rem;
      color: var(--muted);
      font-style: italic;
      padding: 6px 4px;
    }}
    body.dark-mode .sisu-empty-note {{
      color: #94a3b8;
    }}
    .cat-tabs, .status-tabs {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }}
    .cat-tab {{
      border: 2px solid #94a3b8;
      background-image:
        repeating-linear-gradient(135deg, rgba(15, 43, 91, 0.028) 0px, rgba(15, 43, 91, 0.028) 2px, transparent 2px, transparent 7px),
        linear-gradient(180deg, #ffffff 0%, #edf2f7 100%);
      color: var(--navy);
      padding: 8px 14px;
      border-radius: 12px;
      font-size: 0.9rem;
      font-weight: 800;
      cursor: pointer;
      box-shadow: 0 3px 0 #94a3b8, 0 6px 12px rgba(15, 23, 42, 0.09), inset 0 1px 0 #ffffff;
      transition: transform 0.28s cubic-bezier(0.34, 1.56, 0.64, 1), border-color 0.22s ease, color 0.2s ease, box-shadow 0.22s ease, background 0.22s ease;
    }}
    .cat-tab:hover {{
      background-image:
        repeating-linear-gradient(135deg, rgba(37, 99, 235, 0.04) 0px, rgba(37, 99, 235, 0.04) 2px, transparent 2px, transparent 7px),
        linear-gradient(180deg, #ffffff 0%, #dbeafe 100%);
      border-color: #2563eb;
      transform: translateY(-2px) scale(1.025);
      box-shadow: 0 5px 0 #2563eb, 0 9px 18px rgba(37, 99, 235, 0.2), inset 0 1px 0 #ffffff;
    }}
    .cat-tab:active {{
      transform: translateY(1px) scale(0.98);
      box-shadow: 0 1px 0 #64748b, inset 0 1px 2px rgba(15, 23, 42, 0.12);
    }}
    .cat-tab.active {{
      background-image:
        repeating-linear-gradient(135deg, rgba(255, 255, 255, 0.06) 0px, rgba(255, 255, 255, 0.06) 2px, transparent 2px, transparent 7px),
        linear-gradient(180deg, #1b3f7a 0%, #0f294a 100%);
      border-color: #0c223f;
      color: #fff;
      box-shadow: 0 3px 0 #09182e, 0 7px 14px rgba(15, 43, 91, 0.3), inset 0 1px 0 rgba(255, 255, 255, 0.25);
    }}
    body.dark-mode .cat-tab {{
      background-image:
        repeating-linear-gradient(135deg, rgba(255, 255, 255, 0.03) 0px, rgba(255, 255, 255, 0.03) 2px, transparent 2px, transparent 7px),
        linear-gradient(180deg, #23242a 0%, #16171b 100%);
      border-color: #3f414a;
      color: #f4f4f5;
      box-shadow: 0 3px 0 #0b0b0e, 0 6px 14px rgba(0, 0, 0, 0.42), inset 0 1px 0 rgba(255, 255, 255, 0.1);
    }}
    body.dark-mode .cat-tab:hover {{
      background-image:
        repeating-linear-gradient(135deg, rgba(0, 0, 0, 0.03) 0px, rgba(0, 0, 0, 0.03) 2px, transparent 2px, transparent 7px),
        linear-gradient(180deg, #ffffff 0%, #e4e4e7 100%);
      border-color: #ffffff;
      color: #09090b;
      box-shadow: 0 5px 0 #a1a1aa, 0 8px 18px rgba(255, 255, 255, 0.2), inset 0 1px 0 #ffffff;
    }}
    body.dark-mode .cat-tab.active {{
      background-image:
        repeating-linear-gradient(135deg, rgba(0, 0, 0, 0.03) 0px, rgba(0, 0, 0, 0.03) 2px, transparent 2px, transparent 7px),
        linear-gradient(180deg, #ffffff 0%, #e4e4e7 100%);
      border-color: #ffffff;
      color: #09090b;
      box-shadow: 0 3px 0 #a1a1aa, 0 6px 16px rgba(255, 255, 255, 0.24), inset 0 1px 0 #ffffff;
    }}

    /* Botoes de Status: relevo 3D + textura acetinada sutil + destaque por status */
    .status-tab {{
      border: 2px solid #94a3b8;
      background-image:
        repeating-linear-gradient(135deg, rgba(15, 23, 42, 0.026) 0px, rgba(15, 23, 42, 0.026) 2px, transparent 2px, transparent 7px),
        linear-gradient(180deg, #ffffff 0%, #eef2f7 100%);
      color: #1e293b;
      padding: 7px 11px;
      border-radius: 11px;
      font-size: 0.81rem;
      font-weight: 800;
      white-space: nowrap;
      cursor: pointer;
      box-shadow: 0 3px 0 #94a3b8, 0 5px 10px rgba(15, 23, 42, 0.08), inset 0 1px 0 #ffffff;
      transition: transform 0.28s cubic-bezier(0.34, 1.56, 0.64, 1), border-color 0.22s ease, color 0.2s ease, box-shadow 0.22s ease, background 0.22s ease;
    }}
    .status-tab:hover {{
      transform: translateY(-2px) scale(1.025);
      box-shadow: 0 5px 0 #64748b, 0 8px 16px rgba(15, 23, 42, 0.14), inset 0 1px 0 #ffffff;
    }}
    .status-tab:active {{
      transform: translateY(1px) scale(0.98);
      box-shadow: 0 1px 0 #64748b;
    }}
    .status-tab[data-status="all"]:hover {{ border-color: #2563eb; background-image: linear-gradient(120deg, #fff 0%, #fff 45%, #bfdbfe 100%); color: #0f172a; }}
    .status-tab[data-status="disponivel"]:hover {{ border-color: #16a34a; background-image: linear-gradient(120deg, #fff 0%, #fff 45%, #bbf7d0 100%); color: #14532d; }}
    .status-tab[data-status="encerrado"]:hover {{ border-color: #dc2626; background-image: linear-gradient(120deg, #fff 0%, #fff 45%, #fecaca 100%); color: #7f1d1d; }}
    .status-tab[data-status="previsao"]:hover {{ border-color: #d97706; background-image: linear-gradient(120deg, #fff 0%, #fff 45%, #fde68a 100%); color: #78350f; }}
    .status-tab[data-status="nao_publicado"]:hover {{ border-color: #dc2626; background-image: linear-gradient(120deg, #fff 0%, #fff 45%, #fecaca 100%); color: #7f1d1d; }}

    .status-tab.active {{
      color: #ffffff !important;
      transform: translateY(-1px);
    }}
    .status-tab.active[data-status="all"] {{ background: linear-gradient(120deg, #0b2559, #173a7a); border-color: #0b2559; box-shadow: 0 3px 10px rgba(11, 37, 89, 0.35); }}
    .status-tab.active[data-status="disponivel"] {{ background: linear-gradient(120deg, #15803d, #059669); border-color: #14532d; box-shadow: 0 3px 10px rgba(21, 128, 61, 0.35); }}
    .status-tab.active[data-status="encerrado"] {{ background: linear-gradient(120deg, #b91c1c, #dc2626); border-color: #7f1d1d; box-shadow: 0 3px 10px rgba(185, 28, 28, 0.35); }}
    .status-tab.active[data-status="previsao"] {{ background: linear-gradient(120deg, #b45309, #d97706); border-color: #78350f; box-shadow: 0 3px 10px rgba(180, 83, 9, 0.35); }}
    .status-tab.active[data-status="nao_publicado"] {{ background: linear-gradient(120deg, #b91c1c, #dc2626); border-color: #7f1d1d; box-shadow: 0 3px 10px rgba(185, 28, 28, 0.35); }}

    body.dark-mode .status-tab {{
      background: linear-gradient(120deg, #1e2330 0%, #1e2330 48%, #93c5fd 100%);
      background-size: 250% 100%;
      background-position: 0% 50%;
      border-color: #475569;
      color: #f1f5f9;
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.35);
    }}
    body.dark-mode .status-tab[data-status="all"]:hover {{ border-color: #bfdbfe; background-image: linear-gradient(120deg, #1e2330 0%, #1e2330 45%, #93c5fd 100%); color: #0f172a; }}
    body.dark-mode .status-tab[data-status="disponivel"]:hover {{ border-color: #86efac; background-image: linear-gradient(120deg, #1e2330 0%, #1e2330 45%, #86efac 100%); color: #052e16; }}
    body.dark-mode .status-tab[data-status="encerrado"]:hover {{ border-color: #fca5a5; background-image: linear-gradient(120deg, #1e2330 0%, #1e2330 45%, #fca5a5 100%); color: #450a0a; }}
    body.dark-mode .status-tab[data-status="previsao"]:hover {{ border-color: #fde68a; background-image: linear-gradient(120deg, #1e2330 0%, #1e2330 45%, #fde68a 100%); color: #451a03; }}
    body.dark-mode .status-tab[data-status="nao_publicado"]:hover {{ border-color: #fca5a5; background-image: linear-gradient(120deg, #1e2330 0%, #1e2330 45%, #fca5a5 100%); color: #450a0a; }}
    body.dark-mode .status-tab.active[data-status="all"] {{ background: linear-gradient(120deg, #0b2559, #173a7a); border-color: #60a5fa; }}
    body.dark-mode .status-tab.active[data-status="disponivel"] {{ border-color: #4ade80; }}
    body.dark-mode .status-tab.active[data-status="encerrado"] {{ border-color: #f87171; }}
    body.dark-mode .status-tab.active[data-status="previsao"] {{ border-color: #fbbf24; }}
    body.dark-mode .status-tab.active[data-status="nao_publicado"] {{ background: linear-gradient(120deg, #991b1b, #b91c1c); border-color: #f87171; }}
    .search-input {{
      width: 100%;
      padding: 11px 16px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--card);
      font-size: 0.95rem;
      outline: none;
    }}
    .search-input:focus {{
      border-color: var(--navy-light);
      box-shadow: 0 0 0 3px rgba(28, 68, 133, 0.12);
    }}
    .cat-pills-row {{
      display: flex;
      align-items: flex-start;
      gap: 10px;
      padding: 12px 14px;
      background: var(--card);
      border: 2px solid #cbd5e1;
      border-radius: 12px;
      box-shadow: 0 2px 6px rgba(15, 23, 42, 0.05);
    }}
    .master-cat-col {{
      flex: 0 0 185px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }}
    .master-cat-btn {{
      width: 100%;
      border: 2.5px solid var(--navy);
      background: #eef2f7;
      color: var(--navy);
      padding: 8px 13px;
      border-radius: 9px;
      font-size: 0.86rem;
      font-weight: 700;
      cursor: pointer;
      text-align: left;
      transition: all 0.2s ease;
      white-space: nowrap;
      box-shadow: 0 2px 5px rgba(15, 23, 42, 0.08);
    }}
    .master-cat-btn:hover {{
      background: #bfdbfe;
      transform: translateY(-1px);
    }}
    body.dark-mode .master-cat-btn {{
      background: #1a1a1e;
      border-color: #3a3a42;
      color: #f4f4f5;
    }}
    body.dark-mode .master-cat-btn:hover {{
      border-color: #ffffff;
      background: #ffffff;
      color: #09090b;
    }}
    .clear-section-btn {{
      width: 100%;
      border: 2px solid #94a3b8;
      background: #f8fafc;
      color: #475569;
      padding: 5px 10px;
      border-radius: 8px;
      font-size: 0.78rem;
      font-weight: 700;
      cursor: pointer;
      text-align: center;
      transition: all 0.2s ease;
    }}
    .clear-section-btn:hover {{
      background: #fee2e2;
      border-color: #dc2626;
      color: #991b1b;
    }}
    body.dark-mode .clear-section-btn {{
      background: #1e2330;
      border-color: #475569;
      color: #cbd5e1;
    }}
    body.dark-mode .clear-section-btn:hover {{
      background: #fca5a5;
      border-color: #f87171;
      color: #450a0a;
    }}
    /* Botao Erros logo abaixo de Limpar em cada secao */
    .errors-section-btn {{
      width: 100%;
      border: 2px solid #d97706;
      background: #fffbeb;
      color: #92400e;
      padding: 5px 10px;
      border-radius: 8px;
      font-size: 0.78rem;
      font-weight: 800;
      cursor: pointer;
      text-align: center;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 5px;
      transition: all 0.2s ease;
    }}
    .errors-section-btn:hover {{
      background: #fef3c7;
      border-color: #b45309;
      color: #78350f;
      transform: translateY(-1px);
    }}
    .errors-section-btn.is-active {{
      background: linear-gradient(120deg, #b91c1c, #dc2626);
      border-color: #991b1b;
      color: #ffffff;
      box-shadow: 0 3px 10px rgba(220, 38, 38, 0.35);
    }}
    body.dark-mode .errors-section-btn {{
      background: #261f16;
      border-color: #f59e0b;
      color: #fde68a;
    }}
    body.dark-mode .errors-section-btn:hover {{
      background: #f59e0b;
      border-color: #fbbf24;
      color: #1c1917;
    }}
    body.dark-mode .errors-section-btn.is-active {{
      background: linear-gradient(120deg, #dc2626, #ef4444);
      border-color: #fca5a5;
      color: #ffffff;
      box-shadow: 0 3px 12px rgba(239, 68, 68, 0.42);
    }}

    /* Painel de Revisao de Erros do Setor */
    .errors-full-view {{
      display: none;
      max-width: 1180px;
      margin: 18px auto 48px;
      padding: 0 20px;
      flex-direction: column;
      gap: 16px;
    }}
    .errors-full-view.is-visible {{
      display: flex;
    }}
    .errors-hero-card {{
      background: #ffffff;
      border: 2.5px solid #b91c1c;
      border-radius: 16px;
      padding: 18px 22px;
      box-shadow: 0 6px 20px rgba(15, 23, 42, 0.08);
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 14px;
    }}
    .errors-hero-card h2 {{
      margin: 0;
      font-size: 1.22rem;
      font-weight: 900;
      color: #991b1b;
    }}
    .errors-hero-sub {{
      margin: 4px 0 0;
      font-size: 0.84rem;
      color: #475569;
      font-weight: 600;
    }}
    .errors-hero-actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .errors-action-btn {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 8px 15px;
      border-radius: 999px;
      border: 2px solid #0f294a;
      background: #0f294a;
      color: #ffffff;
      font-size: 0.8rem;
      font-weight: 800;
      cursor: pointer;
      transition: all 0.2s ease;
    }}
    .errors-action-btn:hover {{
      background: #1d4ed8;
      border-color: #1d4ed8;
      transform: translateY(-1px);
    }}
    .errors-action-btn.btn-pdf-ok {{
      background: linear-gradient(120deg, #15803d, #059669);
      color: #ffffff;
      border-color: #166534;
      text-decoration: none;
    }}
    .errors-action-btn.btn-pdf-ok:hover {{
      background: linear-gradient(120deg, #16a34a, #10b981);
      border-color: #15803d;
      color: #ffffff;
      transform: translateY(-1px);
    }}
    .errors-action-btn.btn-sec {{
      background: #f8fafc;
      color: #0f172a;
      border-color: #94a3b8;
    }}
    .errors-action-btn.btn-sec:hover {{
      background: #e2e8f0;
      border-color: #475569;
    }}
    .errors-action-btn.btn-close {{
      background: #fee2e2;
      color: #991b1b;
      border-color: #f87171;
    }}
    .errors-action-btn.btn-close:hover {{
      background: #dc2626;
      color: #ffffff;
      border-color: #b91c1c;
    }}
    .errors-block-card {{
      background: #ffffff;
      border: 2.5px solid #cbd5e1;
      border-radius: 14px;
      overflow: hidden;
      box-shadow: 0 4px 14px rgba(15, 23, 42, 0.06);
    }}
    .errors-block-head {{
      background: linear-gradient(90deg, #0f294a 0%, #1e3a8a 100%);
      color: #ffffff;
      padding: 12px 18px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}
    .errors-block-head.page-errs-head {{
      background: linear-gradient(90deg, #991b1b 0%, #dc2626 100%);
    }}
    .errors-block-head h3 {{
      margin: 0;
      font-size: 1rem;
      font-weight: 800;
    }}
    .errors-block-body {{
      padding: 14px 18px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}
    .errors-chamada-title {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      padding: 10px 14px;
      border-radius: 10px;
      background: #f1f5f9;
      border-left: 4px solid #dc2626;
      font-size: 0.88rem;
      font-weight: 800;
      color: #0f172a;
    }}
    .errors-chamada-actions {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }}
    .errors-chamada-actions .btn-link.jelly-chip {{
      font-size: 0.82rem;
      padding: 6px 14px;
      text-decoration: none;
    }}
    .errors-chamada-actions .btn-link.jelly-chip.btn-pdf-corrected {{
      /* Mesma borda e visual neutro do botao "Abrir PDF original" ao lado */
    }}
    .errors-chamada-actions .btn-link.jelly-chip.btn-pdf-corrected .jelly-dot {{
      background: #15803d;
      box-shadow: 0 0 0 3px rgba(21, 128, 61, 0.16);
    }}
    .errors-table {{
      width: 100%;
      border-collapse: collapse;
      table-layout: fixed;
    }}
    .errors-table th {{
      background: #f8fafc;
      color: #0f294a;
      font-size: 0.76rem;
      font-weight: 800;
      text-transform: uppercase;
      text-align: left;
      padding: 9px 12px;
      border: 2px solid #94a3b8;
    }}
    .errors-table td {{
      padding: 9px 12px;
      border: 2px solid #cbd5e1;
      font-size: 0.85rem;
      color: #0f172a;
      vertical-align: top;
      line-height: 1.45;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .errors-table td code {{
      font-family: Consolas, "Courier New", monospace;
      font-size: 0.84rem;
      white-space: normal;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .err-type-badge {{
      display: inline-block;
      padding: 0;
      background: transparent;
      color: #0f172a;
      font-size: 0.82rem;
      font-weight: 800;
      white-space: normal;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .err-wrong-mark {{
      color: #dc2626;
      font-weight: 800;
      background: #fee2e2;
      padding: 1px 4px;
      border-radius: 4px;
    }}
    .errors-txt-box {{
      background: #ffffff;
      border: 2px solid #cbd5e1;
      border-radius: 14px;
      padding: 14px 18px;
    }}
    .errors-txt-box summary {{
      cursor: pointer;
      font-weight: 800;
      font-size: 0.88rem;
      color: #0f294a;
    }}
    .errors-txt-pre {{
      margin: 12px 0 0;
      padding: 14px;
      background: #f8fafc;
      border: 1.5px solid #cbd5e1;
      border-radius: 8px;
      white-space: pre-wrap;
      font-family: Consolas, "Courier New", monospace;
      font-size: 0.8rem;
      max-height: 440px;
      overflow-y: auto;
      color: #1e293b;
    }}
    .master-cat-btn.active-green {{
      background: linear-gradient(120deg, #16a34a, #059669);
      border-color: #15803d;
      color: #ffffff;
      box-shadow: 0 3px 10px rgba(22, 163, 74, 0.35);
    }}
    body.dark-mode .master-cat-btn.active-green {{
      border-color: #4ade80;
      box-shadow: 0 0 14px rgba(34, 197, 94, 0.35);
    }}
    .pills {{
      position: relative;
      flex: 1;
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(275px, 1fr));
      gap: 9px;
      align-items: stretch;
    }}
    /* Gooey Nav effect layer for process buttons */
    .gooey-fx-layer {{
      position: absolute;
      inset: 0;
      pointer-events: none;
      z-index: 4;
      overflow: visible;
      filter: url(#gooey-nav-filter);
    }}
    .gooey-trail-pill {{
      position: absolute;
      border-radius: 999px;
      background: #2563eb;
      opacity: 0.92;
      pointer-events: none;
      transition: left 0.42s cubic-bezier(0.22, 1.12, 0.36, 1),
                  top 0.42s cubic-bezier(0.22, 1.12, 0.36, 1),
                  width 0.42s cubic-bezier(0.22, 1.12, 0.36, 1),
                  height 0.42s cubic-bezier(0.22, 1.12, 0.36, 1),
                  opacity 0.36s ease 0.16s,
                  transform 0.38s cubic-bezier(0.22, 1.12, 0.36, 1);
    }}
    body.dark-mode .gooey-trail-pill {{
      background: #ffffff;
    }}
    .gooey-particle {{
      position: absolute;
      width: 14px;
      height: 14px;
      margin-left: -7px;
      margin-top: -7px;
      border-radius: 50%;
      pointer-events: none;
      animation: gooeyParticleFly var(--g-time, 680ms) cubic-bezier(0.16, 1, 0.3, 1) forwards;
    }}
    .gooey-point {{
      display: block;
      width: 100%;
      height: 100%;
      border-radius: 50%;
      background: var(--g-color, #2563eb);
      animation: gooeyPointScale var(--g-time, 680ms) ease forwards;
    }}
    @keyframes gooeyParticleFly {{
      0% {{
        transform: translate(0, 0) rotate(0deg);
        opacity: 1;
      }}
      70% {{
        transform: translate(var(--g-end-x), var(--g-end-y)) rotate(var(--g-rot, 40deg));
        opacity: 1;
      }}
      100% {{
        transform: translate(calc(var(--g-end-x) * 1.15), calc(var(--g-end-y) * 1.15)) rotate(var(--g-rot, 40deg));
        opacity: 0;
      }}
    }}
    @keyframes gooeyPointScale {{
      0% {{
        transform: scale(0.2);
      }}
      28% {{
        transform: scale(var(--g-scale, 1.15));
      }}
      68% {{
        transform: scale(calc(var(--g-scale, 1.15) * 0.72));
      }}
      100% {{
        transform: scale(0);
      }}
    }}
    /* Pills de processos: formato capsula arredondada (Transitions.dev) em todos os modos */
    .pill {{
      position: relative;
      z-index: 2;
      display: flex;
      align-items: center;
      gap: 10px;
      text-align: left;
      border: 2px solid #94a3b8;
      background-color: #ffffff;
      background-image: linear-gradient(120deg, #ffffff 0%, #ffffff 45%, #f3e8ff 76%, #fce7f3 100%);
      background-size: 250% 100%;
      background-position: 0% 50%;
      color: #0f172a;
      padding: 9px 18px 9px 11px;
      border-radius: 999px;
      font-size: 0.83rem;
      font-weight: 600;
      line-height: 1.25;
      cursor: pointer;
      box-shadow: 0 2px 5px rgba(15, 23, 42, 0.07);
      transition: background-position 0.35s ease, background-color 0.2s ease, border-color 0.25s ease, color 0.2s ease, transform 0.15s ease, box-shadow 0.2s ease;
    }}
    .pill:hover {{
      background-position: 100% 50%;
      border-color: #7c3aed;
      color: #5b21b6;
      transform: translateY(-1px);
      box-shadow: 0 4px 10px rgba(124, 58, 237, 0.2);
    }}
    .pill-num {{
      flex: 0 0 auto;
      min-width: 26px;
      height: 26px;
      padding: 0 6px;
      border-radius: 50%;
      background: #e2e8f0;
      color: var(--navy);
      font-size: 0.78rem;
      font-weight: 800;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      transition: background-color 0.2s ease, color 0.2s ease;
    }}
    .pill-label {{
      flex: 1;
      min-width: 0;
    }}
    .pill.active .pill-num {{
      background: rgba(255, 255, 255, 0.22);
      color: #ffffff;
    }}
    .pill.active {{
      background: linear-gradient(120deg, #0f2b5b, #1d4ed8) !important;
      border-color: #0f2b5b !important;
      color: #ffffff !important;
      box-shadow: 0 3px 10px rgba(15, 43, 91, 0.3);
    }}
    /* Modo Escuro: esquema monocromatico Preto <-> Branco (estilo Notify/Clear e Transitions.dev) */
    body.dark-mode .pill {{
      border: 2px solid #383840;
      background-color: #1a1a1e;
      background-image: none;
      color: #f4f4f5;
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.35);
    }}
    body.dark-mode .pill:hover {{
      background-color: #ffffff;
      background-image: none;
      border-color: #ffffff;
      color: #09090b;
      transform: translateY(-1px);
      box-shadow: 0 4px 16px rgba(255, 255, 255, 0.22);
    }}
    body.dark-mode .pill-num {{
      background: #2b2b33;
      color: #e4e4e7;
    }}
    body.dark-mode .pill:hover .pill-num {{
      background: #09090b;
      color: #ffffff;
    }}
    body.dark-mode .pill.active {{
      background: #ffffff !important;
      border-color: #ffffff !important;
      color: #09090b !important;
      box-shadow: 0 4px 18px rgba(255, 255, 255, 0.28) !important;
    }}
    body.dark-mode .pill.active .pill-num {{
      background: #09090b !important;
      color: #ffffff !important;
    }}
    main {{
      max-width: 1180px;
      margin: 20px auto 48px;
      padding: 0 20px;
      display: flex;
      flex-direction: column;
      gap: 28px;
    }}
    .cat-section {{
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}
    .cat-section-header {{
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      border-bottom: 2px solid var(--navy);
      padding-bottom: 6px;
    }}
    .cat-section-header h2 {{
      margin: 0;
      font-size: 1.25rem;
      color: var(--navy);
    }}
    .cat-section-count {{
      font-size: 0.84rem;
      font-weight: 600;
      color: var(--muted);
    }}
    .cards-stack {{
      display: flex;
      flex-direction: column;
      gap: 16px;
    }}
    /* === TESTE V2: Card Nav no processo + Relevo/animacao jelly-chip nos botoes (mantendo cores originais) === */
    .chamada-header.proc-header-v2 {{
      flex-direction: column;
      align-items: stretch;
      gap: 10px;
    }}
    .proc-header-top-row {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}
    .card-nav-proc {{
      width: 100%;
    }}
    .card-nav-proc .proc-nav-title {{
      font-size: 1.04rem;
      font-weight: 800;
      color: var(--navy);
      display: inline-flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
      text-align: left;
    }}
    .proc-cascade-hint {{
      font-size: 0.74rem;
      font-weight: 700;
      padding: 2px 9px;
      border-radius: 999px;
      background: #e2e8f0;
      color: #1e293b;
    }}
    .proc-cascade-bar {{
      padding: 4px 14px 14px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
    }}
    .proc-cascade-label {{
      font-size: 0.76rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: #475569;
    }}
    .proc-cascade-pills.jelly-group {{
      display: inline-flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
      padding: 5px;
      border-radius: 999px;
      background: #f1f5f9;
      border: 2px solid #cbd5e1;
      box-shadow: inset 0 2px 4px rgba(15, 23, 42, 0.05);
    }}
    .cham-cascade-pill {{
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 8px 16px;
      border-radius: 999px;
      border: 2px solid #94a3b8;
      background: linear-gradient(180deg, #ffffff 0%, #eef2f7 100%);
      color: #0f172a;
      font-family: inherit;
      font-size: 0.84rem;
      font-weight: 800;
      cursor: pointer;
      box-shadow: 0 3px 8px rgba(15, 23, 42, 0.09), inset 0 1px 0 #ffffff;
      transform-origin: center center;
      transition: transform 0.34s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.22s ease, border-color 0.22s ease, box-shadow 0.22s ease, color 0.2s ease;
      will-change: transform;
      user-select: none;
    }}
    .cham-cascade-pill:hover {{
      transform: scale(1.045, 1.03);
      border-color: #4f46e5;
      background: linear-gradient(180deg, #ffffff 0%, #e0e7ff 100%);
      box-shadow: 0 6px 14px rgba(79, 70, 229, 0.16), inset 0 1px 0 #ffffff;
    }}
    .cham-cascade-pill:active {{
      transform: scale(0.97);
    }}
    .cham-cascade-pill.is-active {{
      background: linear-gradient(180deg, #1b3a6b 0%, #0f294a 100%);
      border-color: #0c223f;
      color: #ffffff;
      box-shadow: 0 4px 10px rgba(15, 41, 74, 0.24), inset 0 1px 0 rgba(255, 255, 255, 0.24);
    }}
    .cham-cascade-pill.is-active:hover {{
      background: linear-gradient(180deg, #224a87 0%, #143662 100%);
      border-color: #0c223f;
      color: #ffffff;
      box-shadow: 0 7px 16px rgba(15, 41, 74, 0.3), inset 0 1px 0 rgba(255, 255, 255, 0.32);
    }}
    .cham-cascade-pill.pill-all {{
      order: -1;
      flex-shrink: 0;
    }}
    .cham-cascade-pill .cc-dot {{
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: #94a3b8;
      flex-shrink: 0;
      transition: transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1), box-shadow 0.2s ease;
    }}
    .cham-cascade-pill:hover .cc-dot {{
      transform: scale(1.26);
    }}
    .cham-cascade-pill.status-disponivel .cc-dot {{ background: #16a34a; box-shadow: 0 0 0 3px rgba(22, 163, 74, 0.25); }}
    .cham-cascade-pill.status-encerrado .cc-dot {{ background: #dc2626; box-shadow: 0 0 0 3px rgba(220, 38, 38, 0.25); }}
    .cham-cascade-pill.status-previsao .cc-dot {{ background: #d97706; box-shadow: 0 0 0 3px rgba(217, 119, 6, 0.25); }}
    .cham-cascade-pill .cc-date {{
      font-size: 0.74rem;
      font-weight: 600;
      opacity: 0.8;
    }}
    .cham-cascade-pill.is-active .cc-date {{
      opacity: 0.94;
    }}

    /* Relevo + animacao elastica (estilo jelly-chip) nos botoes laterais das secoes mantendo cores originais */
    .master-cat-btn,
    .clear-section-btn,
    .errors-section-btn {{
      box-shadow: 0 4px 10px rgba(15, 23, 42, 0.16), inset 0 1px 0 rgba(255, 255, 255, 0.22);
      transform-origin: center center;
      transition: transform 0.34s cubic-bezier(0.34, 1.56, 0.64, 1), box-shadow 0.22s ease, background 0.22s ease, border-color 0.22s ease, color 0.2s ease;
      will-change: transform;
    }}
    .master-cat-btn:hover,
    .clear-section-btn:hover,
    .errors-section-btn:hover {{
      transform: scale(1.045, 1.03);
      box-shadow: 0 7px 16px rgba(15, 23, 42, 0.24), inset 0 1px 0 rgba(255, 255, 255, 0.32);
    }}
    .master-cat-btn:active,
    .clear-section-btn:active,
    .errors-section-btn:active {{
      transform: scale(0.97);
    }}
    body.dark-mode .master-cat-btn,
    body.dark-mode .clear-section-btn,
    body.dark-mode .errors-section-btn {{
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.42), inset 0 1px 0 rgba(255, 255, 255, 0.16);
    }}
    body.dark-mode .master-cat-btn:hover,
    body.dark-mode .clear-section-btn:hover,
    body.dark-mode .errors-section-btn:hover {{
      box-shadow: 0 8px 18px rgba(0, 0, 0, 0.55), inset 0 1px 0 rgba(255, 255, 255, 0.24);
    }}

    @keyframes bttGlowSpin {{
      0% {{ transform: translate(-50%, -50%) rotate(0deg); }}
      100% {{ transform: translate(-50%, -50%) rotate(360deg); }}
    }}
    @keyframes bttArrowUp {{
      0%, 100% {{ transform: translateY(2px); }}
      50% {{ transform: translateY(-4px); }}
    }}
    .back-to-top-btn {{
      position: fixed;
      right: 24px;
      bottom: 26px;
      z-index: 950;
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 11px 20px;
      border-radius: 999px;
      border: 2px solid rgba(56, 189, 248, 0.55);
      background: linear-gradient(180deg, #e0f2fe 0%, #bae6fd 100%);
      color: #0c4a6e;
      font-family: inherit;
      font-size: 0.86rem;
      font-weight: 800;
      cursor: pointer;
      overflow: hidden;
      isolation: isolate;
      box-shadow: 0 8px 24px rgba(14, 165, 233, 0.24), 0 0 0 2px rgba(125, 211, 252, 0.28);
      opacity: 0;
      pointer-events: none;
      transform: translateY(14px);
      transition: opacity 0.24s ease, transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1), box-shadow 0.2s ease;
    }}
    .back-to-top-btn::before {{
      content: "";
      position: absolute;
      left: 50%;
      top: 50%;
      width: 240%;
      aspect-ratio: 1;
      background: conic-gradient(
        from 0deg,
        transparent 0deg 220deg,
        rgba(56, 189, 248, 0.25) 255deg,
        #38bdf8 300deg,
        #ffffff 332deg,
        #0284c7 352deg,
        transparent 360deg
      );
      animation: bttGlowSpin 3.2s linear infinite;
      z-index: -2;
      pointer-events: none;
    }}
    .back-to-top-btn::after {{
      content: "";
      position: absolute;
      inset: 3px;
      border-radius: 999px;
      background: linear-gradient(180deg, #e0f2fe 0%, #bae6fd 100%);
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.85);
      z-index: -1;
      pointer-events: none;
    }}
    .back-to-top-btn .btt-arrow {{
      display: inline-block;
      font-size: 1.08rem;
      line-height: 1;
      font-weight: 900;
      animation: bttArrowUp 1.35s ease-in-out infinite;
    }}
    .back-to-top-btn.is-visible {{
      opacity: 1;
      pointer-events: auto;
      transform: translateY(0);
    }}
    .back-to-top-btn:hover {{
      transform: scale(1.045, 1.03);
      box-shadow: 0 10px 28px rgba(14, 165, 233, 0.34), 0 0 0 3px rgba(56, 189, 248, 0.35);
    }}
    body.dark-mode .back-to-top-btn {{
      border-color: rgba(125, 211, 252, 0.55);
      color: #0c4a6e;
      box-shadow: 0 8px 28px rgba(56, 189, 248, 0.28), 0 0 0 2px rgba(125, 211, 252, 0.25);
    }}
    body.dark-mode .back-to-top-btn::after {{
      background: linear-gradient(180deg, #e0f2fe 0%, #bae6fd 100%);
    }}
    /* Garante que CALENDARIO + TELEFONES + TODOS OS STATUS fiquem sempre fixos na mesma linha ao recolher/mostrar botoes */
    @media (min-width: 1180px) {{
      .top-filter-row {{
        flex-wrap: nowrap !important;
        align-items: flex-start;
        gap: 10px;
      }}
      .top-filter-main-grid {{
        flex-wrap: nowrap !important;
        gap: 12px;
      }}
    }}
    @media (min-width: 820px) {{
      .cat-tabs,
      .status-tabs {{
        flex-wrap: nowrap !important;
      }}
    }}
    .cat-tab {{
      white-space: nowrap;
    }}
    .collapse-pills-btn {{
      width: 248px;
      min-width: 248px;
      justify-content: space-between;
      flex-shrink: 0;
    }}
    .cal-phone-stack {{
      flex-shrink: 0;
    }}
    /* === TESTE V2: Cabecalho superior em preto fosco clean (#141517 fixo) + Number pop-in + Texts reveal === */
    @keyframes numPopIn {{
      0% {{
        opacity: 0;
        transform: scale(0.45) translateY(18px);
        filter: blur(6px);
      }}
      68% {{
        opacity: 1;
        transform: scale(1.06) translateY(-2px);
        filter: blur(0);
      }}
      100% {{
        opacity: 1;
        transform: scale(1) translateY(0);
        filter: blur(0);
      }}
    }}
    @keyframes textRevealUp {{
      0% {{
        opacity: 0;
        transform: translateY(115%);
      }}
      100% {{
        opacity: 1;
        transform: translateY(0%);
      }}
    }}
    header,
    body.dark-mode header {{
      background-color: #141517 !important;
      background-image: none !important;
      color: #f8fafc !important;
      padding: 20px 24px 14px;
      box-shadow: 0 4px 18px rgba(0, 0, 0, 0.25);
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
    }}
    .cal-ticker,
    .cal-ticker.theme-today,
    .cal-ticker.cal-pal-0,
    .cal-ticker.cal-pal-1,
    .cal-ticker.cal-pal-2,
    .cal-ticker.cal-pal-3,
    .cal-ticker.cal-pal-4,
    .cal-ticker.cal-pal-5 {{
      background: #141517 !important;
      background-image: none !important;
      border: 1px solid rgba(255, 255, 255, 0.1) !important;
      border-radius: 14px;
      box-shadow: none !important;
      min-height: 104px;
      padding: 0;
    }}
    .cal-weekday-block {{
      display: none !important;
    }}
    .cal-day-num-block {{
      background: transparent !important;
      border-right: 1px solid rgba(255, 255, 255, 0.14) !important;
      min-width: 196px;
      padding: 16px 24px;
      display: flex;
      flex-direction: column;
      justify-content: center;
      align-items: center;
      gap: 6px;
    }}
    .cal-date-num {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-family: "Plus Jakarta Sans", "Segoe UI", sans-serif;
      font-size: 2.35rem !important;
      font-weight: 800;
      letter-spacing: -0.02em;
      line-height: 1.05;
      color: #ffffff;
      white-space: nowrap;
    }}
    /* Roleta (odometer/slot) para os digitos da data no topo */
    .cal-reel-win {{
      display: inline-block;
      height: 1.08em;
      overflow: hidden;
      vertical-align: middle;
    }}
    .cal-reel-strip {{
      display: flex;
      flex-direction: column;
      align-items: center;
      transform: translateY(0);
      will-change: transform;
    }}
    .cal-reel-cell {{
      display: block;
      height: 1.08em;
      line-height: 1.08em;
      text-align: center;
    }}
    .cal-reel-sep {{
      display: inline-block;
      padding: 0 1px;
      line-height: 1.08em;
    }}
    /* Animacao Texts reveal nos numeros do painel de estatisticas */
    .stat-num {{
      overflow: hidden;
      display: inline-flex;
      align-items: center;
    }}
    .stat-reveal-inner {{
      display: inline-block;
      animation: textRevealUp 0.62s cubic-bezier(0.16, 1, 0.3, 1) forwards;
    }}
    .num-pop-char {{
      display: inline-block;
      opacity: 0;
      animation: numPopIn 0.54s cubic-bezier(0.22, 1.38, 0.36, 1) forwards;
      animation-delay: calc(var(--ci, 0) * 48ms);
    }}
    .cal-date-sub-row {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 0.72rem;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: #94a3b8;
    }}
    .cal-day-tag-inline {{
      padding: 2px 7px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.1);
      color: #e2e8f0;
      font-size: 0.66rem;
      font-weight: 800;
    }}
    .cal-day-tag-inline.is-today {{
      background: rgba(56, 189, 248, 0.2);
      color: #7dd3fc;
    }}
    .cal-content-col {{
      background: transparent !important;
      padding: 14px 22px 16px;
    }}
    .cal-top-meta {{
      border-bottom: 1px solid rgba(255, 255, 255, 0.1) !important;
      color: #94a3b8 !important;
    }}
    .cal-top-meta strong {{
      color: #e2e8f0;
    }}
    .cal-btn {{
      background: rgba(255, 255, 255, 0.06) !important;
      border: 1px solid rgba(255, 255, 255, 0.14) !important;
      color: #e2e8f0 !important;
    }}
    .cal-btn:hover {{
      background: rgba(255, 255, 255, 0.16) !important;
      color: #ffffff !important;
    }}
    .cal-event-text {{
      color: #f8fafc !important;
      font-size: 1.08rem;
      font-weight: 700;
      line-height: 1.45;
      margin: 8px 0 0;
      opacity: 1 !important;
    }}
    .tr-mask {{
      display: inline-block;
      overflow: hidden;
      vertical-align: bottom;
      padding-bottom: 2px;
      margin-right: 0.3em;
    }}
    .tr-word {{
      display: inline-block;
      opacity: 0;
      transform: translateY(115%);
      animation: textRevealUp 0.78s cubic-bezier(0.16, 1, 0.3, 1) forwards;
      animation-delay: calc(var(--wi, 0) * 68ms);
    }}
    .cal-progress-track {{
      background: rgba(255, 255, 255, 0.08) !important;
      height: 2px !important;
    }}
    .cal-progress-bar {{
      background: rgba(255, 255, 255, 0.55) !important;
    }}
    .header-meta-footer {{
      color: #94a3b8 !important;
    }}
    .header-meta-footer strong {{
      color: #f1f5f9 !important;
    }}
    /* === TESTE V2: Botao MODOS (Gooey plus menu) + Modo Especial (espiral de letras nas bordas laterais) === */
    .gooey-modes-wrap {{
      position: relative;
      display: inline-flex;
      align-items: center;
      justify-content: flex-end;
      height: 36px;
      z-index: 40;
    }}
    .gooey-modes-blobs {{
      position: absolute;
      inset: -10px -10px -10px -290px;
      pointer-events: none;
      filter: url(#gooey-modes-filter);
      display: flex;
      align-items: center;
      justify-content: flex-end;
      padding-right: 10px;
    }}
    .gooey-blob-main {{
      width: 108px;
      height: 34px;
      border-radius: 999px;
      background: #272930;
    }}
    .gooey-blob-item {{
      position: absolute;
      right: 14px;
      width: 84px;
      height: 32px;
      border-radius: 999px;
      background: #272930;
      transform: translateX(0) scale(0.5);
      opacity: 0;
      transition: transform 0.48s cubic-bezier(0.34, 1.48, 0.64, 1), opacity 0.28s ease;
    }}
    .gooey-modes-wrap.is-open .gooey-blob-item.b-1 {{ transform: translateX(-114px) scale(1); opacity: 1; transition-delay: 0.02s; }}
    .gooey-modes-wrap.is-open .gooey-blob-item.b-2 {{ transform: translateX(-204px) scale(1); opacity: 1; transition-delay: 0.06s; }}
    .gooey-modes-wrap.is-open .gooey-blob-item.b-3 {{ transform: translateX(-296px) scale(1); opacity: 1; transition-delay: 0.1s; }}

    .gooey-modes-items {{
      position: relative;
      display: inline-flex;
      align-items: center;
      z-index: 2;
    }}
    .gooey-mode-opt {{
      position: absolute;
      right: 4px;
      height: 32px;
      padding: 0 12px;
      border-radius: 999px;
      border: 1.5px solid rgba(255, 255, 255, 0.16);
      background: #23252b;
      color: #e2e8f0;
      font-family: inherit;
      font-size: 0.77rem;
      font-weight: 800;
      white-space: nowrap;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      opacity: 0;
      pointer-events: none;
      transform: translateX(0) scale(0.55);
      transition: transform 0.48s cubic-bezier(0.34, 1.48, 0.64, 1), opacity 0.25s ease, background 0.18s ease, border-color 0.18s ease, color 0.18s ease;
    }}
    .gooey-modes-wrap.is-open .gooey-mode-opt {{
      opacity: 1;
      pointer-events: auto;
    }}
    .gooey-modes-wrap.is-open .gooey-mode-opt[data-mode="special"] {{ transform: translateX(-114px) scale(1); transition-delay: 0.02s; }}
    .gooey-modes-wrap.is-open .gooey-mode-opt[data-mode="dark"] {{ transform: translateX(-208px) scale(1); transition-delay: 0.06s; }}
    .gooey-modes-wrap.is-open .gooey-mode-opt[data-mode="light"] {{ transform: translateX(-298px) scale(1); transition-delay: 0.1s; }}
    .gooey-mode-opt:hover {{
      background: #333742;
      border-color: rgba(255, 255, 255, 0.45);
      color: #ffffff;
    }}
    .gooey-mode-opt.is-active {{
      background: #ffffff;
      border-color: #ffffff;
      color: #0f172a;
      box-shadow: 0 0 12px rgba(255, 255, 255, 0.25);
    }}
    .gooey-mode-opt[data-mode="special"].is-active {{
      background: linear-gradient(120deg, #e0f2fe, #bae6fd);
      border-color: #7dd3fc;
      color: #0c4a6e;
      box-shadow: 0 0 14px rgba(56, 189, 248, 0.35);
    }}
    .gooey-modes-main-btn {{
      position: relative;
      z-index: 4;
      height: 34px;
      padding: 0 14px 0 10px;
      border-radius: 999px;
      border: 1.5px solid rgba(255, 255, 255, 0.24);
      background: #23252b;
      color: #f8fafc;
      font-family: inherit;
      font-size: 0.78rem;
      font-weight: 800;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      box-shadow: 0 3px 10px rgba(0, 0, 0, 0.35);
      transition: background 0.2s ease, border-color 0.2s ease, transform 0.25s cubic-bezier(0.34, 1.56, 0.64, 1);
    }}
    .gooey-modes-main-btn:hover {{
      background: #2f323b;
      border-color: rgba(255, 255, 255, 0.45);
      transform: scale(1.04);
    }}
    .gooey-plus-icon {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 20px;
      height: 20px;
      border-radius: 50%;
      background: rgba(255, 255, 255, 0.14);
      color: #ffffff;
      font-size: 0.98rem;
      font-weight: 900;
      line-height: 1;
      transition: transform 0.38s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.2s ease;
    }}
    .gooey-modes-wrap.is-open .gooey-plus-icon {{
      transform: rotate(45deg);
      background: #ffffff;
      color: #141517;
    }}

    /* Modo Especial: fundo full-screen com onda espiral lenta fluindo para a direita + topo alinhado ao centro (1180px) */
    .special-spiral-bg {{
      display: none;
      position: fixed;
      inset: 0;
      width: 100vw;
      height: 100vh;
      pointer-events: none;
      overflow: hidden;
      z-index: 0;
    }}
    body.special-mode .special-spiral-bg {{
      display: block;
    }}
    .special-spiral-bg canvas {{
      width: 100%;
      height: 100%;
      display: block;
    }}
    /* Alinha o cabecalho e a barra de busca ao centro (1180px) em TODOS os modos (Claro, Escuro e Especial) */
    header {{
      max-width: 1180px;
      margin: 0 auto;
      border-radius: 0 0 16px 16px;
      border-left: 1px solid rgba(255, 255, 255, 0.08);
      border-right: 1px solid rgba(255, 255, 255, 0.08);
    }}
    .sticky-search-bar {{
      max-width: 1180px;
      margin-left: auto;
      margin-right: auto;
      border-radius: 14px;
      border: 1px solid var(--border);
    }}
    body.dark-mode .sticky-search-bar {{
      background: rgba(22, 23, 26, 0.92);
      border: 1px solid rgba(255, 255, 255, 0.1);
    }}
    body.special-mode header {{
      background-color: rgba(20, 21, 23, 0.92) !important;
      backdrop-filter: blur(6px);
    }}
    body.special-mode .sticky-search-bar {{
      background: rgba(22, 23, 26, 0.86);
      backdrop-filter: blur(6px);
      border: 1px solid rgba(255, 255, 255, 0.08);
    }}
    body.special-mode .cat-pills-row {{
      background: rgba(24, 26, 32, 0.82);
      backdrop-filter: blur(4px);
    }}
    body.special-mode .stats-panel {{
      background: transparent;
      backdrop-filter: none;
    }}
    header,
    .stats-bar,
    .selected-proc-wrap,
    .sticky-search-bar,
    .controls,
    .calendar-full-view,
    .phones-full-view,
    .errors-full-view,
    #cardsContainer {{
      position: relative;
      z-index: 2;
    }}
    .chamada-card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow: hidden;
      box-shadow: 0 1px 4px rgba(15, 23, 42, 0.04);
    }}
    .card-unpublished {{
      opacity: 0.82;
      background: #fafbfd;
    }}
    .card-expired {{
      border: 2px solid var(--exp-border);
      border-left: 6px solid var(--exp-border);
      background: #fffafa;
    }}
    .card-expired .chamada-header {{
      background: var(--exp-bg);
      border-bottom-color: #fecaca;
    }}
    .card-expired .chamada-header h3 {{
      color: var(--exp-fg);
    }}
    .chamada-header {{
      padding: 14px 20px;
      background: #f8fafc;
      border-bottom: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
    }}
    .eyebrow-row {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .cat-tag {{
      font-size: 0.7rem;
      font-weight: 700;
      text-transform: uppercase;
      padding: 2px 7px;
      border-radius: 4px;
      letter-spacing: 0.04em;
    }}
    .cat-ebap {{ background: #dbeafe; color: #1e40af; }}
    .cat-grad {{ background: #ede9fe; color: #5b21b6; }}
    .proc-eyebrow {{
      font-size: 0.8rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      color: var(--navy-light);
    }}
    .chamada-header h3 {{
      margin: 4px 0 0;
      font-size: 1.15rem;
      color: var(--navy);
    }}
    .badge {{
      padding: 5px 12px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
    }}
    .badge-ok {{ background: var(--ok-bg); color: var(--ok-fg); }}
    .badge-wait {{ background: var(--wait-bg); color: var(--wait-fg); }}
    .badge-gray {{ background: var(--gray-bg); color: var(--gray-fg); }}
    .badge-expired {{ background: #fee2e2; color: var(--exp-fg); border: 1px solid #fca5a5; }}
    .expired-box {{
      background: var(--exp-bg);
      border: 2px solid #f87171;
    }}
    .expired-box .section-title, .expired-box .reg-text {{
      color: var(--exp-fg);
    }}
    .inline-expired-tag {{
      display: inline-block;
      margin-left: 8px;
      padding: 2px 8px;
      border-radius: 999px;
      background: #dc2626;
      color: #fff;
      font-size: 0.72rem;
      font-weight: 700;
      vertical-align: middle;
    }}
    .data-table tbody tr.row-expired td {{
      background: #fef2f2;
      color: var(--exp-fg);
    }}
    .data-table tbody tr.row-expired td.col-data,
    .data-table tbody tr.row-expired td.col-data-wide,
    .data-table tbody tr.row-expired td.col-mes {{
      color: #b91c1c;
    }}
    /* Linha do dia atual: contorno verde vivo ao redor de toda a linha */
    .data-table tbody tr.row-today {{
      outline: 3px solid #16a34a;
      outline-offset: -1px;
    }}
    .data-table tbody tr.row-today td {{
      border-top: 2.5px solid #16a34a !important;
      border-bottom: 2.5px solid #16a34a !important;
      background: #ffffff;
    }}
    .data-table tbody tr.row-today td:first-child {{
      border-left: 3.5px solid #16a34a !important;
    }}
    .data-table tbody tr.row-today td:last-child {{
      border-right: 3.5px solid #16a34a !important;
    }}
    .chamada-body {{
      padding: 16px 20px;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }}
    .docs-fixed-box {{
      background: #f8fafc;
      border: 1.5px solid #cbd5e1;
      border-left: 5px solid var(--navy);
    }}
    .fixed-hint {{
      font-size: 0.78rem;
      font-weight: 500;
      color: var(--muted);
    }}
    .chamadas-list {{
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}
    .chamada-subcard {{
      border: 2px solid #cbd5e1;
      border-radius: 10px;
      overflow: hidden;
      background: #ffffff;
    }}
    .subcard-active {{
      border-color: #86efac;
      border-left: 6px solid #16a34a;
    }}
    .subcard-expired {{
      border-color: var(--exp-border);
      border-left: 6px solid var(--exp-border);
      background: #fffafa;
    }}
    .subcard-wait {{
      border-color: #fcd34d;
      border-left: 6px solid #d97706;
    }}
    .subcard-header {{
      padding: 11px 16px;
      background: #f8fafc;
      border-bottom: 1.5px solid #e2e8f0;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .subcard-expired .subcard-header {{
      background: var(--exp-bg);
      border-bottom-color: #fecaca;
    }}
    .subcard-active .subcard-header {{
      background: #f0fdf4;
      border-bottom-color: #bbf7d0;
    }}
    .subcard-title-group {{
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
      min-width: 0;
    }}
    .subcard-top-actions {{
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
    }}
    .subcard-pdf-top-btn {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 12px 4px 9px;
      border-radius: 999px;
      background: linear-gradient(180deg, #1b3a6b 0%, #0f294a 100%);
      border: 1.5px solid #0c223f;
      color: #ffffff !important;
      font-size: 0.74rem;
      font-weight: 800;
      letter-spacing: 0.01em;
      text-decoration: none;
      white-space: nowrap;
      box-shadow: 0 2px 6px rgba(15, 41, 74, 0.22), inset 0 1px 0 rgba(255, 255, 255, 0.24);
      transition: transform 0.25s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.2s ease, box-shadow 0.2s ease;
    }}
    .subcard-pdf-top-btn:hover {{
      background: linear-gradient(180deg, #244d8f 0%, #163a68 100%);
      transform: translateY(-1px) scale(1.03);
      box-shadow: 0 4px 10px rgba(15, 41, 74, 0.3), inset 0 1px 0 rgba(255, 255, 255, 0.32);
    }}
    .subcard-pdf-top-btn:active {{
      transform: scale(0.97);
    }}
    .subcard-pdf-dot {{
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #60a5fa;
      box-shadow: 0 0 0 2px rgba(96, 165, 250, 0.28);
      flex-shrink: 0;
    }}
    .subcard-header h4 {{
      margin: 0;
      font-size: 1.05rem;
      font-weight: 700;
      color: var(--navy);
    }}
    .subcard-proc-name {{
      font-size: 0.9rem;
      font-weight: 500;
      color: var(--muted);
      margin-left: 4px;
    }}
    .subcard-expired .subcard-header h4 {{
      color: var(--exp-fg);
    }}
    .subcard-expired .subcard-proc-name {{
      color: #b91c1c;
      opacity: 0.85;
    }}
    .subcard-body {{
      padding: 14px 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}
    .pdf-subdivider {{
      font-weight: 700;
      font-size: 0.95rem;
      color: var(--navy);
      padding-top: 8px;
      border-top: 2px dashed var(--border);
    }}
    .pdf-subdivider:first-child {{ border-top: none; padding-top: 0; }}
    .section-box {{
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px 16px;
      background: #fff;
    }}
    .highlight-box {{
      background: var(--accent-bg);
      border-color: var(--accent-border);
    }}
    .next-call-box {{
      background: #f8fafc;
      border-left: 4px solid var(--navy-light);
    }}
    .section-title {{
      font-size: 0.9rem;
      font-weight: 700;
      color: var(--navy);
      margin-bottom: 8px;
    }}
    .reg-text {{
      margin: 0;
      font-size: 0.96rem;
      font-weight: 700;
      color: #0f172a;
      text-transform: uppercase;
      letter-spacing: 0.015em;
    }}
    .section-box p {{ margin: 0; }}
    .data-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.9rem;
      border: 2.5px solid #1e293b;
    }}
    .data-table th, .data-table td {{
      text-align: left;
      padding: 10px 12px;
      border: 2px solid #334155;
      vertical-align: top;
    }}
    .data-table th {{
      font-size: 0.8rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      color: var(--navy);
      background: #e2e8f0;
      border-bottom: 2.5px solid #1e293b;
    }}
    .data-table tbody tr:nth-child(even) td {{
      background: #f8fafc;
    }}
    .col-mes {{ width: 115px; font-weight: 700; color: var(--navy); }}
    .col-data {{ width: 110px; font-weight: 700; white-space: nowrap; color: #0f172a; }}
    .col-data-wide {{ width: 210px; font-weight: 700; color: var(--navy); }}
    .date-chip {{
      display: inline-block;
      background: var(--wait-bg);
      color: var(--wait-fg);
      padding: 2px 9px;
      border-radius: 6px;
      font-size: 0.82rem;
      font-weight: 600;
    }}
    .doc-group-title {{
      font-weight: 600;
      font-size: 0.88rem;
      color: var(--navy-light);
      margin: 10px 0 4px;
    }}
    .doc-list {{
      margin: 4px 0 0;
      padding-left: 20px;
      font-size: 0.9rem;
    }}
    .doc-list li {{ margin-bottom: 5px; }}
    .card-footer {{
      border-top: 1px solid var(--border);
      padding-top: 14px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}
    /* Jelly Radio inspired action buttons */
    .action-links.jelly-group {{
      display: inline-flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
      padding: 6px;
      border-radius: 999px;
      background: #f1f5f9;
      border: 2px solid #cbd5e1;
      width: fit-content;
      max-width: 100%;
      box-shadow: inset 0 2px 4px rgba(15, 23, 42, 0.05);
    }}
    .btn-link.jelly-chip {{
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 9px 18px;
      border-radius: 999px;
      background: linear-gradient(180deg, #1b3a6b 0%, #0f294a 100%);
      color: #ffffff;
      border: 2px solid #0c223f;
      text-decoration: none;
      font-size: 0.85rem;
      font-weight: 700;
      letter-spacing: 0.01em;
      box-shadow: 0 4px 10px rgba(15, 41, 74, 0.22), inset 0 1px 0 rgba(255, 255, 255, 0.24);
      transform-origin: center center;
      transition: transform 0.34s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.22s ease, box-shadow 0.22s ease, border-color 0.22s ease;
      will-change: transform;
      user-select: none;
    }}
    .btn-link.jelly-chip .jelly-dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #60a5fa;
      box-shadow: 0 0 0 3px rgba(96, 165, 250, 0.28);
      flex-shrink: 0;
      transition: transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.2s ease, box-shadow 0.2s ease;
    }}
    .btn-link.jelly-chip:hover {{
      background: linear-gradient(180deg, #224a87 0%, #143662 100%);
      transform: scale(1.045, 1.03);
      box-shadow: 0 7px 16px rgba(15, 41, 74, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.32);
    }}
    .btn-link.jelly-chip:hover .jelly-dot {{
      transform: scale(1.28);
      background: #93c5fd;
      box-shadow: 0 0 0 5px rgba(147, 197, 253, 0.32);
    }}
    .btn-link.btn-secondary.jelly-chip {{
      background: linear-gradient(180deg, #ffffff 0%, #eef2f7 100%);
      color: var(--navy);
      border-color: #94a3b8;
      box-shadow: 0 3px 8px rgba(15, 23, 42, 0.08), inset 0 1px 0 #ffffff;
    }}
    .btn-link.btn-secondary.jelly-chip .jelly-dot {{
      background: #3b82f6;
      box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.2);
    }}
    .btn-link.btn-secondary.jelly-chip:hover {{
      background: linear-gradient(180deg, #ffffff 0%, #e0e7ff 100%);
      border-color: #4f46e5;
      color: #1e1b4b;
      box-shadow: 0 6px 14px rgba(79, 70, 229, 0.16);
    }}

    /* Card Nav inspired dropdown for Ver texto integral do PDF */
    .card-nav-pdf {{
      border-radius: 16px;
      background: #ffffff;
      border: 2px solid #cbd5e1;
      box-shadow: 0 4px 14px rgba(15, 23, 42, 0.06);
      overflow: hidden;
      transition: border-color 0.28s ease, box-shadow 0.32s ease, background 0.28s ease;
    }}
    .card-nav-pdf:hover {{
      border-color: #64748b;
      box-shadow: 0 7px 20px rgba(15, 23, 42, 0.1);
    }}
    .card-nav-pdf.is-open {{
      border-color: #0f294a;
      background: #f8fafc;
      box-shadow: 0 12px 28px rgba(15, 41, 74, 0.13);
    }}
    .card-nav-bar {{
      width: 100%;
      border: none;
      background: transparent;
      padding: 11px 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      cursor: pointer;
      font-family: inherit;
      text-align: left;
      color: #0f172a;
      user-select: none;
    }}
    .card-nav-hamburger {{
      width: 34px;
      height: 34px;
      border-radius: 10px;
      background: #f1f5f9;
      border: 1.5px solid #cbd5e1;
      display: inline-flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 5px;
      flex-shrink: 0;
      transition: background 0.25s ease, border-color 0.25s ease;
    }}
    .card-nav-pdf.is-open .card-nav-hamburger {{
      background: #0f294a;
      border-color: #0f294a;
    }}
    .cn-line {{
      display: block;
      width: 15px;
      height: 2px;
      border-radius: 999px;
      background: #0f172a;
      transition: transform 0.38s cubic-bezier(0.34, 1.56, 0.64, 1), background 0.25s ease;
    }}
    .card-nav-pdf.is-open .cn-line {{
      background: #ffffff;
    }}
    .card-nav-pdf.is-open .cn-line-1 {{
      transform: translateY(3.5px) rotate(45deg);
    }}
    .card-nav-pdf.is-open .cn-line-2 {{
      transform: translateY(-3.5px) rotate(-45deg);
    }}
    .card-nav-title {{
      flex: 1;
      font-size: 0.88rem;
      font-weight: 700;
      color: #0f172a;
      letter-spacing: -0.01em;
    }}
    .card-nav-cta {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 6px 14px;
      border-radius: 999px;
      background: #0f172a;
      color: #ffffff;
      font-size: 0.76rem;
      font-weight: 700;
      letter-spacing: 0.02em;
      flex-shrink: 0;
      transition: background 0.25s ease, transform 0.28s cubic-bezier(0.34, 1.56, 0.64, 1);
    }}
    .card-nav-bar:hover .card-nav-cta {{
      transform: scale(1.05);
      background: #1d4ed8;
    }}
    .card-nav-pdf.is-open .card-nav-cta {{
      background: #b91c1c;
    }}
    .cn-cta-close {{ display: none; }}
    .card-nav-pdf.is-open .cn-cta-open {{ display: none; }}
    .card-nav-pdf.is-open .cn-cta-close {{ display: inline; }}

    .card-nav-drawer {{
      display: grid;
      grid-template-rows: 0fr;
      transition: grid-template-rows 0.46s cubic-bezier(0.22, 1.15, 0.36, 1);
    }}
    .card-nav-pdf.is-open .card-nav-drawer {{
      grid-template-rows: 1fr;
    }}
    .card-nav-drawer-inner {{
      overflow: hidden;
    }}
    .card-nav-content-card {{
      margin: 0 12px 12px;
      padding: 12px;
      border-radius: 12px;
      background: #ffffff;
      border: 1.5px solid #cbd5e1;
      box-shadow: 0 4px 12px rgba(15, 23, 42, 0.05);
      opacity: 0;
      transform: translateY(-14px) scale(0.98);
      filter: blur(4px);
      transition: opacity 0.32s ease, transform 0.44s cubic-bezier(0.22, 1.18, 0.36, 1), filter 0.32s ease;
    }}
    .card-nav-pdf.is-open .card-nav-content-card {{
      opacity: 1;
      transform: translateY(0) scale(1);
      filter: blur(0);
      transition-delay: 0.06s;
    }}
    .card-nav-content-head {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding-bottom: 8px;
      margin-bottom: 8px;
      border-bottom: 1.5px solid #e2e8f0;
      font-size: 0.8rem;
      font-weight: 700;
      color: var(--navy);
    }}
    .card-nav-pages {{
      padding: 2px 9px;
      border-radius: 999px;
      background: #e0f2fe;
      color: #0369a1;
      font-size: 0.72rem;
      font-weight: 800;
    }}
    .full-text-pre {{
      margin: 0;
      padding: 12px 14px;
      background: #f8fafc;
      border: 1px solid var(--border);
      border-radius: 8px;
      white-space: pre-wrap;
      font-family: Consolas, "Courier New", monospace;
      font-size: 0.81rem;
      max-height: 420px;
      overflow-y: auto;
      color: #334155;
    }}
    .muted {{ color: var(--muted); font-size: 0.88rem; }}
    .empty-state {{
      text-align: center;
      padding: 40px 20px;
      color: var(--muted);
      display: none;
    }}
  </style>
</head>
<body>
  <svg aria-hidden="true" style="position:absolute;width:0;height:0;pointer-events:none;">
    <defs>
      <filter id="gooey-nav-filter">
        <feGaussianBlur in="SourceGraphic" stdDeviation="6" result="blur" />
        <feColorMatrix in="blur" mode="matrix" values="1 0 0 0 0  0 1 0 0 0  0 0 1 0 0  0 0 0 19 -8" result="goo" />
        <feComposite in="SourceGraphic" in2="goo" operator="atop" />
      </filter>
      <filter id="gooey-modes-filter">
        <feGaussianBlur in="SourceGraphic" stdDeviation="7" result="blur" />
        <feColorMatrix in="blur" mode="matrix" values="1 0 0 0 0  0 1 0 0 0  0 0 1 0 0  0 0 0 22 -9" result="goo" />
        <feComposite in="SourceGraphic" in2="goo" operator="atop" />
      </filter>
    </defs>
  </svg>
  <div id="specialSpiralBg" class="special-spiral-bg" aria-hidden="true"><canvas id="spiralCanvasBg"></canvas></div>
  <header>
    <div class="header-inner">
      <div class="cal-ticker" id="calTicker" style="display:none;" aria-live="polite">
        <div class="cal-weekday-block">
          <div class="cal-weekday-abbr" id="calWeekday">---</div>
          <span class="cal-day-tag" id="calDayTag">PRÓXIMO</span>
        </div>
        <div class="cal-day-num-block">
          <div class="cal-date-num" id="calDateNum">--</div>
          <div class="cal-date-sub-row">
            <span id="calMonthSub">---</span>
            <span class="cal-day-tag-inline" id="calDayTag">PRÓXIMO</span>
          </div>
        </div>
        <div class="cal-content-col">
          <div class="cal-top-meta">
            <span>📅 Calendário Acadêmico UFMG &bull; <strong id="calCounter">1/1</strong></span>
            <div class="cal-controls">
              <button class="cal-btn" id="calPrevBtn" type="button" title="Informação anterior">◀</button>
              <button class="cal-btn" id="calPauseBtn" type="button" title="Pausar / Retomar">⏸</button>
              <button class="cal-btn" id="calNextBtn" type="button" title="Próxima informação">▶</button>
            </div>
          </div>
          <p class="cal-event-text" id="calEventText">Carregando calendário...</p>
        </div>
        <div class="cal-progress-track"><div class="cal-progress-bar" id="calProgressBar"></div></div>
      </div>
      <div class="header-footer-row">
        <p class="header-meta-footer">
          Última verificação: <strong>{esc(atualizado_br)}</strong>
        </p>
        <div class="gooey-modes-wrap" id="modesMenu">
          <div class="gooey-modes-blobs" aria-hidden="true">
            <span class="gooey-blob-item b-1"></span>
            <span class="gooey-blob-item b-2"></span>
            <span class="gooey-blob-item b-3"></span>
            <span class="gooey-blob-main"></span>
          </div>
          <div class="gooey-modes-items">
            <button class="gooey-mode-opt" data-mode="light" type="button" title="Modo Claro">☀️ Claro</button>
            <button class="gooey-mode-opt" data-mode="dark" type="button" title="Modo Escuro">🌙 Escuro</button>
            <button class="gooey-mode-opt" data-mode="special" type="button" title="Modo Especial (Escuro + espiral lateral animada)">✨ Especial</button>
            <button id="modesToggleBtn" class="gooey-modes-main-btn" type="button" aria-expanded="false" title="Escolher modo visual (Claro, Escuro ou Especial)">
              <span class="gooey-plus-icon" aria-hidden="true">+</span>
              <span>MODOS</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  </header>

  <section class="stats-bar">
    <div class="stats-panel">
      <div class="stat-card stat-c2">
        <div class="stat-num" id="statChamadas">{total_disp + total_encerrado + total_prev:02d}</div>
        <div class="stat-text-col">
          <div class="stat-label">Total de chamadas</div>
        </div>
      </div>
      <div class="stat-card stat-c3">
        <div class="stat-num" id="statVigentes">{total_disp:02d}</div>
        <div class="stat-text-col">
          <div class="stat-label">Vigentes</div>
          <div class="stat-desc">Em aberto</div>
        </div>
      </div>
      <div class="stat-card stat-c4">
        <div class="stat-num" id="statEncerrados">{total_encerrado:02d}</div>
        <div class="stat-text-col">
          <div class="stat-label">Encerrados</div>
          <div class="stat-desc">Finalizados</div>
        </div>
      </div>
      <div class="stat-card stat-c5">
        <div class="stat-num" id="statPrevisao">{total_prev:02d}</div>
        <div class="stat-text-col">
          <div class="stat-label">Previsão</div>
          <div class="stat-desc">Com data</div>
        </div>
      </div>
    </div>
  </section>

  <section class="selected-proc-banner" id="selectedProcBanner">
    <div class="sp-outer-shell sp-state-vigente" id="spOuterShell">
      <div class="selected-proc-inner sp-state-vigente" id="spInner">
        <div class="sp-left-info">
          <div class="sp-label">Processo Seletivo Selecionado</div>
          <div class="sp-value" id="spNome">—</div>
          <div class="sp-meta-strip">
            <span>Chamadas: <strong id="spQtd">0</strong> <span id="spBreakdown"></span></span>
          </div>
        </div>
        <div class="sp-mid-status">
          <div class="sp-mid-label">Chamada Vigente:</div>
          <div id="spVigente">—</div>
        </div>
        <div class="sp-right-date">
          <div class="sp-date-caption" id="spDateCaption">DATA FINAL</div>
          <div class="sp-date-big" id="spDataFinal">--/--</div>
          <div class="sp-date-year" id="spDateSub">Registro Acadêmico</div>
        </div>
      </div>
    </div>
  </section>

  <div class="sticky-search-bar">
    <div class="sticky-search-inner">
      <div class="search-capsule">
        <input id="searchInput" class="search-input" type="search" placeholder="Buscar processo, chamada ou telefone/curso (ex.: centro pedagogico 2 chamada, engenharia, medicina)..." />
        <button id="searchBtn" class="search-btn" type="button" title="Pesquisar">
          <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"></circle><line x1="20" y1="20" x2="16.65" y2="16.65"></line></svg>
          <span>Buscar</span>
        </button>
      </div>
      <button id="clearSearchBtn" class="search-clear-btn" type="button">✕ Limpar</button>
    </div>
  </div>

  <section class="controls">
    <div class="top-filter-row">
      <div class="top-filter-main-grid">
        <div class="top-tabs-and-status-col">
          <div class="cat-tabs" id="catTabs">
            <button class="cat-tab cat-tab-limpar active" data-cat="all" type="button" title="Limpar todas as seleções e voltar para a visão geral">
              <span class="limpar-icon" aria-hidden="true">↺</span>
              <span>LIMPAR</span>
            </button>
            <button class="cat-tab" data-cat="ebap" type="button">🏫 Educação Básica (EBAP)</button>
            <button class="cat-tab" data-cat="graduacao" type="button">🎓 Graduação</button>
            <button class="cat-tab" data-cat="sisu" type="button">🎯 SISU</button>
          </div>
          <div class="status-and-collapse-row">
            <div class="status-tabs" id="statusTabs">
              <button class="status-tab active" data-status="all">Todos os status</button>
              <button class="status-tab" data-status="disponivel">Vigentes</button>
              <button class="status-tab" data-status="encerrado">Prazo encerrado</button>
              <button class="status-tab" data-status="previsao">Com previsão</button>
              <button class="status-tab" data-status="nao_publicado">Não publicados</button>
            </div>
          </div>
        </div>
        <div class="cal-phone-stack">
          <button id="calendarViewBtn" class="cal-full-btn" type="button" aria-pressed="false" title="Ver todas as datas e informações do Calendário Acadêmico UFMG (todos os meses)">
            <span class="cal-btn-icon" aria-hidden="true">📅</span>
            <span>CALENDÁRIO</span>
          </button>
          <button id="phonesViewBtn" class="phone-full-btn" type="button" aria-pressed="false" title="Ver Lista Telefônica Completa da UFMG separada por setor">
            <span class="phone-btn-icon" aria-hidden="true">📞</span>
            <span>TELEFONES</span>
          </button>
        </div>
      </div>
      <button id="collapsePillsBtn" class="collapse-pills-btn" type="button" aria-expanded="true" title="Recolher ou expandir as seções de botões de processos seletivos">
        <span class="cn-toggle-icon" aria-hidden="true">
          <span class="cn-line cn-line-1"></span>
          <span class="cn-line cn-line-2"></span>
        </span>
        <span class="cn-toggle-label">Recolher botões</span>
        <span class="cn-toggle-pill">
          <span class="cn-pill-open">Fechar</span>
          <span class="cn-pill-closed">Abrir</span>
        </span>
      </button>
    </div>
    <div class="cat-pills-rows" id="filterPills">
      <div class="cat-pills-rows-inner">
        <div class="cat-pills-row" data-row-cat="ebap">
          <div class="master-cat-col">
            <button class="master-cat-btn" data-master-cat="ebap" type="button">🏫 Educação Básica</button>
            <button class="clear-section-btn" data-clear-cat="ebap" type="button" title="Limpar seleção de processo e permanecer em Educação Básica">✕ Limpar</button>
            <button class="errors-section-btn" data-errors-cat="ebap" type="button" title="Ver documento completo de erros de português e digitação da Educação Básica">⚠ Erros</button>
          </div>
          <div class="pills">{"".join(ebap_pills)}</div>
        </div>
        <div class="cat-pills-row" data-row-cat="graduacao">
          <div class="master-cat-col">
            <button class="master-cat-btn" data-master-cat="graduacao" type="button">🎓 Graduação</button>
            <button class="clear-section-btn" data-clear-cat="graduacao" type="button" title="Limpar seleção de processo e permanecer em Graduação">✕ Limpar</button>
            <button class="errors-section-btn" data-errors-cat="graduacao" type="button" title="Ver documento completo de erros de português e digitação da Graduação">⚠ Erros</button>
          </div>
          <div class="pills">{"".join(grad_pills)}</div>
        </div>
        <div class="cat-pills-row" data-row-cat="sisu">
          <div class="master-cat-col">
            <button class="master-cat-btn" data-master-cat="sisu" type="button">🎯 SISU</button>
            <button class="clear-section-btn" data-clear-cat="sisu" type="button" title="Limpar seleção de processo e permanecer no SISU">✕ Limpar</button>
            <button class="errors-section-btn" data-errors-cat="sisu" type="button" title="Ver documento completo de erros de português e digitação do SISU">⚠ Erros</button>
          </div>
          <div class="pills">{sisu_pills_html}</div>
        </div>
      </div>
    </div>
  </section>

  <section id="calendarFullView" class="calendar-full-view" aria-label="Calendário Acadêmico Completo">
    <div class="cal-full-hero">
      <div class="cal-full-hero-top">
        <div>
          <h2>📅 Calendário Acadêmico Completo — UFMG</h2>
          <p class="cal-full-hero-sub" id="calFullSummary">Carregando datas e eventos de todos os meses...</p>
        </div>
        <a id="calFullPdfLink" class="cal-full-pdf-link" href="https://www.ufmg.br/app/uploads/2026/12/06rescepe2026-Calendario-Escolar-2027-Assinada-1_compressed-1.pdf" target="_blank">📄 Abrir PDF Oficial (Calendário 2027)</a>
      </div>
      <div class="cal-month-pills" id="calMonthPills"></div>
    </div>
    <div class="cal-months-grid" id="calMonthsGrid"></div>
  </section>

  <section id="phonesFullView" class="phones-full-view" aria-label="Lista Telefônica UFMG">
    <div class="phones-hero">
      <div class="phones-hero-top">
        <div>
          <h2>📞 Lista Telefônica — UFMG</h2>
          <p class="phones-hero-sub" id="phonesSummary">Carregando setores e contatos...</p>
        </div>
        <div class="phones-search-box">
          <input id="phonesSearchInput" class="phones-search-input" type="search" placeholder="Filtrar por curso, setor, telefone ou e-mail..." />
        </div>
      </div>
      <div class="phones-sector-bar">
        <div class="phones-master-col" id="phonesMasterCol"></div>
        <div class="phones-sector-pills" id="phonesSectorPills"></div>
      </div>
    </div>
    <div class="phones-sectors-grid" id="phonesSectorsGrid"></div>
  </section>

  <section id="errorsFullView" class="errors-full-view" aria-label="Relatório de Erros de Português do Setor">
    <div class="errors-hero-card">
      <div>
        <h2 id="errorsHeroTitle">⚠ Revisão de Erros de Português</h2>
        <p class="errors-hero-sub" id="errorsHeroSub">—</p>
      </div>
      <div class="errors-hero-actions">
        <a id="errorsPdfZipBtn" class="errors-action-btn btn-pdf-ok" href="#" download style="display:none;">📄 PDF Corrigido</a>
        <button id="errorsDownloadBtn" class="errors-action-btn" type="button">⬇ Baixar documento (.txt)</button>
        <button id="errorsCopyBtn" class="errors-action-btn btn-sec" type="button">📋 Copiar texto</button>
        <button id="errorsCloseBtn" class="errors-action-btn btn-close" type="button">✕ Fechar</button>
      </div>
    </div>
    <div id="errorsBlocksContainer" style="display:flex;flex-direction:column;gap:16px;"></div>
    <details class="errors-txt-box">
      <summary>📄 Ver documento em texto puro (.txt)</summary>
      <pre class="errors-txt-pre" id="errorsTxtPre"></pre>
    </details>
  </section>

  <main id="cardsContainer">
    <div id="phoneSearchResults" style="display:none;margin-bottom:20px;"></div>
    {sections_html}
    <div id="emptyState" class="empty-state">Nenhum processo, chamada ou contato telefônico encontrado para o filtro/busca atual.</div>
  </main>

  <button id="backToTopBtn" class="back-to-top-btn" type="button" aria-label="Voltar ao início">
    <span class="btt-arrow" aria-hidden="true">↑</span>
    <span>Voltar ao início</span>
  </button>

  <script>
    const catTabs = document.querySelectorAll('.cat-tab');
    const statusTabs = document.querySelectorAll('.status-tab');
    const masterCatBtns = document.querySelectorAll('.master-cat-btn');
    const clearSectionBtns = document.querySelectorAll('.clear-section-btn');
    const catPillRows = document.querySelectorAll('.cat-pills-row');
    const pills = document.querySelectorAll('.pill');
    const searchInput = document.getElementById('searchInput');
    const searchBtn = document.getElementById('searchBtn');
    const clearSearchBtn = document.getElementById('clearSearchBtn');
    const cards = document.querySelectorAll('.chamada-card');
    const catSections = document.querySelectorAll('.cat-section');
    const emptyState = document.getElementById('emptyState');

    const statProcs = document.getElementById('statProcs');
    const statChamadas = document.getElementById('statChamadas');
    const statVigentes = document.getElementById('statVigentes');
    const statEncerrados = document.getElementById('statEncerrados');
    const statPrevisao = document.getElementById('statPrevisao');
    const statNaoPub = document.getElementById('statNaoPub');

    const spBanner = document.getElementById('selectedProcBanner');
    const spOuterShell = document.getElementById('spOuterShell');
    const spInner = document.getElementById('spInner');
    const spMedalDate = document.getElementById('spMedalDate');
    const spMedalStatus = document.getElementById('spMedalStatus');
    const spIcon = document.getElementById('spIcon');
    const spNome = document.getElementById('spNome');
    const spQtd = document.getElementById('spQtd');
    const spBreakdown = document.getElementById('spBreakdown');
    const spVigente = document.getElementById('spVigente');
    const spDateCaption = document.getElementById('spDateCaption');
    const spDataFinal = document.getElementById('spDataFinal');
    const spDateSub = document.getElementById('spDateSub');

    let activeCat = 'all';
    let activeStatus = 'all';
    let activeProc = 'all';
    let submittedQuery = '';

    // Normaliza texto removendo acentos, ordinais (1ª/1a/1º -> 1) e pontuacao extra
    function normSearch(str) {{
      return (str || '')
        .normalize('NFD')
        .replace(/[\\u0300-\\u036f]/g, '')
        .toLowerCase()
        .replace(/(\\d+)\\s*[ªº°]\\b/g, '$1')
        .replace(/(\\d+)\\s*a\\s+chamada\\b/g, '$1 chamada')
        .replace(/pedagaogico/g, 'pedagogico')
        .replace(/vestibuar/g, 'vestibular')
        .replace(/[^a-z0-9/\\s-]+/g, ' ')
        .replace(/\\s+/g, ' ')
        .trim();
    }}

    function extractChamadaQuery(normQ) {{
      // Detecta padroes como "2 chamada", "1 chamada", "12 chamada", "chamada 2"
      const m1 = normQ.match(/\\b(\\d{{1,2}})\\s+chamada\\b/);
      if (m1) return m1[1];
      const m2 = normQ.match(/\\bchamada\\s+(\\d{{1,2}})\\b/);
      if (m2) return m2[1];
      return null;
    }}

    function syncPillsVisibility() {{
      catPillRows.forEach(row => {{
        const rCat = row.dataset.rowCat;
        const visible = activeCat === 'all' || rCat === activeCat;
        row.style.display = visible ? 'flex' : 'none';
      }});
      masterCatBtns.forEach(btn => {{
        const mCat = btn.dataset.masterCat;
        const isActive = activeCat === mCat;
        btn.classList.toggle('active-green', isActive);
      }});
    }}

    function resetButtonsToDefault() {{
      activeCat = 'all';
      activeStatus = 'all';
      activeProc = 'all';
      catTabs.forEach(b => b.classList.toggle('active', b.dataset.cat === 'all'));
      statusTabs.forEach(b => b.classList.toggle('active', b.dataset.status === 'all'));
      pills.forEach(p => p.classList.remove('active'));
      syncPillsVisibility();
    }}

    function executeSearch() {{
      submittedQuery = searchInput.value.trim();
      resetButtonsToDefault();
      applyFilters(true);
    }}

    function applyFilters(scrollToFirst = false) {{
      const normQ = normSearch(submittedQuery);
      const tokens = normQ ? normQ.split(' ').filter(Boolean) : [];
      const chamadaNum = extractChamadaQuery(normQ);
      clearSearchBtn.style.display = (searchInput.value.trim() || submittedQuery) ? 'inline-flex' : 'none';

      let visible = 0;
      let firstVisibleTarget = null;

      cards.forEach(card => {{
        const matchCat = activeCat === 'all' || card.dataset.cat === activeCat;
        const statusesStr = (card.dataset.statuses || card.dataset.status || '').split(' ').filter(Boolean);
        const matchStatus = activeStatus === 'all' || statusesStr.includes(activeStatus);
        const matchProc = activeProc === 'all' || card.dataset.processo === activeProc;

        const bodyEl = card.querySelector('.chamada-body');
        const subcards = card.querySelectorAll('.chamada-subcard');
        const cardTextNorm = normSearch(card.innerText);

        let matchQuery = true;
        if (tokens.length > 0) {{
          matchQuery = tokens.every(tok => cardTextNorm.includes(tok));
        }}

        // Prioriza tabelas/chamadas acima dos documentos quando houver busca por chamada OU filtro Vigentes / Prazo encerrado
        const prioritizeTables = Boolean(chamadaNum) || activeStatus === 'disponivel' || activeStatus === 'encerrado';

        let anySubVisible = true;
        const selectedCardCham = card.dataset.activeCham || 'all';
        const hasGlobalSubFilter = Boolean(chamadaNum) || activeStatus !== 'all';
        if (subcards.length > 0) {{
          anySubVisible = false;
          subcards.forEach(sc => {{
            let scVisible = true;
            if (activeStatus !== 'all') {{
              scVisible = scVisible && (sc.dataset.substatus === activeStatus);
            }}
            if (chamadaNum) {{
              const scTitleNorm = normSearch(sc.querySelector('.subcard-header')?.innerText || '');
              const scNum = extractChamadaQuery(scTitleNorm);
              scVisible = scVisible && (scNum === chamadaNum);
            }}
            if (!hasGlobalSubFilter && selectedCardCham !== 'all') {{
              scVisible = scVisible && (sc.dataset.chamIdx === selectedCardCham);
            }}
            sc.style.display = scVisible ? '' : 'none';
            if (scVisible) anySubVisible = true;
          }});
          if (bodyEl) {{
            bodyEl.classList.toggle('chamada-first', prioritizeTables);
          }}
        }} else if (chamadaNum) {{
          anySubVisible = false;
        }}

        const show = matchCat && matchStatus && matchProc && matchQuery && anySubVisible;
        card.style.display = show ? '' : 'none';
        if (show) {{
          visible++;
          if (!firstVisibleTarget) {{
            firstVisibleTarget = prioritizeTables
              ? (card.querySelector('.chamada-subcard:not([style*="display: none"])') || card)
              : card;
          }}
        }}
      }});

      catSections.forEach(sec => {{
        const sCat = sec.dataset.sectionCat;
        const hasVisibleCard = Array.from(sec.querySelectorAll('.chamada-card')).some(c => c.style.display !== 'none');
        const isSisuSelectedEmpty = (sCat === 'sisu' && activeCat === 'sisu' && !submittedQuery);
        sec.style.display = (hasVisibleCard || isSisuSelectedEmpty) ? '' : 'none';
      }});
      // Busca tambem na Lista Telefonica (nomes, setores, telefones e e-mails) igual a barra especifica de telefones
      const phoneResBox = document.getElementById('phoneSearchResults');
      let phoneMatchCount = 0;
      if (phoneResBox) {{
        if (tokens.length > 0 && typeof PHONES_DATA !== 'undefined' && Array.isArray(PHONES_DATA)) {{
          const escQ = (s) => String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
          const fmtTels = (raw) => {{
            const txt = String(raw || '').trim();
            if (!txt || txt === '—') return '<span class="muted">—</span>';
            if (txt.includes('não encontrado')) return '<span class="muted">' + escQ(txt) + '</span>';
            return txt.split(/\\s*(?:,|\\be\\b)\\s*/).map(x => x.trim()).filter(Boolean)
              .map(num => '<span class="phone-num-chip">' + escQ(num) + '</span>').join('');
          }};
          const fmtEmails = (raw) => {{
            const txt = String(raw || '').trim();
            if (!txt || txt === '—') return '<span class="muted">—</span>';
            return txt.split(/\\s*,\\s*/).map(x => x.trim()).filter(Boolean)
              .map(em => '<a class="phone-email-link" href="mailto:' + escQ(em) + '">' + escQ(em) + '</a>').join('');
          }};
          const fmtLinks = (item) => {{
            const out = [];
            const normU = (u) => String(u || '').trim().replace(/\\/+$/, '').toLowerCase();
            const mainUrl = (item.link && item.link.url) ? item.link.url.trim() : '';
            const srcUrl = (item.fonte && item.fonte.url) ? item.fonte.url.trim() : '';
            const srcLbl = (item.fonte && item.fonte.label) ? item.fonte.label.trim() : 'Fonte';
            if (mainUrl) out.push('<a class="phone-ext-link jelly-chip" href="' + escQ(mainUrl) + '" target="_blank" rel="noopener noreferrer"><span class="jelly-dot" aria-hidden="true"></span><span>🌐 Página</span></a>');
            const isRedundant = !srcUrl || normU(srcUrl) === normU(mainUrl) || normSearch(srcLbl) === 'mesma pagina';
            if (!isRedundant) out.push('<a class="phone-ext-link src-link jelly-chip" href="' + escQ(srcUrl) + '" target="_blank" rel="noopener noreferrer"><span class="jelly-dot" aria-hidden="true"></span><span>🔗 ' + escQ(srcLbl) + '</span></a>');
            return out.length ? ('<div class="phone-links-group jelly-group">' + out.join('') + '</div>') : '<span class="muted">—</span>';
          }};

          const matches = [];
          PHONES_DATA.forEach(sec => {{
            (sec.itens || []).forEach(it => {{
              const hay = normSearch([it.nome, it.sala, it.telefones, it.emails, sec.titulo].filter(Boolean).join(' '));
              if (hay && tokens.every(tok => hay.includes(tok))) {{
                matches.push({{ sec: sec.titulo || '', it }});
              }}
            }});
          }});
          phoneMatchCount = matches.length;
          if (phoneMatchCount > 0) {{
            const rowsHtml = matches.map(m => {{
              const it = m.it;
              return '<tr>'
                + '<td class="phone-name-cell">' + escQ(it.nome) + '<div style="font-size:0.72rem;font-weight:600;color:#64748b;margin-top:2px;">' + escQ(m.sec) + (it.sala ? (' • Sala ' + escQ(it.sala)) : '') + '</div></td>'
                + '<td>' + fmtTels(it.telefones) + '</td>'
                + '<td>' + fmtEmails(it.emails) + '</td>'
                + '<td>' + fmtLinks(it) + '</td>'
                + '</tr>';
            }}).join('');
            phoneResBox.innerHTML =
              '<article class="phone-sector-card">'
              + '<div class="phone-sector-head"><h3>📞 Contatos encontrados na Lista Telefônica</h3>'
              + '<div class="phone-sector-meta"><span class="phone-sector-count">' + phoneMatchCount + (phoneMatchCount === 1 ? ' contato' : ' contatos') + '</span></div></div>'
              + '<div class="phone-table-wrap"><table class="phone-table"><thead><tr><th>Nome / Colegiado / Setor</th><th>Telefone(s)</th><th>E-mail(s)</th><th>Links</th></tr></thead>'
              + '<tbody>' + rowsHtml + '</tbody></table></div></article>';
            phoneResBox.style.display = 'block';
            if (!firstVisibleTarget) firstVisibleTarget = phoneResBox;
          }} else {{
            phoneResBox.style.display = 'none';
            phoneResBox.innerHTML = '';
          }}
        }} else {{
          phoneResBox.style.display = 'none';
          phoneResBox.innerHTML = '';
        }}
      }}

      const sisuEmptyVisible = (activeCat === 'sisu' && !submittedQuery);
      emptyState.style.display = (visible === 0 && phoneMatchCount === 0 && !sisuEmptyVisible) ? 'block' : 'none';

      // Atualiza os contadores numericos do topo e o resumo do processo selecionado
      updateTopStats();

      if (scrollToFirst && firstVisibleTarget) {{
        const y = firstVisibleTarget.getBoundingClientRect().top + window.scrollY - 82;
        window.scrollTo({{ top: Math.max(0, y), behavior: 'smooth' }});
      }}
    }}

    function updateTopStats() {{
      const visibleCards = Array.from(cards).filter(c => c.style.display !== 'none');
      let cChamadas = 0;
      let cVigentes = 0;
      let cEncerrados = 0;
      let cPrevisao = 0;
      let cNaoPub = 0;

      visibleCards.forEach(card => {{
        if (card.dataset.status === 'nao_publicado') {{
          cNaoPub++;
          return;
        }}
        const allSubs = Array.from(card.querySelectorAll('.chamada-subcard'));
        const countSubs = (activeStatus === 'all' && !submittedQuery)
          ? allSubs
          : allSubs.filter(sc => sc.style.display !== 'none');
        countSubs.forEach(sc => {{
          cChamadas++;
          const st = sc.dataset.substatus;
          if (st === 'disponivel') cVigentes++;
          else if (st === 'encerrado') cEncerrados++;
          else if (st === 'previsao') cPrevisao++;
        }});
      }});

      const fmt2 = (n) => String(n).padStart(2, '0');
      function setStatReveal(el, val) {{
        if (!el) return;
        const nextTxt = fmt2(val);
        if (el.dataset.prevVal === nextTxt) return;
        el.dataset.prevVal = nextTxt;
        el.innerHTML = '<span class="stat-reveal-inner">' + nextTxt + '</span>';
      }}
      setStatReveal(statProcs, visibleCards.length);
      setStatReveal(statChamadas, cChamadas);
      setStatReveal(statVigentes, cVigentes);
      setStatReveal(statEncerrados, cEncerrados);
      setStatReveal(statPrevisao, cPrevisao);
      setStatReveal(statNaoPub, cNaoPub);

      // Quando 1 processo especifico esta visivel (selecionado nos botoes ou unico resultado da busca), mostra o banner capsula
      if (visibleCards.length === 1) {{
        const card = visibleCards[0];
        const procName = card.dataset.procName || card.querySelector('.chamada-header h3')?.textContent || '—';

        function setPankoReveal(el, txt, extraCls, baseDelayMs) {{
          if (!el) return;
          const words = String(txt || '—').trim().split(/\\s+/);
          const spans = words.map((w, idx) => {{
            const escW = w.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
            const d = (baseDelayMs || 0) + idx * 55;
            return '<span class="panko-word-mask"><span class="panko-word-inner" style="--pk-delay:' + d + 'ms;">' + escW + '</span></span>';
          }}).join('');
          el.innerHTML = '<span class="panko-chip ' + (extraCls || '') + '">' + spans + '</span>';
        }}

        setPankoReveal(spNome, procName, 'panko-chip-proc', 0);

        function setSpReveal(el, txt, delayMs) {{
          if (!el) return;
          const escS = String(txt || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
          el.innerHTML = '<span class="sp-reveal-mask"><span class="sp-reveal-inner" style="--sp-delay:' + delayMs + 'ms;">' + escS + '</span></span>';
        }}

        function setDateDisplay(caption, bigText, subText, medalStatusText) {{
          setSpReveal(spDateCaption, caption, 0);
          setSpReveal(spDataFinal, bigText, 70);
          spDataFinal.style.fontSize = bigText.length > 7 ? '1.3rem' : '2rem';
          setSpReveal(spDateSub, subText, 140);
        }}

        function splitDateBr(str) {{
          const m = (str || '').match(/(\\d{{2}}\\/\\d{{2}})\\/(\\d{{4}})/);
          if (m) return {{ dm: m[1], y: m[2] }};
          return null;
        }}

        function setBannerState(stateCls) {{
          if (spOuterShell) spOuterShell.className = 'sp-outer-shell ' + stateCls;
          spInner.className = 'selected-proc-inner ' + stateCls;
        }}

        if (card.dataset.status === 'nao_publicado') {{
          setBannerState('sp-state-naopub');
          spQtd.textContent = '0';
          spBreakdown.textContent = '(não publicado)';
          setPankoReveal(spVigente, 'Nenhuma', 'panko-chip-status', 60);
          setDateDisplay('STATUS', 'S/ DATA', 'Sem previsão', 'Não pub.');
        }} else {{
          const allSubs = Array.from(card.querySelectorAll('.chamada-subcard'));
          const vigSubs = allSubs.filter(s => s.dataset.substatus === 'disponivel');
          const encSubs = allSubs.filter(s => s.dataset.substatus === 'encerrado');
          const prevSubs = allSubs.filter(s => s.dataset.substatus === 'previsao');

          spQtd.textContent = allSubs.length;
          const parts = [];
          if (vigSubs.length) parts.push(vigSubs.length + (vigSubs.length === 1 ? ' vigente' : ' vigentes'));
          if (encSubs.length) parts.push(encSubs.length + (encSubs.length === 1 ? ' encerrada' : ' encerradas'));
          if (prevSubs.length) parts.push(prevSubs.length + ' com previsão');
          spBreakdown.textContent = parts.length ? ('(' + parts.join(' • ') + ')') : '';

          if (vigSubs.length > 0) {{
            setBannerState('sp-state-vigente');
            const atual = vigSubs[vigSubs.length - 1];
            setPankoReveal(spVigente, atual.dataset.chamadaName || 'Vigente', 'panko-chip-status', 60);
            const parsed = splitDateBr(atual.dataset.deadlineBr);
            if (parsed) {{
              setDateDisplay('DATA FINAL', parsed.dm, parsed.y + ' • Vigente', 'Vigente');
            }} else {{
              setDateDisplay('DATA FINAL', 'VIGENTE', 'Sem data final fixa', 'Vigente');
            }}
          }} else if (prevSubs.length > 0) {{
            setBannerState('sp-state-previsao');
            const pSub = prevSubs[0];
            setPankoReveal(spVigente, 'Aguardando (' + (pSub.dataset.chamadaName || 'Chamada') + ')', 'panko-chip-status', 60);
            const parsed = splitDateBr(pSub.dataset.aviso);
            if (parsed) {{
              setDateDisplay('PREVISÃO', parsed.dm, parsed.y + ' • A partir de', 'Previsto');
            }} else {{
              setDateDisplay('PREVISÃO', 'BREVE', pSub.dataset.aviso || 'Aguardando', 'Previsto');
            }}
          }} else {{
            setBannerState('sp-state-encerrado');
            setPankoReveal(spVigente, 'Nenhuma vigente', 'panko-chip-status', 60);
            const lastEnc = encSubs[encSubs.length - 1];
            const parsed = splitDateBr(lastEnc?.dataset.deadlineBr);
            if (parsed) {{
              setDateDisplay('ENCERRADA EM', parsed.dm, parsed.y + ' • Prazo finalizado', 'Encerrado');
            }} else {{
              setDateDisplay('PRAZO', 'FIM', 'Prazo finalizado', 'Encerrado');
            }}
          }}
        }}
        spBanner.style.display = 'block';
      }} else {{
        spBanner.style.display = 'none';
      }}
    }}

    searchInput.addEventListener('input', () => {{
      clearSearchBtn.style.display = (searchInput.value.trim() || submittedQuery) ? 'inline-flex' : 'none';
      // Se o usuario apagou todo o campo apos uma busca, limpa a busca ativa
      if (!searchInput.value.trim() && submittedQuery) {{
        submittedQuery = '';
        applyFilters(false);
      }}
    }});
    searchInput.addEventListener('keydown', (e) => {{
      if (e.key === 'Enter') {{
        e.preventDefault();
        executeSearch();
      }}
    }});
    searchBtn.addEventListener('click', () => executeSearch());
    clearSearchBtn.addEventListener('click', () => {{
      searchInput.value = '';
      submittedQuery = '';
      applyFilters(false);
      searchInput.focus();
    }});

    catTabs.forEach(btn => {{
      btn.addEventListener('click', () => {{
        const targetCat = btn.dataset.cat;
        if (targetCat === 'all') {{
          // Ao clicar em Todos, limpa toda a selecao de todos os botoes de todas as secoes e busca
          searchInput.value = '';
          submittedQuery = '';
          resetButtonsToDefault();
          applyFilters();
          return;
        }}
        submittedQuery = '';
        catTabs.forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        activeCat = targetCat;
        activeProc = 'all';
        pills.forEach(p => p.classList.remove('active'));
        syncPillsVisibility();
        applyFilters();
      }});
    }});

    clearSectionBtns.forEach(btn => {{
      btn.addEventListener('click', () => {{
        // Limpa a selecao de processo seletivo mas permanece na secao atual (ou na secao do botao clicado)
        submittedQuery = '';
        activeProc = 'all';
        pills.forEach(p => p.classList.remove('active'));
        if (activeCat === 'all') {{
          activeStatus = 'all';
          statusTabs.forEach(b => b.classList.toggle('active', b.dataset.status === 'all'));
        }}
        syncPillsVisibility();
        applyFilters();
      }});
    }});

    masterCatBtns.forEach(btn => {{
      btn.addEventListener('click', () => {{
        submittedQuery = '';
        const targetCat = btn.dataset.masterCat;
        activeCat = targetCat;
        activeProc = 'all';
        catTabs.forEach(b => b.classList.toggle('active', b.dataset.cat === targetCat));
        pills.forEach(p => p.classList.remove('active'));
        syncPillsVisibility();
        applyFilters();
      }});
    }});

    statusTabs.forEach(btn => {{
      btn.addEventListener('click', () => {{
        submittedQuery = '';
        statusTabs.forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        activeStatus = btn.dataset.status;
        applyFilters();
      }});
    }});

    function triggerGooeyNav(container, prevBtn, nextBtn) {{
      if (!container || !nextBtn) return;
      let layer = container.querySelector('.gooey-fx-layer');
      if (!layer) {{
        layer = document.createElement('div');
        layer.className = 'gooey-fx-layer';
        container.appendChild(layer);
      }}
      const cRect = container.getBoundingClientRect();
      const nRect = nextBtn.getBoundingClientRect();
      const toLeft = nRect.left - cRect.left;
      const toTop = nRect.top - cRect.top;

      // Liquid blob gliding from previous active button in the same section
      if (prevBtn && prevBtn !== nextBtn && container.contains(prevBtn)) {{
        const pRect = prevBtn.getBoundingClientRect();
        const blob = document.createElement('div');
        blob.className = 'gooey-trail-pill';
        blob.style.left = (pRect.left - cRect.left) + 'px';
        blob.style.top = (pRect.top - cRect.top) + 'px';
        blob.style.width = pRect.width + 'px';
        blob.style.height = pRect.height + 'px';
        layer.appendChild(blob);
        requestAnimationFrame(() => {{
          blob.style.left = toLeft + 'px';
          blob.style.top = toTop + 'px';
          blob.style.width = nRect.width + 'px';
          blob.style.height = nRect.height + 'px';
          blob.style.opacity = '0';
          blob.style.transform = 'scale(0.96)';
        }});
        setTimeout(() => blob.remove(), 620);
      }}

      // Radial gooey particles around the newly selected pill
      const isDark = document.body.classList.contains('dark-mode');
      const palette = isDark
        ? ['#ffffff', '#e2e8f0', '#93c5fd', '#cbd5e1']
        : ['#2563eb', '#7c3aed', '#3b82f6', '#0ea5e9'];
      const count = 16;
      const cx = toLeft + nRect.width / 2;
      const cy = toTop + nRect.height / 2;
      const rx = nRect.width * 0.44;
      const ry = nRect.height * 0.46;

      for (let i = 0; i < count; i++) {{
        const angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.35;
        const startX = cx + Math.cos(angle) * rx;
        const startY = cy + Math.sin(angle) * ry;
        const dist = 26 + Math.random() * 28;
        const endX = Math.cos(angle) * dist;
        const endY = Math.sin(angle) * dist;
        const time = 520 + Math.round(Math.random() * 260);
        const scale = (0.75 + Math.random() * 0.65).toFixed(2);
        const rot = Math.round((Math.random() - 0.5) * 140) + 'deg';
        const color = palette[i % palette.length];

        const p = document.createElement('span');
        p.className = 'gooey-particle';
        p.style.left = startX + 'px';
        p.style.top = startY + 'px';
        p.style.setProperty('--g-end-x', endX.toFixed(1) + 'px');
        p.style.setProperty('--g-end-y', endY.toFixed(1) + 'px');
        p.style.setProperty('--g-time', time + 'ms');
        p.style.setProperty('--g-scale', scale);
        p.style.setProperty('--g-rot', rot);
        p.style.setProperty('--g-color', color);

        const pt = document.createElement('span');
        pt.className = 'gooey-point';
        p.appendChild(pt);
        layer.appendChild(p);
        setTimeout(() => p.remove(), time + 60);
      }}
    }}

    pills.forEach(btn => {{
      btn.addEventListener('click', () => {{
        submittedQuery = '';
        const pillsBox = btn.closest('.pills');
        const prevActiveInSection = pillsBox ? pillsBox.querySelector('.pill.active') : null;
        const alreadyActive = btn.classList.contains('active');
        pills.forEach(b => b.classList.remove('active'));
        if (alreadyActive) {{
          activeProc = 'all';
        }} else {{
          btn.classList.add('active');
          activeProc = btn.dataset.filter;
          // Ativa automaticamente a categoria correspondente em verde
          const pCat = btn.dataset.cat;
          if (pCat && activeCat === 'all') {{
            activeCat = pCat;
            catTabs.forEach(b => b.classList.toggle('active', b.dataset.cat === pCat));
          }}
        }}
        syncPillsVisibility();
        applyFilters();
        if (!alreadyActive && pillsBox) {{
          triggerGooeyNav(pillsBox, prevActiveInSection, btn);
        }}
      }});
    }});

    // Reavalia prazos no cliente usando a data atual do computador (subcards + linhas + caixas)
    (function highlightExpiredToday() {{
      const now = new Date();
      const todayIso = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
      document.querySelectorAll('tr[data-deadline]').forEach(tr => {{
        const endIso = tr.dataset.deadline;
        const startIso = tr.dataset.start || endIso;
        tr.classList.remove('row-expired', 'row-today');
        if (endIso < todayIso) {{
          tr.classList.add('row-expired');
        }} else if (startIso <= todayIso && todayIso <= endIso) {{
          tr.classList.add('row-today');
        }}
      }});
      document.querySelectorAll('.section-box[data-deadline]').forEach(box => {{
        if (box.dataset.deadline < todayIso) {{
          box.classList.remove('highlight-box');
          box.classList.add('expired-box');
        }}
      }});
      cards.forEach(card => {{
        const subcards = card.querySelectorAll('.chamada-subcard');
        if (subcards.length === 0) return;
        const updatedStatuses = new Set();
        subcards.forEach(sc => {{
          if (sc.dataset.substatus === 'disponivel' && sc.dataset.deadline && sc.dataset.deadline < todayIso) {{
            sc.dataset.substatus = 'encerrado';
            sc.classList.remove('subcard-active');
            sc.classList.add('subcard-expired');
            const b = sc.querySelector('.subcard-header .badge');
            if (b) {{
              b.className = 'badge badge-expired';
              b.textContent = 'Prazo Encerrado';
            }}
          }}
          if (sc.dataset.substatus) updatedStatuses.add(sc.dataset.substatus);
        }});
        card.dataset.statuses = Array.from(updatedStatuses).join(' ');
      }});
    }})();

    syncPillsVisibility();
    updateTopStats();

    // Botao Recolher / Expandir as 3 secoes de botoes com efeito Card Nav (sempre expandido por padrao)
    (function initCollapsePills() {{
      const btn = document.getElementById('collapsePillsBtn');
      const box = document.getElementById('filterPills');
      if (!btn || !box) return;
      const lbl = btn.querySelector('.cn-toggle-label');
      btn.addEventListener('click', () => {{
        const nowCollapsed = box.classList.toggle('collapsed');
        btn.classList.toggle('is-collapsed', nowCollapsed);
        btn.setAttribute('aria-expanded', nowCollapsed ? 'false' : 'true');
        if (lbl) lbl.textContent = nowCollapsed ? 'Mostrar botões' : 'Recolher botões';
      }});
    }})();

    // Menu Gooey "MODOS" (Claro, Escuro, Especial) + Animacao de onda espiral de letras fluindo para a direita no Modo Especial
    (function initModesMenuAndSpecialSpiral() {{
      const menu = document.getElementById('modesMenu');
      const toggleBtn = document.getElementById('modesToggleBtn');
      const optBtns = menu ? menu.querySelectorAll('.gooey-mode-opt') : [];
      const bgCanvas = document.getElementById('spiralCanvasBg');

      let rafId = null;
      let startTime = 0;
      const PHRASE = 'DRCA UFMG REGISTRO ACADEMICO EBAP GRADUACAO SISU ';

      function resizeCanvas(cv) {{
        if (!cv) return null;
        const w = window.innerWidth;
        const h = window.innerHeight;
        if (w <= 4 || h <= 4) return null;
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        if (cv.width !== Math.floor(w * dpr) || cv.height !== Math.floor(h * dpr)) {{
          cv.width = Math.floor(w * dpr);
          cv.height = Math.floor(h * dpr);
        }}
        const ctx = cv.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        return {{ ctx, w, h }};
      }}

      function drawSpiralWave(cv, elapsedSec) {{
        const info = resizeCanvas(cv);
        if (!info) return;
        const {{ ctx, w, h }} = info;
        ctx.clearRect(0, 0, w, h);

        // Espiral circular perfeita SOMENTE no lado direito da pagina (rodando em circulo lentamente)
        const rightMargin = Math.max(0, (w - 1180) / 2);
        const cx = w - Math.min(48, rightMargin * 0.25);
        const cy = h * 0.5;
        const maxR = Math.min(Math.max(rightMargin + 140, 320), h * 0.72);
        const ringStep = 24;
        const ringCount = Math.min(24, Math.floor(maxR / ringStep));

        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';

        for (let rIdx = 2; rIdx <= ringCount; rIdx++) {{
          const radius = rIdx * ringStep;
          const dir = (rIdx % 2 === 0) ? 1 : -1;
          const speed = (0.018 + (rIdx % 4) * 0.004) * dir;
          const baseAngle = elapsedSec * speed + rIdx * 0.65;

          // Anel circular pontilhado perfeito (estilo Hero The Content Architecture)
          ctx.beginPath();
          ctx.setLineDash([1.2, 7.5]);
          ctx.strokeStyle = 'rgba(255, 255, 255, 0.11)';
          ctx.lineWidth = 1;
          ctx.arc(cx, cy, radius, 0, Math.PI * 2);
          ctx.stroke();
          ctx.setLineDash([]);

          // Letras girando em circulo perfeito
          const charArc = 11.5;
          const totalSlots = Math.max(18, Math.floor((2 * Math.PI * radius) / charArc));
          const fontSize = Math.max(8.5, Math.min(12.5, 8.5 + rIdx * 0.15));
          ctx.font = '700 ' + fontSize.toFixed(1) + 'px Consolas, "Courier New", monospace';

          for (let s = 0; s < totalSlots; s++) {{
            const ch = PHRASE[(s + rIdx * 5) % PHRASE.length];
            if (ch === ' ') continue;
            const ang = baseAngle + (s / totalSlots) * Math.PI * 2;
            const x = cx + Math.cos(ang) * radius;
            const y = cy + Math.sin(ang) * radius;
            if (x < -14 || x > w + 14 || y < -14 || y > h + 14) continue;

            const wave = Math.sin(ang * 3 + elapsedSec * 0.35 + rIdx * 1.1);
            if (wave < -0.15) continue;
            const alpha = Math.min(0.74, 0.16 + (wave + 0.15) * 0.48);

            ctx.save();
            ctx.translate(x, y);
            ctx.rotate(ang + Math.PI / 2);
            ctx.fillStyle = 'rgba(241, 245, 249, ' + alpha.toFixed(3) + ')';
            ctx.fillText(ch, 0, 0);
            ctx.restore();
          }}
        }}
      }}

      function stopSpiral() {{
        if (rafId !== null) {{
          cancelAnimationFrame(rafId);
          rafId = null;
        }}
      }}

      function startSpiral() {{
        if (rafId !== null) return;
        startTime = performance.now();
        function frame(now) {{
          if (!document.body.classList.contains('special-mode')) {{
            rafId = null;
            return;
          }}
          const elapsed = (now - startTime) / 1000;
          drawSpiralWave(bgCanvas, elapsed);
          rafId = requestAnimationFrame(frame);
        }}
        rafId = requestAnimationFrame(frame);
      }}

      function applyMode(mode) {{
        const valid = (mode === 'light' || mode === 'dark' || mode === 'special') ? mode : 'dark';
        document.body.classList.toggle('dark-mode', valid === 'dark' || valid === 'special');
        document.body.classList.toggle('special-mode', valid === 'special');
        optBtns.forEach(b => b.classList.toggle('is-active', b.dataset.mode === valid));
        if (valid === 'special') {{
          startSpiral();
        }} else {{
          stopSpiral();
        }}
        try {{ localStorage.setItem('drca_painel_theme', valid); }} catch (e) {{}}
      }}

      let saved = null;
      try {{ saved = localStorage.getItem('drca_painel_theme'); }} catch (e) {{}}
      applyMode(saved || 'dark');

      if (menu && toggleBtn) {{
        toggleBtn.addEventListener('click', (e) => {{
          e.stopPropagation();
          const isOpen = menu.classList.toggle('is-open');
          toggleBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
        }});
        optBtns.forEach(b => {{
          b.addEventListener('click', (e) => {{
            e.stopPropagation();
            applyMode(b.dataset.mode);
            menu.classList.remove('is-open');
            toggleBtn.setAttribute('aria-expanded', 'false');
          }});
        }});
        document.addEventListener('click', (e) => {{
          if (menu.classList.contains('is-open') && !menu.contains(e.target)) {{
            menu.classList.remove('is-open');
            toggleBtn.setAttribute('aria-expanded', 'false');
          }}
        }});
      }}
    }})();

    // Painel rotativo do Calendario Academico (2026-2027+) no topo
    const CALENDAR_DATA = {cal_data_json};
    (function initCalendarTicker() {{
      const ticker = document.getElementById('calTicker');
      const dias = (CALENDAR_DATA && Array.isArray(CALENDAR_DATA.dias))
        ? CALENDAR_DATA.dias.filter(d => Array.isArray(d.itens) && d.itens.length > 0)
        : [];
      if (!ticker || dias.length === 0) return;

      const now = new Date();
      const todayIso = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');

      // Seleciona o dia atual (se tiver informacao) + todos os dias com informacao nos proximos 60 dias corridos
      function selectWindowDays(allDays, refDate) {{
        const fmtIso = (dt) => dt.getFullYear() + '-' + String(dt.getMonth() + 1).padStart(2, '0') + '-' + String(dt.getDate()).padStart(2, '0');
        const refIso = fmtIso(refDate);
        const endDate = new Date(refDate.getFullYear(), refDate.getMonth(), refDate.getDate() + 60);
        const endIso = fmtIso(endDate);

        const isTodayEntry = (d) => d.data === refIso || (d.data_fim && d.data <= refIso && refIso <= d.data_fim);
        const todayEntries = allDays.filter(isTodayEntry);
        const futureEntries = allDays.filter(d => d.data > refIso && d.data <= endIso && !isTodayEntry(d));

        const selected = [];
        todayEntries.forEach(d => selected.push({{ ...d, _isToday: true }}));
        futureEntries.forEach(d => selected.push({{ ...d, _isToday: false }}));

        // Fallback se nao houver nenhum evento dentro dos 60 dias: pega o proximo evento futuro disponivel
        if (selected.length === 0) {{
          const nextAny = allDays.find(d => d.data >= refIso) || allDays[allDays.length - 1];
          selected.push({{ ...nextAny, _isToday: isTodayEntry(nextAny) }});
        }}
        return selected;
      }}

      const windowDays = selectWindowDays(dias, now);
      const dayTagEl = document.getElementById('calDayTag');
      const dateNumEl = document.getElementById('calDateNum');
      const monthSubEl = document.getElementById('calMonthSub');
      const weekdayEl = document.getElementById('calWeekday');
      const counterEl = document.getElementById('calCounter');
      const eventTextEl = document.getElementById('calEventText');
      const progressBarEl = document.getElementById('calProgressBar');
      const prevBtn = document.getElementById('calPrevBtn');
      const pauseBtn = document.getElementById('calPauseBtn');
      const nextBtn = document.getElementById('calNextBtn');

      const INTERVAL_MS = 20000; // 20 segundos estaticos por informacao
      let dayIdx = 0;
      let itemIdx = 0;
      let paused = false;
      let timerId = null;

      function restartProgress() {{
        progressBarEl.style.transition = 'none';
        progressBarEl.style.width = '0%';
        if (paused) return;
        // Forca reflow para reiniciar animacao de 20s
        void progressBarEl.offsetWidth;
        progressBarEl.style.transition = 'width ' + INTERVAL_MS + 'ms linear';
        progressBarEl.style.width = '100%';
      }}

      function abbrSingleDay(part) {{
        const p = (part || '').trim().toLowerCase();
        if (p.startsWith('dom')) return 'DOM';
        if (p.startsWith('seg')) return 'SEG';
        if (p.startsWith('ter')) return 'TER';
        if (p.startsWith('qua')) return 'QUA';
        if (p.startsWith('qui')) return 'QUI';
        if (p.startsWith('sex')) return 'SEX';
        if (p.startsWith('sáb') || p.startsWith('sab')) return 'SÁB';
        return p.slice(0, 3).toUpperCase();
      }}

      function abbrWeekday(w) {{
        const raw = (w || '').trim().toLowerCase();
        if (raw.includes(' a ')) {{
          const [a, b] = raw.split(' a ');
          return abbrSingleDay(a) + '–' + abbrSingleDay(b);
        }}
        if (raw.includes(' e ')) {{
          const [a, b] = raw.split(' e ');
          return abbrSingleDay(a) + '/' + abbrSingleDay(b);
        }}
        return abbrSingleDay(raw);
      }}

      function shortDayNum(curDay) {{
        const ex = curDay.data_exibicao || '';
        const mRangeA = ex.match(/^(\\d{{1,2}})\\s*a\\s*(\\d{{1,2}})/);
        if (mRangeA) return mRangeA[1] + '–' + mRangeA[2];
        const mRangeE = ex.match(/^(\\d{{1,2}})\\s*e\\s*(\\d{{1,2}})/);
        if (mRangeE) return mRangeE[1] + '/' + mRangeE[2];
        const mSingle = ex.match(/^(\\d{{1,2}})/);
        if (mSingle) return mSingle[1];
        return (curDay.data || '').slice(-2);
      }}

      let lastRenderedDateKey = '';

      function formatDayMonth(curDay) {{
        const ex = (curDay.data_exibicao || '').trim();
        const iso = (curDay.data || '').trim();
        const mo = iso.length >= 7 ? iso.slice(5, 7) : '';
        const mRangeA = ex.match(/^(\\d{{1,2}})\\s*(?:a|e)\\s*(\\d{{1,2}})/i);
        if (mRangeA && mo) {{
          return mRangeA[1].padStart(2, '0') + '/' + mRangeA[2].padStart(2, '0') + '-' + mo;
        }}
        const mFull = ex.match(/^(\\d{{1,2}})\\/(\\d{{1,2}})/);
        if (mFull) {{
          return mFull[1].padStart(2, '0') + '-' + mFull[2].padStart(2, '0');
        }}
        if (iso.length >= 10) {{
          return iso.slice(8, 10) + '-' + iso.slice(5, 7);
        }}
        return shortDayNum(curDay);
      }}

      function renderPopInDate(dateStr) {{
        dateNumEl.innerHTML = '';
        let digitOrder = 0;
        Array.from(dateStr).forEach((ch) => {{
          if (ch >= '0' && ch <= '9') {{
            const target = parseInt(ch, 10);
            const win = document.createElement('span');
            win.className = 'cal-reel-win';
            const strip = document.createElement('span');
            strip.className = 'cal-reel-strip';
            // Gira varias vezes como roleta (14 a 22 passos) antes de parar no digito exato
            const spinSteps = 14 + digitOrder * 3;
            const startDigit = (target - spinSteps % 10 + 10) % 10;
            for (let k = 0; k <= spinSteps; k++) {{
              const cell = document.createElement('span');
              cell.className = 'cal-reel-cell';
              cell.textContent = String((startDigit + k) % 10);
              strip.appendChild(cell);
            }}
            win.appendChild(strip);
            dateNumEl.appendChild(win);

            const durMs = 950 + digitOrder * 140;
            const delayMs = digitOrder * 65;
            requestAnimationFrame(() => {{
              void strip.offsetHeight;
              strip.style.transition = 'transform ' + durMs + 'ms cubic-bezier(0.12, 0.88, 0.2, 1) ' + delayMs + 'ms';
              strip.style.transform = 'translateY(-' + (spinSteps * 1.08).toFixed(3) + 'em)';
            }});
            digitOrder++;
          }} else {{
            const sep = document.createElement('span');
            sep.className = 'cal-reel-sep num-pop-char';
            sep.textContent = ch;
            dateNumEl.appendChild(sep);
          }}
        }});
      }}

      function renderTextsReveal(textStr) {{
        eventTextEl.innerHTML = '';
        const words = String(textStr || '').trim().split(/\\s+/).filter(Boolean);
        words.forEach((w, idx) => {{
          const mask = document.createElement('span');
          mask.className = 'tr-mask';
          const inner = document.createElement('span');
          inner.className = 'tr-word';
          inner.style.setProperty('--wi', String(idx));
          inner.textContent = w;
          mask.appendChild(inner);
          eventTextEl.appendChild(mask);
        }});
      }}

      function renderCurrent(animateText = true) {{
        const curDay = windowDays[dayIdx];
        const totalItems = curDay.itens.length;

        dayTagEl.textContent = curDay._isToday ? 'HOJE' : 'PRÓXIMO';
        dayTagEl.classList.toggle('is-today', Boolean(curDay._isToday));

        const dmStr = formatDayMonth(curDay);
        const dateKey = (curDay.data || '') + '|' + dmStr;
        if (dateKey !== lastRenderedDateKey) {{
          lastRenderedDateKey = dateKey;
          renderPopInDate(dmStr);
        }}

        const wAbbr = abbrWeekday(curDay.dia_semana);
        if (monthSubEl) {{
          const yr = (curDay.data || '').slice(0, 4);
          monthSubEl.textContent = wAbbr + (yr ? (' • ' + yr) : '');
        }}
        if (weekdayEl) weekdayEl.textContent = wAbbr;

        const dayLabel = windowDays.length > 1 ? ('Dia ' + (dayIdx + 1) + '/' + windowDays.length + ' • ') : '';
        counterEl.textContent = dayLabel + 'Info ' + (itemIdx + 1) + '/' + totalItems;

        renderTextsReveal(curDay.itens[itemIdx]);
        restartProgress();
      }}

      function stepNext() {{
        const curDay = windowDays[dayIdx];
        if (itemIdx + 1 < curDay.itens.length) {{
          // Ainda ha informacoes no mesmo dia -> mantem o dia estatico e gira so o texto
          itemIdx++;
        }} else {{
          // Acabaram todas as informacoes do dia -> avanca para o proximo dia com informacao
          itemIdx = 0;
          dayIdx = (dayIdx + 1) % windowDays.length;
        }}
        renderCurrent(true);
      }}

      function stepPrev() {{
        if (itemIdx > 0) {{
          itemIdx--;
        }} else {{
          dayIdx = (dayIdx - 1 + windowDays.length) % windowDays.length;
          itemIdx = windowDays[dayIdx].itens.length - 1;
        }}
        renderCurrent(true);
      }}

      function scheduleTick() {{
        if (timerId) clearInterval(timerId);
        if (!paused) {{
          timerId = setInterval(stepNext, INTERVAL_MS);
        }}
      }}

      prevBtn.addEventListener('click', () => {{
        stepPrev();
        scheduleTick();
      }});
      nextBtn.addEventListener('click', () => {{
        stepNext();
        scheduleTick();
      }});
      pauseBtn.addEventListener('click', () => {{
        paused = !paused;
        pauseBtn.textContent = paused ? '▶' : '⏸';
        if (paused) {{
          if (timerId) clearInterval(timerId);
          progressBarEl.style.transition = 'none';
        }} else {{
          restartProgress();
          scheduleTick();
        }}
      }});

      ticker.style.display = 'flex';
      renderCurrent(false);
      scheduleTick();
    }})();

    // Botao fixo CALENDARIO: exibe todos os meses e datas do Calendario Academico logo abaixo
    (function initFullCalendarView() {{
      const calBtn = document.getElementById('calendarViewBtn');
      const calView = document.getElementById('calendarFullView');
      const calSummary = document.getElementById('calFullSummary');
      const calMonthPills = document.getElementById('calMonthPills');
      const calMonthsGrid = document.getElementById('calMonthsGrid');
      const calPdfLink = document.getElementById('calFullPdfLink');
      const statusRow = document.querySelector('.status-and-collapse-row');
      const filterPillsBox = document.getElementById('filterPills');
      const cardsMain = document.getElementById('cardsContainer');
      const collapseBtn = document.getElementById('collapsePillsBtn');
      if (!calBtn || !calView || !calMonthsGrid) return;

      let calOpen = false;
      let built = false;
      let activeMonthKey = 'ALL';

      const MONTH_FULL_NAMES = {{
        '01': 'Janeiro', '02': 'Fevereiro', '03': 'Março', '04': 'Abril',
        '05': 'Maio', '06': 'Junho', '07': 'Julho', '08': 'Agosto',
        '09': 'Setembro', '10': 'Outubro', '11': 'Novembro', '12': 'Dezembro'
      }};

      function escapeHtml(s) {{
        return String(s || '')
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;');
      }}

      function buildCalendarDom() {{
        if (built) return;
        built = true;
        const dias = (CALENDAR_DATA && Array.isArray(CALENDAR_DATA.dias))
          ? CALENDAR_DATA.dias.filter(d => Array.isArray(d.itens) && d.itens.length > 0)
          : [];
        if (CALENDAR_DATA && CALENDAR_DATA.url_pdf_2027 && calPdfLink) {{
          calPdfLink.href = CALENDAR_DATA.url_pdf_2027;
        }}
        const now = new Date();
        const todayIso = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');

        const totalEvents = dias.reduce((acc, d) => acc + d.itens.length, 0);
        if (calSummary) {{
          calSummary.textContent = dias.length + ' datas mapeadas • ' + totalEvents + ' informações distribuídas ao longo de todos os meses';
        }}

        // Agrupa por mes YYYY-MM
        const monthsMap = new Map();
        dias.forEach(d => {{
          const mk = (d.data || '').slice(0, 7) || 'OUTROS';
          if (!monthsMap.has(mk)) monthsMap.set(mk, []);
          monthsMap.get(mk).push(d);
        }});

        // Monta pills de filtro por mes
        const pillsHtml = ['<button type="button" class="cal-month-pill active" data-cal-month="ALL">Todos os meses (' + monthsMap.size + ')</button>'];
        const cardsHtml = [];

        monthsMap.forEach((monthDays, mk) => {{
          const [yr, mo] = mk.split('-');
          const fullTitle = (MONTH_FULL_NAMES[mo] || mk) + (yr ? (' ' + yr) : '');
          const shortLbl = (monthDays[0] && monthDays[0].mes_label) ? monthDays[0].mes_label : fullTitle;
          pillsHtml.push('<button type="button" class="cal-month-pill" data-cal-month="' + escapeHtml(mk) + '">' + escapeHtml(shortLbl) + '</button>');

          const rowsHtml = monthDays.map(d => {{
            const isToday = d.data === todayIso || (d.data_fim && d.data <= todayIso && todayIso <= d.data_fim);
            const isPast = !isToday && (d.data_fim ? d.data_fim < todayIso : d.data < todayIso);
            const isHoliday = (d.itens || []).some(it => /\\b(feriado|recesso)\\b/i.test(String(it || '')));
            const clsList = [];
            if (isToday) clsList.push('cal-row-today');
            else if (isPast) clsList.push('cal-row-past');
            if (isHoliday) clsList.push('cal-row-holiday');
            const trCls = clsList.join(' ');
            const todayBadge = isToday ? '<span class="cal-today-pill">HOJE</span>' : '';
            const evHtml = d.itens.length === 1
              ? escapeHtml(d.itens[0])
              : '<ul class="cal-events-list">' + d.itens.map(it => '<li>' + escapeHtml(it) + '</li>').join('') + '</ul>';
            return '<tr class="' + trCls + '">'
              + '<td class="cal-date-cell">' + escapeHtml(d.data_exibicao || d.data)
              + '<span class="cal-weekday-sub">' + escapeHtml(d.dia_semana || '') + '</span>'
              + todayBadge + '</td>'
              + '<td>' + evHtml + '</td>'
              + '</tr>';
          }}).join('');

          cardsHtml.push(
            '<article class="cal-month-card" data-cal-month-card="' + escapeHtml(mk) + '">'
            + '<div class="cal-month-head"><h3>' + escapeHtml(fullTitle) + '</h3>'
            + '<span class="cal-month-count">' + monthDays.length + (monthDays.length === 1 ? ' data' : ' datas') + '</span></div>'
            + '<table class="cal-month-table"><thead><tr><th>Data</th><th>Informações do Calendário Acadêmico</th></tr></thead>'
            + '<tbody>' + rowsHtml + '</tbody></table>'
            + '</article>'
          );
        }});

        calMonthPills.innerHTML = pillsHtml.join('');
        calMonthsGrid.innerHTML = cardsHtml.join('');

        calMonthPills.addEventListener('click', (e) => {{
          const btn = e.target.closest('.cal-month-pill');
          if (!btn) return;
          activeMonthKey = btn.dataset.calMonth || 'ALL';
          calMonthPills.querySelectorAll('.cal-month-pill').forEach(b => b.classList.toggle('active', b === btn));
          calMonthsGrid.querySelectorAll('.cal-month-card').forEach(c => {{
            c.style.display = (activeMonthKey === 'ALL' || c.dataset.calMonthCard === activeMonthKey) ? '' : 'none';
          }});
        }});
      }}

      function closeCalendarOnly() {{
        calOpen = false;
        calBtn.classList.remove('is-active');
        calBtn.setAttribute('aria-pressed', 'false');
        calView.classList.remove('is-visible');
      }}

      function restoreNormalProcessView() {{
        if (statusRow) statusRow.style.display = '';
        if (filterPillsBox) filterPillsBox.style.display = '';
        if (cardsMain) cardsMain.style.display = '';
        if (collapseBtn) collapseBtn.style.visibility = '';
      }}

      window.__drcaViews = window.__drcaViews || {{}};
      window.__drcaViews.closeCalendar = closeCalendarOnly;
      window.__drcaViews.restoreNormal = restoreNormalProcessView;

      function setCalendarOpen(open) {{
        if (open) {{
          if (window.__drcaViews.closePhones) window.__drcaViews.closePhones();
          if (window.__drcaViews.closeErrors) window.__drcaViews.closeErrors();
          calOpen = true;
          calBtn.classList.add('is-active');
          calBtn.setAttribute('aria-pressed', 'true');
          buildCalendarDom();
          calView.classList.add('is-visible');
          if (statusRow) statusRow.style.display = 'none';
          if (filterPillsBox) filterPillsBox.style.display = 'none';
          if (cardsMain) cardsMain.style.display = 'none';
          if (spBanner) spBanner.style.display = 'none';
          if (collapseBtn) collapseBtn.style.visibility = 'hidden';
          catTabs.forEach(b => b.classList.remove('active'));
        }} else {{
          closeCalendarOnly();
          restoreNormalProcessView();
          applyFilters();
        }}
      }}

      calBtn.addEventListener('click', () => {{
        setCalendarOpen(!calOpen);
      }});

      // Fecha todas as visoes especiais ao clicar em LIMPAR, categorias ou buscar
      function exitAllSpecialViews() {{
        if (window.__drcaViews.closeCalendar) window.__drcaViews.closeCalendar();
        if (window.__drcaViews.closePhones) window.__drcaViews.closePhones();
        if (window.__drcaViews.closeErrors) window.__drcaViews.closeErrors();
        restoreNormalProcessView();
      }}
      catTabs.forEach(b => b.addEventListener('click', exitAllSpecialViews, true));
      if (searchBtn) searchBtn.addEventListener('click', exitAllSpecialViews, true);
      if (searchInput) searchInput.addEventListener('keydown', (e) => {{ if (e.key === 'Enter') exitAllSpecialViews(); }}, true);
    }})();

    // Botao fixo TELEFONES: exibe a Lista Telefonica completa separada por setor
    const PHONES_DATA = {phones_data_json};
    (function initPhonesView() {{
      const phoneBtn = document.getElementById('phonesViewBtn');
      const phoneView = document.getElementById('phonesFullView');
      const phoneSummary = document.getElementById('phonesSummary');
      const phoneMasterCol = document.getElementById('phonesMasterCol');
      const phonePills = document.getElementById('phonesSectorPills');
      const phoneGrid = document.getElementById('phonesSectorsGrid');
      const phoneSearch = document.getElementById('phonesSearchInput');
      const statusRow = document.querySelector('.status-and-collapse-row');
      const filterPillsBox = document.getElementById('filterPills');
      const cardsMain = document.getElementById('cardsContainer');
      const collapseBtn = document.getElementById('collapsePillsBtn');
      if (!phoneBtn || !phoneView || !phoneGrid) return;

      let phonesOpen = false;
      let built = false;
      let activeSectorId = 'ALL';

      function escP(s) {{
        return String(s || '')
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;');
      }}

      function normP(s) {{
        return String(s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toLowerCase();
      }}

      function renderPhoneChips(raw) {{
        const txt = String(raw || '').trim();
        if (!txt || txt === '—') return '<span class="muted">—</span>';
        if (txt.includes('não encontrado')) return '<span class="muted">' + escP(txt) + '</span>';
        const parts = txt.split(/\\s*(?:,|\\be\\b)\\s*/).map(x => x.trim()).filter(Boolean);
        return parts.map(num => '<span class="phone-num-chip">' + escP(num) + '</span>').join('');
      }}

      function renderEmails(raw) {{
        const txt = String(raw || '').trim();
        if (!txt || txt === '—') return '<span class="muted">—</span>';
        const parts = txt.split(/\\s*,\\s*/).map(x => x.trim()).filter(Boolean);
        return parts.map(em => '<a class="phone-email-link" href="mailto:' + escP(em) + '">' + escP(em) + '</a>').join('');
      }}

      function renderLinks(item) {{
        const out = [];
        const normUrl = (u) => String(u || '').trim().replace(/\\/+$/, '').toLowerCase();
        const mainUrl = (item.link && item.link.url) ? item.link.url.trim() : '';
        const srcUrl = (item.fonte && item.fonte.url) ? item.fonte.url.trim() : '';
        const srcLbl = (item.fonte && item.fonte.label) ? item.fonte.label.trim() : 'Fonte';
        if (mainUrl) {{
          out.push('<a class="phone-ext-link jelly-chip" href="' + escP(mainUrl) + '" target="_blank" rel="noopener noreferrer"><span class="jelly-dot" aria-hidden="true"></span><span>🌐 Página</span></a>');
        }}
        const isRedundant = !srcUrl || normUrl(srcUrl) === normUrl(mainUrl) || normP(srcLbl) === 'mesma pagina';
        if (!isRedundant) {{
          out.push('<a class="phone-ext-link src-link jelly-chip" href="' + escP(srcUrl) + '" target="_blank" rel="noopener noreferrer"><span class="jelly-dot" aria-hidden="true"></span><span>🔗 ' + escP(srcLbl) + '</span></a>');
        }}
        return out.length ? ('<div class="phone-links-group jelly-group">' + out.join('') + '</div>') : '<span class="muted">—</span>';
      }}

      function filterPhoneRows() {{
        const q = normP(phoneSearch ? phoneSearch.value.trim() : '');
        phoneGrid.querySelectorAll('.phone-sector-card').forEach(card => {{
          const matchSector = (activeSectorId === 'ALL' || card.dataset.phoneSector === activeSectorId);
          if (!matchSector) {{
            card.style.display = 'none';
            return;
          }}
          let visibleRows = 0;
          card.querySelectorAll('tbody tr').forEach(tr => {{
            const ok = !q || (tr.dataset.search || '').includes(q);
            tr.style.display = ok ? '' : 'none';
            if (ok) visibleRows++;
          }});
          card.style.display = visibleRows > 0 ? '' : 'none';
        }});
      }}

      function buildPhonesDom() {{
        if (built) return;
        built = true;
        const rawList = Array.isArray(PHONES_DATA) ? PHONES_DATA.slice() : [];
        rawList.sort((a, b) => {{
          const aIsMain = normP(a.titulo).includes('colegiados de graduacao da ufmg');
          const bIsMain = normP(b.titulo).includes('colegiados de graduacao da ufmg');
          if (aIsMain && !bIsMain) return -1;
          if (!aIsMain && bIsMain) return 1;
          return normP(a.titulo).localeCompare(normP(b.titulo));
        }});
        const list = rawList;
        const total = list.reduce((acc, s) => acc + (s.itens ? s.itens.length : 0), 0);
        if (phoneSummary) {{
          phoneSummary.textContent = list.length + ' setores organizados • ' + total + ' contatos com telefones, e-mails e links oficiais';
        }}

        if (phoneMasterCol) {{
          phoneMasterCol.innerHTML = '<button type="button" class="phone-master-all-btn active" data-phone-sec="ALL" title="Exibir todas as seções da lista telefônica"><span class="p-dot" aria-hidden="true"></span><span>Todos (' + list.length + ')</span></button>';
        }}
        const pillsHtml = [];
        const cardsHtml = [];

        list.forEach((sec, idx) => {{
          const num = idx + 1;
          pillsHtml.push(
            '<button type="button" class="phone-sector-pill" data-phone-sec="' + escP(sec.id) + '">'
            + '<span class="p-dot" aria-hidden="true"></span>'
            + '<span class="phone-sec-num">' + num + '</span>'
            + '<span>' + escP(sec.titulo) + ' (' + sec.itens.length + ')</span>'
            + '</button>'
          );
          const originHtml = (sec.origem && sec.origem.url)
            ? '<a class="phone-ext-link src-link jelly-chip" href="' + escP(sec.origem.url) + '" target="_blank" rel="noopener noreferrer"><span class="jelly-dot" aria-hidden="true"></span><span>🔗 Origem: ' + escP(sec.origem.label || 'Página') + '</span></a>'
            : '';

          const thead = sec.tem_sala
            ? '<tr><th>Nome / Setor</th><th>Sala</th><th>Telefone(s)</th><th>E-mail(s)</th><th>Links</th></tr>'
            : '<tr><th>Nome / Colegiado</th><th>Telefone(s)</th><th>E-mail(s)</th><th>Links</th></tr>';

          const rowsHtml = sec.itens.map(it => {{
            const searchKey = normP([it.nome, it.sala, it.telefones, it.emails, sec.titulo].filter(Boolean).join(' '));
            const salaTd = sec.tem_sala ? '<td style="white-space:nowrap;font-weight:700;color:#334155;">' + escP(it.sala || '—') + '</td>' : '';
            return '<tr data-search="' + escP(searchKey) + '">'
              + '<td class="phone-name-cell">' + escP(it.nome) + '</td>'
              + salaTd
              + '<td>' + renderPhoneChips(it.telefones) + '</td>'
              + '<td>' + renderEmails(it.emails) + '</td>'
              + '<td>' + renderLinks(it) + '</td>'
              + '</tr>';
          }}).join('');

          cardsHtml.push(
            '<article class="phone-sector-card" data-phone-sector="' + escP(sec.id) + '">'
            + '<div class="phone-sector-head"><h3>' + num + ' — ' + escP(sec.titulo) + '</h3>'
            + '<div class="phone-sector-meta">' + originHtml + '</div></div>'
            + '<div class="phone-table-wrap"><table class="phone-table"><thead>' + thead + '</thead><tbody>' + rowsHtml + '</tbody></table></div>'
            + '</article>'
          );
        }});

        phonePills.innerHTML = pillsHtml.join('');
        phoneGrid.innerHTML = cardsHtml.join('');

        function selectSector(secId) {{
          activeSectorId = secId || 'ALL';
          const masterBtn = phoneMasterCol ? phoneMasterCol.querySelector('.phone-master-all-btn') : null;
          if (masterBtn) masterBtn.classList.toggle('active', activeSectorId === 'ALL');
          phonePills.querySelectorAll('.phone-sector-pill').forEach(b => {{
            b.classList.toggle('active', b.dataset.phoneSec === activeSectorId);
          }});
          filterPhoneRows();
        }}

        if (phoneMasterCol) {{
          phoneMasterCol.addEventListener('click', (e) => {{
            const btn = e.target.closest('.phone-master-all-btn');
            if (btn) selectSector('ALL');
          }});
        }}
        phonePills.addEventListener('click', (e) => {{
          const btn = e.target.closest('.phone-sector-pill');
          if (!btn) return;
          const target = btn.dataset.phoneSec || 'ALL';
          selectSector(activeSectorId === target ? 'ALL' : target);
        }});
        if (phoneSearch) {{
          phoneSearch.addEventListener('input', filterPhoneRows);
        }}
      }}

      function closePhonesOnly() {{
        phonesOpen = false;
        phoneBtn.classList.remove('is-active');
        phoneBtn.setAttribute('aria-pressed', 'false');
        phoneView.classList.remove('is-visible');
      }}

      window.__drcaViews = window.__drcaViews || {{}};
      window.__drcaViews.closePhones = closePhonesOnly;

      function setPhonesOpen(open) {{
        if (open) {{
          if (window.__drcaViews.closeCalendar) window.__drcaViews.closeCalendar();
          if (window.__drcaViews.closeErrors) window.__drcaViews.closeErrors();
          phonesOpen = true;
          phoneBtn.classList.add('is-active');
          phoneBtn.setAttribute('aria-pressed', 'true');
          buildPhonesDom();
          phoneView.classList.add('is-visible');
          if (statusRow) statusRow.style.display = 'none';
          if (filterPillsBox) filterPillsBox.style.display = 'none';
          if (cardsMain) cardsMain.style.display = 'none';
          if (spBanner) spBanner.style.display = 'none';
          if (collapseBtn) collapseBtn.style.visibility = 'hidden';
          catTabs.forEach(b => b.classList.remove('active'));
        }} else {{
          closePhonesOnly();
          if (window.__drcaViews.restoreNormal) window.__drcaViews.restoreNormal();
          applyFilters();
        }}
      }}

      phoneBtn.addEventListener('click', () => setPhonesOpen(!phonesOpen));
    }})();

    // Card Nav dropdown (Ver texto integral do PDF)
    document.addEventListener('click', (e) => {{
      const bar = e.target.closest('.card-nav-bar');
      if (bar) {{
        const wrap = bar.closest('.card-nav-pdf');
        if (!wrap) return;
        const isOpen = wrap.classList.toggle('is-open');
        wrap.dataset.open = isOpen ? 'true' : 'false';
        bar.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
      }}
    }});

    // Botao "Erros" abaixo de "Limpar" em cada secao (Educacao Basica, Graduacao, SISU)
    const REVISAO_ERROS_DATA = {revisao_erros_json};
    (function initSectionErrorsView() {{
      const errBtns = document.querySelectorAll('.errors-section-btn');
      const errView = document.getElementById('errorsFullView');
      const errTitle = document.getElementById('errorsHeroTitle');
      const errSub = document.getElementById('errorsHeroSub');
      const errContainer = document.getElementById('errorsBlocksContainer');
      const errTxtPre = document.getElementById('errorsTxtPre');
      const errPdfZipBtn = document.getElementById('errorsPdfZipBtn');
      const errDownloadBtn = document.getElementById('errorsDownloadBtn');
      const errCopyBtn = document.getElementById('errorsCopyBtn');
      const errCloseBtn = document.getElementById('errorsCloseBtn');
      const cardsMain = document.getElementById('cardsContainer');
      const calView = document.getElementById('calendarFullView');
      const calBtn = document.getElementById('calendarViewBtn');
      if (!errView || !errContainer) return;

      let activeErrorSector = null;
      let currentPlainText = '';

      function escH(s) {{
        return String(s || '')
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;');
      }}

      function highlightErrorText(trecho, errObj) {{
        const raw = String(trecho || '');
        if (!raw) return '';
        let targets = [];
        if (errObj && errObj.erro_exato) {{
          if (Array.isArray(errObj.erro_exato)) {{
            targets = errObj.erro_exato.map(x => String(x || '').trim()).filter(Boolean);
          }} else if (typeof errObj.erro_exato === 'string' && errObj.erro_exato.trim()) {{
            targets = [errObj.erro_exato.trim()];
          }}
        }}
        if (!targets.length && errObj && Array.isArray(errObj.substituicoes)) {{
          targets = errObj.substituicoes.map(s => String((s && s.de) || '').trim()).filter(Boolean);
        }}
        if (!targets.length) {{
          return escH(raw);
        }}
        // Ordena do maior para o menor para evitar cortes parciais
        const uniq = [...new Set(targets)].sort((a, b) => b.length - a.length);
        const ranges = [];
        const rawLower = raw.toLowerCase();
        uniq.forEach(t => {{
          const tLow = t.toLowerCase();
          let pos = 0;
          while (pos < rawLower.length) {{
            const idx = rawLower.indexOf(tLow, pos);
            if (idx === -1) break;
            const end = idx + t.length;
            const overlaps = ranges.some(r => idx < r[1] && end > r[0]);
            if (!overlaps) {{
              ranges.push([idx, end]);
            }}
            pos = end;
          }}
        }});
        if (!ranges.length) {{
          return escH(raw);
        }}
        ranges.sort((a, b) => a[0] - b[0]);
        let out = '';
        let cursor = 0;
        ranges.forEach(([s, e]) => {{
          if (s > cursor) out += escH(raw.slice(cursor, s));
          out += '<span class="err-wrong-mark">' + escH(raw.slice(s, e)) + '</span>';
          cursor = e;
        }});
        if (cursor < raw.length) out += escH(raw.slice(cursor));
        return out;
      }}

      function buildPlainTextDoc(sec) {{
        const lines = [];
        lines.push('================================================================================');
        lines.push('REVISAO DE ERROS DE PORTUGUES E CONSISTENCIA — ' + (sec.nome || '').toUpperCase());
        lines.push('Atualizado em: ' + (sec.atualizado_em || '—') + ' | Total de apontamentos: ' + (sec.total_erros || 0));
        lines.push('================================================================================');
        lines.push('');
        lines.push('1. ERROS NA PAGINA DO SETOR (TITULOS DOS PROCESSOS NO SITE DA UFMG)');
        lines.push('--------------------------------------------------------------------------------');
        if (!sec.erros_pagina || sec.erros_pagina.length === 0) {{
          lines.push('Nenhum erro identificado nos títulos da página deste setor.');
        }} else {{
          sec.erros_pagina.forEach((e, idx) => {{
            lines.push((idx + 1) + ') [' + (e.tipo || 'Erro') + '] ' + (e.trecho || e.processo || ''));
            lines.push('   Sugestao: ' + (e.sugestao || ''));
          }});
        }}
        lines.push('');
        lines.push('2. ERROS NAS INSTRUCOES (POR PROCESSO SELETIVO E CHAMADA)');
        lines.push('--------------------------------------------------------------------------------');
        if (!sec.processos || sec.processos.length === 0) {{
          lines.push('Nenhuma instrução publicada para revisão neste setor até o momento.');
        }} else {{
          sec.processos.forEach(p => {{
            lines.push('');
            lines.push('PROCESSO: ' + p.processo);
            (p.chamadas || []).forEach(c => {{
              lines.push('  CHAMADA: ' + c.chamada);
              (c.instrucoes || []).forEach(inst => {{
                lines.push('    PDF: ' + inst.titulo_pdf + ' (' + inst.url + ')');
                if (!inst.erros || inst.erros.length === 0) {{
                  lines.push('      - Nenhum erro encontrado.');
                }} else {{
                  inst.erros.forEach((e, idx) => {{
                    lines.push('      ' + (idx + 1) + ') [Pag. ' + (e.localizacao || e.pagina || '-') + ' | ' + (e.tipo || 'Erro') + '] ' + (e.trecho || ''));
                    lines.push('         Sugestao: ' + (e.sugestao || ''));
                  }});
                }}
              }});
            }});
          }});
        }}
        return lines.join('\\n');
      }}

      function closeErrorsView() {{
        activeErrorSector = null;
        errView.classList.remove('is-visible');
        errBtns.forEach(b => b.classList.remove('is-active'));
        const calVis = calView && calView.classList.contains('is-visible');
        const phEl = document.getElementById('phonesFullView');
        const phVis = phEl && phEl.classList.contains('is-visible');
        if (cardsMain && !calVis && !phVis) {{
          cardsMain.style.display = '';
        }}
      }}

      window.__drcaViews = window.__drcaViews || {{}};
      window.__drcaViews.closeErrors = closeErrorsView;

      function openErrorsSector(secId) {{
        const sec = REVISAO_ERROS_DATA && REVISAO_ERROS_DATA[secId];
        if (!sec) return;
        if (window.__drcaViews.closeCalendar) window.__drcaViews.closeCalendar();
        if (window.__drcaViews.closePhones) window.__drcaViews.closePhones();
        if (window.__drcaViews.restoreNormal) window.__drcaViews.restoreNormal();
        activeErrorSector = secId;

        errBtns.forEach(b => b.classList.toggle('is-active', b.dataset.errorsCat === secId));
        errTitle.textContent = '⚠ Revisão de Erros — ' + sec.nome;
        errSub.textContent = sec.total_erros + (sec.total_erros === 1 ? ' apontamento encontrado' : ' apontamentos encontrados')
          + ' (página do setor + instruções por processo e chamada) • Atualizado em ' + (sec.atualizado_em || '—');

        if (errPdfZipBtn) {{
          const pdfTarget = sec.single_pdf_corrigido || sec.zip_corrigidos;
          if (pdfTarget && sec.qtd_pdfs_corrigidos > 0) {{
            errPdfZipBtn.href = pdfTarget;
            errPdfZipBtn.style.display = 'inline-flex';
            errPdfZipBtn.textContent = sec.qtd_pdfs_corrigidos === 1
              ? '📄 PDF Corrigido'
              : '📄 PDF Corrigido (' + sec.qtd_pdfs_corrigidos + ' PDFs .zip)';
          }} else {{
            errPdfZipBtn.style.display = 'none';
            errPdfZipBtn.href = '#';
          }}
        }}

        const blocks = [];
        // Bloco 1: Erros na pagina do setor
        let pageBodyHtml = '';
        if (!sec.erros_pagina || sec.erros_pagina.length === 0) {{
          pageBodyHtml = '<p class="muted" style="margin:0;">Nenhum erro identificado nos títulos da página de ' + escH(sec.nome) + '.</p>';
        }} else {{
          const prows = sec.erros_pagina.map(e =>
            '<tr><td><strong>' + highlightErrorText(e.trecho || e.processo, e) + '</strong></td>'
            + '<td><span class="err-type-badge">' + escH(e.tipo || 'Erro') + '</span></td>'
            + '<td>' + escH(e.sugestao) + '</td></tr>'
          ).join('');
          pageBodyHtml = '<table class="errors-table"><colgroup><col style="width:38%;"><col style="width:24%;"><col style="width:38%;"></colgroup><thead><tr><th>Trecho na página</th><th>Tipo</th><th>Sugestão corrigida</th></tr></thead><tbody>' + prows + '</tbody></table>';
        }}
        blocks.push(
          '<div class="errors-block-card">'
          + '<div class="errors-block-head page-errs-head"><h3>🌐 Erros na Página do Setor (' + escH(sec.nome) + ')</h3><span>' + (sec.erros_pagina ? sec.erros_pagina.length : 0) + ' item(ns)</span></div>'
          + '<div class="errors-block-body">' + pageBodyHtml + '</div></div>'
        );

        // Bloco 2: Erros por Processo Seletivo -> Chamada -> PDF
        if (!sec.processos || sec.processos.length === 0) {{
          blocks.push(
            '<div class="errors-block-card"><div class="errors-block-head"><h3>📄 Instruções Publicadas</h3></div>'
            + '<div class="errors-block-body"><p class="muted" style="margin:0;">Nenhuma instrução em PDF publicada neste setor até o momento.</p></div></div>'
          );
        }} else {{
          sec.processos.forEach(p => {{
            let procErrTotal = 0;
            const chHtml = (p.chamadas || []).map(c => {{
              return (c.instrucoes || []).map(inst => {{
                const errs = inst.erros || [];
                procErrTotal += errs.length;
                let innerTbl = '<p class="muted" style="margin:0;">Nenhum erro de português identificado neste PDF.</p>';
                if (errs.length > 0) {{
                  const rows = errs.map(e =>
                    '<tr><td style="text-align:center;font-weight:800;">' + escH(e.localizacao || e.pagina || '-') + '</td>'
                    + '<td><code>' + highlightErrorText(e.trecho, e) + '</code></td>'
                    + '<td><span class="err-type-badge">' + escH(e.tipo || 'Erro') + '</span></td>'
                    + '<td>' + escH(e.sugestao) + '</td></tr>'
                  ).join('');
                  innerTbl = '<table class="errors-table"><colgroup><col style="width:15%;"><col style="width:34%;"><col style="width:20%;"><col style="width:31%;"></colgroup><thead><tr><th>Pág.</th><th>Trecho original</th><th>Tipo</th><th>Sugestão corrigida</th></tr></thead><tbody>' + rows + '</tbody></table>';
                }}
                const corrBtnHtml = inst.pdf_corrigido
                  ? '<a class="btn-link btn-secondary jelly-chip btn-pdf-corrected" href="' + escH(inst.pdf_corrigido) + '" target="_blank" download><span class="jelly-dot" aria-hidden="true"></span><span>📄 PDF Corrigido</span></a>'
                  : '';
                const origBtnHtml = '<a class="btn-link btn-secondary jelly-chip" href="' + escH(inst.url) + '" target="_blank"><span class="jelly-dot" aria-hidden="true"></span><span>📄 Abrir PDF original</span></a>';
                return '<div style="display:flex;flex-direction:column;gap:8px;">'
                  + '<div class="errors-chamada-title"><span>📌 ' + escH(c.chamada) + ' — ' + escH(inst.titulo_pdf) + ' (' + errs.length + ' erro(s))</span>'
                  + '<div class="errors-chamada-actions">' + corrBtnHtml + origBtnHtml + '</div></div>'
                  + innerTbl + '</div>';
              }}).join('');
            }}).join('');
            blocks.push(
              '<div class="errors-block-card">'
              + '<div class="errors-block-head"><h3>' + escH(p.processo) + '</h3><span>' + procErrTotal + ' apontamento(s)</span></div>'
              + '<div class="errors-block-body">' + chHtml + '</div></div>'
            );
          }});
        }}

        errContainer.innerHTML = blocks.join('');
        currentPlainText = buildPlainTextDoc(sec);
        if (errTxtPre) errTxtPre.textContent = currentPlainText;

        if (cardsMain) cardsMain.style.display = 'none';
        if (spBanner) spBanner.style.display = 'none';
        errView.classList.add('is-visible');
        errView.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
      }}

      errBtns.forEach(btn => {{
        btn.addEventListener('click', () => {{
          const secId = btn.dataset.errorsCat;
          if (activeErrorSector === secId) {{
            closeErrorsView();
            applyFilters();
          }} else {{
            openErrorsSector(secId);
          }}
        }});
      }});

      if (errCloseBtn) {{
        errCloseBtn.addEventListener('click', () => {{
          closeErrorsView();
          applyFilters();
        }});
      }}
      if (errDownloadBtn) {{
        errDownloadBtn.addEventListener('click', () => {{
          if (!currentPlainText) return;
          const blob = new Blob([currentPlainText], {{ type: 'text/plain;charset=utf-8' }});
          const a = document.createElement('a');
          a.href = URL.createObjectURL(blob);
          a.download = 'ERROS_PORTUGUES_' + (activeErrorSector || 'SETOR').toUpperCase() + '.txt';
          document.body.appendChild(a);
          a.click();
          setTimeout(() => {{ URL.revokeObjectURL(a.href); a.remove(); }}, 200);
        }});
      }}
      if (errCopyBtn) {{
        errCopyBtn.addEventListener('click', async () => {{
          if (!currentPlainText) return;
          try {{
            await navigator.clipboard.writeText(currentPlainText);
            const orig = errCopyBtn.textContent;
            errCopyBtn.textContent = '✅ Copiado!';
            setTimeout(() => {{ errCopyBtn.textContent = orig; }}, 1800);
          }} catch (e) {{}}
        }});
      }}

      // Fecha a visao de erros automaticamente ao clicar em qualquer aba, processo, limpar ou busca
      [...catTabs, ...masterCatBtns, ...clearSectionBtns, ...pills, ...statusTabs].forEach(el => {{
        el.addEventListener('click', () => {{ if (activeErrorSector) closeErrorsView(); }}, true);
      }});
      if (calBtn) calBtn.addEventListener('click', () => {{ if (activeErrorSector) closeErrorsView(); }}, true);
      if (searchBtn) searchBtn.addEventListener('click', () => {{ if (activeErrorSector) closeErrorsView(); }}, true);
      if (searchInput) searchInput.addEventListener('keydown', (e) => {{ if (e.key === 'Enter' && activeErrorSector) closeErrorsView(); }}, true);
    }})();

    // === TESTE V2: Controle Card Nav das chamadas nos cards + Botao Voltar ao inicio ===
    (function initTesteV2Controls() {{
      document.querySelectorAll('.chamada-card').forEach(card => {{
        const navBox = card.querySelector('.card-nav-proc');
        const btn = card.querySelector('.proc-cascade-btn');
        const chamPills = card.querySelectorAll('.cham-cascade-pill');
        if (navBox && btn) {{
          btn.addEventListener('click', (ev) => {{
            ev.stopImmediatePropagation();
            const isOpen = navBox.classList.toggle('is-open');
            navBox.dataset.open = isOpen ? 'true' : 'false';
            btn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
          }}, true);
        }}
        chamPills.forEach(cp => {{
          cp.addEventListener('click', () => {{
            const targetIdx = cp.dataset.chamIdx || 'all';
            card.dataset.activeCham = targetIdx;
            chamPills.forEach(x => x.classList.toggle('is-active', x === cp));
            if (typeof activeStatus !== 'undefined' && activeStatus !== 'all') {{
              activeStatus = 'all';
              statusTabs.forEach(t => t.classList.toggle('active', t.dataset.status === 'all'));
            }}
            applyFilters(false);
            const firstSub = card.querySelector('.chamada-subcard:not([style*="display: none"])');
            if (firstSub) {{
              const y = firstSub.getBoundingClientRect().top + window.scrollY - 90;
              window.scrollTo({{ top: Math.max(0, y), behavior: 'smooth' }});
            }}
          }});
        }});
      }});

      // Ao clicar em LIMPAR, mantem menus de chamadas e secoes de botoes maximizados por padrao e restaura chamada vigente
      const limparBtn = document.querySelector('.cat-tab-limpar');
      if (limparBtn) {{
        limparBtn.addEventListener('click', () => {{
          const pillsBox = document.getElementById('filterPills');
          const collapseBtn = document.getElementById('collapsePillsBtn');
          if (pillsBox && collapseBtn) {{
            pillsBox.classList.remove('collapsed');
            collapseBtn.classList.remove('is-collapsed');
            collapseBtn.setAttribute('aria-expanded', 'true');
            const lbl = collapseBtn.querySelector('.cn-toggle-label');
            if (lbl) lbl.textContent = 'Recolher botões';
          }}
          document.querySelectorAll('.chamada-card').forEach(card => {{
            const defIdx = card.dataset.defaultCham || 'all';
            card.dataset.activeCham = defIdx;
            const navBox = card.querySelector('.card-nav-proc');
            const btn = card.querySelector('.proc-cascade-btn');
            if (navBox && btn) {{
              navBox.classList.add('is-open');
              navBox.dataset.open = 'true';
              btn.setAttribute('aria-expanded', 'true');
            }}
            card.querySelectorAll('.cham-cascade-pill').forEach(cp => {{
              cp.classList.toggle('is-active', (cp.dataset.chamIdx || 'all') === defIdx);
            }});
          }});
        }}, true);
      }}

      // Botao flutuante Voltar ao inicio que segue a rolagem
      const backBtn = document.getElementById('backToTopBtn');
      if (backBtn) {{
        const toggleBackBtn = () => {{
          backBtn.classList.toggle('is-visible', window.scrollY > 220);
        }};
        window.addEventListener('scroll', toggleBackBtn, {{ passive: true }});
        toggleBackBtn();
        backBtn.addEventListener('click', () => {{
          const target = document.querySelector('.sticky-search-wrap') || document.body;
          const y = target === document.body ? 0 : Math.max(0, target.getBoundingClientRect().top + window.scrollY - 12);
          window.scrollTo({{ top: y, behavior: 'smooth' }});
        }});
      }}
    }})();
  </script>
</body>
</html>
"""
    html_path = out_dir / "painel_ebap.html"
    html_path.write_text(html_doc, encoding="utf-8")
    print(f"Painel HTML interativo gerado em: {html_path}")


def cmd_listar(out_dir: Path) -> int:
    cache_file = out_dir / "cache" / "ebap_cache.json"
    data = load_cache(cache_file)
    if not data:
        print("Cache vazio. Execute primeiro: python coletar_ebap.py atualizar")
        return 1

    print(f"Ultima atualizacao: {data.get('atualizado_em')}")
    ordered_processos = sorted(
        data.get("processos", []),
        key=lambda p: (0 if p.get("categoria_id", "ebap") == "ebap" else 1, process_sort_key(p)),
    )

    for proc in ordered_processos:
        print(f"\n- {proc['nome']} ({len(proc.get('chamadas', []))} chamada(s))")
        for cham in proc.get("chamadas", []):
            n_pdfs = len(cham.get("instrucoes", []))
            status = (
                f"{n_pdfs} PDF(s) de instrucao"
                if n_pdfs
                else cham.get("status", "sem_instrucao")
            )
            print(f"    * {cham['nome']}: {status}")
    return 0


def cmd_consultar(
    out_dir: Path,
    processo_query: str | None,
    chamada_query: str | None,
    somente_destaques: bool,
) -> int:
    cache_file = out_dir / "cache" / "ebap_cache.json"
    data = load_cache(cache_file)
    if not data:
        print("Cache vazio. Execute primeiro: python coletar_ebap.py atualizar")
        return 1

    p_norm = normalize_text(processo_query) if processo_query else None
    c_norm = normalize_text(chamada_query) if chamada_query else None

    found = False
    ordered_processos = sorted(
        data.get("processos", []),
        key=lambda p: (0 if p.get("categoria_id", "ebap") == "ebap" else 1, process_sort_key(p)),
    )

    for proc in ordered_processos:
        if p_norm and p_norm not in normalize_text(proc["nome"]):
            continue
        for cham in proc.get("chamadas", []):
            if c_norm and c_norm not in normalize_text(cham["nome"]):
                continue
            found = True
            print("=" * 72)
            print(f"PROCESSO: {proc['nome']} | CHAMADA: {cham['nome']}")
            print(f"URL: {cham['url']}")
            instrucoes = cham.get("instrucoes", [])
            previsoes = cham.get("previsoes_publicacao", [])
            if previsoes:
                print("PREVISOES DE PUBLICACAO:")
                for prev in previsoes:
                    link_info = f" -> {prev['url']}" if prev.get("url") else " (sem link)"
                    print(f"  - {prev['nome']}: {prev['previsao']}{link_info}")
            if not instrucoes:
                print(f"STATUS: {cham.get('status')} ({cham.get('aviso_pagina') or 'sem PDF'})")
                continue
            for inst in instrucoes:
                print(f"PDF: {inst['titulo_link']} -> {inst['url']}")
                est = inst.get("estruturado") or extract_structured_info(inst.get("texto", ""))
                reg = est.get("registro_online") or {}
                if reg.get("resumo"):
                    print("REGISTRO ONLINE:", reg["resumo"])
                if est.get("agenda"):
                    print("AGENDA:")
                    for it in est["agenda"]:
                        print(f"  - [{it['mes']} | {it['datas']}] {it['atividade']}")
                if est.get("documentos_obrigatorios"):
                    print("DOCUMENTOS OBRIGATORIOS:")
                    for grp in est["documentos_obrigatorios"]:
                        print(f"  [{grp['grupo']}]")
                        for d in grp["itens"]:
                            print(f"    * {d}")
                if est.get("proxima_chamada"):
                    print("PROXIMA CHAMADA:", est["proxima_chamada"])
                if not somente_destaques:
                    print("\n--- TEXTO COMPLETO ---")
                    print(inst.get("texto", ""))
    if not found:
        print("Nenhum registro encontrado para os filtros informados.")
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Coletor e consultor de Instrucoes para Registro EBAP/DRCA (UFMG)."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Pasta de saida dos relatorios e cache (padrao: {DEFAULT_OUT_DIR})",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_upd = sub.add_parser("atualizar", help="Coleta dados ao vivo do site da UFMG e gera relatorios")
    p_upd.add_argument("--processo", type=str, default=None, help="Filtrar por nome do processo")
    p_upd.add_argument("--forcar", action="store_true", help="Rebaixar PDFs ignorando o cache")
    p_upd.add_argument("--log", action="store_true", help="Gravar saida em cache/agendamento.log (modo silencioso)")

    sub.add_parser("listar", help="Lista processos e chamadas no cache local")
    p_reg = sub.add_parser("regenerar", help="Reprocessa o cache local e regenera Markdown e Painel HTML offline")
    p_reg.add_argument(
        "--simular-2a-chamada",
        action="store_true",
        help="Injeta uma 2a Chamada ficticia no CP 4o e 7o ANO apenas para teste visual (sem alterar o cache)",
    )

    p_con = sub.add_parser("consultar", help="Consulta dados no cache local")
    p_con.add_argument("--processo", type=str, default=None, help="Filtro de processo seletivo")
    p_con.add_argument("--chamada", type=str, default=None, help="Filtro de chamada (ex: 1a, 2a)")
    p_con.add_argument("--destaques", action="store_true", help="Mostrar apenas destaques sem texto completo")

    args = parser.parse_args()

    # Garante UTF-8 no stdout no Windows (quando houver console anexado)
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if args.cmd == "atualizar":
        if getattr(args, "log", False):
            log_file = args.out_dir / "cache" / "agendamento.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8") as lf:
                old_out, old_err = sys.stdout, sys.stderr
                sys.stdout = lf
                sys.stderr = lf
                try:
                    print(f"\n=== Execucao agendada: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===")
                    collect_all(args.out_dir, processo_filter=args.processo, force=args.forcar)
                    print("=== Concluido com sucesso ===")
                except Exception as exc:
                    import traceback
                    print(f"=== ERRO: {exc} ===")
                    traceback.print_exc()
                    return 1
                finally:
                    sys.stdout, sys.stderr = old_out, old_err
            return 0
        collect_all(args.out_dir, processo_filter=args.processo, force=args.forcar)
        return 0
    if args.cmd == "listar":
        return cmd_listar(args.out_dir)
    if args.cmd == "regenerar":
        cache_file = args.out_dir / "cache" / "ebap_cache.json"
        data = load_cache(cache_file)
        if not data:
            print("Cache vazio. Execute primeiro: python coletar_ebap.py atualizar")
            return 1
        for proc in data.get("processos", []):
            for cham in proc.get("chamadas", []):
                for inst in cham.get("instrucoes", []):
                    inst["estruturado"] = extract_structured_info(inst.get("texto", ""))
        save_cache(cache_file, data)
        if getattr(args, "simular_2a_chamada", False):
            import copy
            sim_data = copy.deepcopy(data)
            for proc in sim_data.get("processos", []):
                if "4o-e-7o-ano" in proc.get("slug", ""):
                    proc["chamadas"].append(
                        {
                            "nome": "2ª Chamada (SIMULAÇÃO DE TESTE)",
                            "slug": "2a-chamada-simulacao",
                            "url": "https://www.ufmg.br/drca/educacao-basica-ebap/",
                            "status": "disponivel",
                            "previsoes_publicacao": [],
                            "topicos_pagina": [],
                            "aviso_pagina": None,
                            "erro": None,
                            "instrucoes": [
                                {
                                    "titulo_link": "Instrução para Registro – 2ª Chamada (SIMULAÇÃO)",
                                    "url": "https://www.ufmg.br/drca/educacao-basica-ebap/",
                                    "num_paginas": 5,
                                    "estruturado": {
                                        "registro_online": {
                                            "resumo": "do dia 26 de janeiro de 2027 até às 23 horas e 59 minutos (horário oficial de Brasília) do dia 29 de janeiro de 2027",
                                            "inicio": "26 de janeiro de 2027",
                                            "fim": "29 de janeiro de 2027",
                                            "horario_limite": "23 horas e 59 minutos",
                                        },
                                        "agenda": [
                                            {
                                                "mes": "Janeiro",
                                                "datas": "26 a 29",
                                                "atividade": "Registro Acadêmico, via internet, pelos sorteados na 2ª chamada do CP/UFMG 2027 4º e 7º Anos. (DADOS FICTÍCIOS DE TESTE)",
                                            },
                                            {
                                                "mes": "Janeiro",
                                                "datas": "26 a 29",
                                                "atividade": "Procedimento de apresentação, por e-mail, dos documentos do Registro Acadêmico dos sorteados na 2ª Chamada do CP/UFMG 2027 4º e 7º Anos. (DADOS FICTÍCIOS DE TESTE)",
                                            },
                                            {
                                                "mes": "Fevereiro",
                                                "datas": "02",
                                                "atividade": "Entrega do comprovante de registro para os candidatos que tiveram o seu registro acadêmico confirmado. (DADOS FICTÍCIOS DE TESTE)",
                                            },
                                            {
                                                "mes": "Fevereiro",
                                                "datas": "03",
                                                "atividade": "Procedimento de Matrícula dos sorteados na 2ª Chamada do CP/UFMG 2027 4º e 7º Anos. (DADOS FICTÍCIOS DE TESTE)",
                                            },
                                        ],
                                        "documentos_obrigatorios": [],
                                        "proxima_chamada": "A eventual convocação em 3ª chamada será publicada no endereço www.ufmg.br/drca, a partir do dia 05 de fevereiro de 2027. (DADOS FICTÍCIOS DE TESTE)",
                                    },
                                    "texto": "(Texto fictício apenas para simulação visual da 2ª Chamada — será removido após o teste.)",
                                }
                            ],
                        }
                    )
                    break
            generate_markdown_reports(args.out_dir, data)
            generate_html_dashboard(args.out_dir, sim_data)
            print(">>> SIMULACAO ATIVA: 2a Chamada ficticia exibida no CP 4o e 7o ANO (cache real preservado).")
            return 0
        gerar_pdfs_corrigidos(args.out_dir, data)
        generate_markdown_reports(args.out_dir, data)
        generate_html_dashboard(args.out_dir, data)
        return 0
    if args.cmd == "consultar":
        return cmd_consultar(
            args.out_dir,
            processo_query=args.processo,
            chamada_query=args.chamada,
            somente_destaques=args.destaques,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
