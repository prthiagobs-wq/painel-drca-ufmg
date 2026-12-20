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


def fetch_bytes(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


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
        r"^(?:\d{1,2}\s*(?:a|A|à|À|-|–)\s*\d{1,2}(?:/\d{1,2}(?:/\d{2,4})?)?|"
        r"\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{1,2})$"
    )

    items: list[dict[str, str]] = []
    current_month = ""
    current_date = ""
    current_act_lines: list[str] = []

    def flush():
        nonlocal current_act_lines
        if current_date and current_act_lines:
            atividade = clean_display_text(" ".join(current_act_lines))
            # Corrige hifenizacao de quebra de linha (ex: "e- mail" -> "e-mail")
            atividade = re.sub(r"([A-Za-zÀ-ÿ])-\s+([A-Za-zÀ-ÿ])", r"\1-\2", atividade)
            items.append(
                {
                    "mes": current_month or "—",
                    "datas": current_date,
                    "atividade": atividade,
                }
            )
        current_act_lines = []

    for raw_line in sub.splitlines():
        line = clean_display_text(raw_line)
        if not line:
            continue
        if re.match(r"^m[êe]s\s+datas\s+atividade$", line, flags=re.IGNORECASE):
            continue
        if line.upper() in meses:
            flush()
            current_month = line.capitalize()
            continue
        if date_line_re.match(line):
            flush()
            current_date = line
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

    def flush_item():
        nonlocal item_atual
        if item_atual:
            txt = clean_display_text(" ".join(item_atual))
            txt = re.sub(r"([A-Za-zÀ-ÿ])-\s+([A-Za-zÀ-ÿ])", r"\1-\2", txt)
            if txt:
                grupo_atual["itens"].append(txt)
            item_atual = []

    def start_group(nome: str):
        nonlocal grupo_atual
        flush_item()
        if grupo_atual["itens"]:
            grupos.append(grupo_atual)
        grupo_atual = {"grupo": nome, "itens": []}

    for raw_line in sub.splitlines():
        line = clean_display_text(raw_line)
        if not line:
            continue

        if re.match(r"^documenta[çc][ãa]o\s+espec[íi]fica", line, flags=re.IGNORECASE):
            continue
        if re.match(r"^5\.1\s*[-–]?\s*DOCUMENTA[ÇC][ÃA]O\b", line, flags=re.IGNORECASE):
            continue
        if re.match(r"^[►▶>]\s*", line) or re.match(r"^para\s+os\s+candidatos\s+", line, flags=re.IGNORECASE):
            titulo = re.sub(r"^[►▶>\s]+", "", line).rstrip(":")
            start_group(titulo)
            continue

        # Novo item: letra "a) ", numerado "5.1.1 - ", ou bullet " ", "• ", "- "
        m_letter = re.match(r"^([a-z])\)\s+(.+)$", line)
        m_num = re.match(r"^(\d+\.\d+\.\d+)\s*[-–]\s*(.+)$", line)
        m_bullet = re.match(r"^[•●▪\-–]\s+(.+)$", line)
        if m_letter:
            flush_item()
            item_atual.append(m_letter.group(2))
        elif m_num:
            flush_item()
            item_atual.append(f"{m_num.group(1)} - {m_num.group(2)}")
        elif m_bullet:
            flush_item()
            item_atual.append(m_bullet.group(1))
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
            print(f"[ERRO ao acessar {src_url}] {exc}")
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
    generate_markdown_reports(out_dir, result)
    generate_html_dashboard(out_dir, result)
    return result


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
    return (rank, normalize_text(proc.get("nome", "")))


def generate_markdown_reports(out_dir: Path, data: dict[str, Any]) -> None:
    """
    Gera relatorios separados para EBAP e Graduacao:
    - RESUMO_EBAP.md e processos/ebap/*.md
    - RESUMO_GRADUACAO.md e processos/graduacao/*.md
    - RESUMO_GERAL.md (com duas secoes/tabelas separadas)
    """
    atualizado_em = data.get("atualizado_em", "")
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

    # Botoes de filtro separados em duas linhas (Educacao Basica e Graduacao), sem botao "Todos os Processos" repetido
    ebap_pills = []
    grad_pills = []
    for proc in processos:
        cat_id = proc.get("categoria_id", "ebap")
        btn_html = f'<button class="pill" data-filter="{esc(proc["slug"])}" data-cat="{esc(cat_id)}">{esc(proc["nome"])}</button>'
        if cat_id == "ebap":
            ebap_pills.append(btn_html)
        else:
            grad_pills.append(btn_html)

    cards_by_cat: dict[str, list[str]] = {"ebap": [], "graduacao": []}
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
        proc_statuses: set[str] = set()

        for cham in chamadas:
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
                        if has_mes:
                            thead = "<tr><th>Mês</th><th>Datas</th><th>Atividade</th></tr>"
                            row_items = []
                            for it in agenda:
                                m_num = MONTHS_PT.get(normalize_text(it.get("mes", "")))
                                row_dt = parse_last_date_in_str(it["datas"], default_year=ref_year_ag, default_month=m_num)
                                r_cls = ' class="row-expired"' if (row_dt and row_dt < today) else ""
                                r_attr = f' data-deadline="{row_dt.isoformat()}"' if row_dt else ""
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
                                row_dt = parse_last_date_in_str(it["datas"])
                                r_cls = ' class="row-expired"' if (row_dt and row_dt < today) else ""
                                r_attr = f' data-deadline="{row_dt.isoformat()}"' if row_dt else ""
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
                          <div class="action-links">
                            <a class="btn-link" href="{esc(inst['url'])}" target="_blank">📄 Abrir PDF: {esc(inst['titulo_link'])} ({inst.get('num_paginas', '?')} pág.)</a>
                            <a class="btn-link btn-secondary" href="{esc(curl)}" target="_blank">🌐 Página da Chamada</a>
                          </div>
                          <details class="full-text-details">
                            <summary>Ver texto integral do PDF ({esc(inst['titulo_link'])})</summary>
                            <pre class="full-text-pre">{texto_integral}</pre>
                          </details>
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
                      <div class="action-links">
                        <a class="btn-link btn-secondary" href="{esc(curl)}" target="_blank">🌐 Abrir Página</a>
                      </div>
                    </div>
                    """
                )

            chamada_blocks_html.append(
                f"""
                <div class="{c_block_cls}" data-substatus="{esc(c_status)}" data-chamada-name="{esc(cname)}"{deadline_attr}{deadline_br_attr}{aviso_attr}>
                  <div class="subcard-header">
                    <h4>{esc(cname)} <span class="subcard-proc-name">&mdash; {esc(pname)}</span></h4>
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

        statuses_attr = " ".join(sorted(proc_statuses))
        docs_top_html = render_docs_box(fixed_docs)

        cards_by_cat.setdefault(cat_id, []).append(
            f"""
            <article class="chamada-card{proc_card_cls}" data-cat="{esc(cat_id)}" data-processo="{esc(pslug)}" data-proc-name="{esc(pname)}" data-statuses="{esc(statuses_attr)}">
              <div class="chamada-header">
                <div>
                  <div class="eyebrow-row">{cat_tag}<span class="proc-eyebrow">{esc(cat_nome)}</span></div>
                  <h3>{esc(pname)}</h3>
                </div>
                {proc_badge}
              </div>
              <div class="chamada-body">
                {docs_top_html}
                <div class="chamadas-list">
                  {"".join(chamada_blocks_html)}
                </div>
              </div>
            </article>
            """
        )

    ebap_count = sum(1 for p in processos if p.get("categoria_id", "ebap") == "ebap")
    grad_count = sum(1 for p in processos if p.get("categoria_id") == "graduacao")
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

    html_doc = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Painel DRCA / UFMG — EBAP & Graduação</title>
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
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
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
      width: 100%;
      background: linear-gradient(90deg, #09090d 0%, #0d0d12 34%, #7a0f3b 72%, #e11d68 100%);
      color: #ffffff;
      border: 3px solid #ff2470;
      border-radius: 14px;
      padding: 0;
      display: flex;
      align-items: stretch;
      position: relative;
      overflow: hidden;
      min-height: 112px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
      transition: background 0.3s ease, border-color 0.3s ease;
    }}
    .cal-ticker.theme-today {{
      background: linear-gradient(90deg, #09090d 0%, #0d0d12 34%, #8a3806 72%, #f59e0b 100%);
      border-color: #ff6200;
    }}
    .cal-weekday-block {{
      flex: 0 0 112px;
      background: #ff1e6b;
      color: #ffffff;
      display: flex;
      flex-direction: column;
      justify-content: center;
      align-items: center;
      text-align: center;
      padding: 12px 10px;
      border-right: 3px solid #09090d;
      transition: background 0.3s ease;
    }}
    .cal-ticker.theme-today .cal-weekday-block {{
      background: #ff5e00;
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
      background: #ff2470;
    }}
    .cal-ticker.theme-today .cal-progress-bar {{
      background: #fbbf24;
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
    .stats-bar {{
      max-width: 1180px;
      margin: 20px auto 0;
      padding: 0 20px;
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 12px;
    }}
    .stat-card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px 16px;
    }}
    .stat-num {{
      font-size: 1.6rem;
      font-weight: 700;
      color: var(--navy);
      line-height: 1.1;
    }}
    .stat-label {{
      font-size: 0.82rem;
      color: var(--muted);
      margin-top: 4px;
    }}
    .selected-proc-banner {{
      max-width: 1180px;
      margin: 12px auto 0;
      padding: 0 20px;
      display: none;
    }}
    .selected-proc-inner {{
      background: linear-gradient(135deg, #ffffff 0%, #f0fdf4 100%);
      border: 2px solid #16a34a;
      border-radius: 12px;
      padding: 14px 18px;
      display: grid;
      grid-template-columns: 2fr 1fr 1.3fr 1.2fr;
      gap: 14px;
      align-items: center;
      box-shadow: 0 2px 8px rgba(22, 163, 74, 0.1);
    }}
    @media (max-width: 820px) {{
      .selected-proc-inner {{
        grid-template-columns: 1fr 1fr;
      }}
    }}
    .sp-label {{
      font-size: 0.74rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
      margin-bottom: 3px;
    }}
    .sp-value {{
      font-size: 1rem;
      font-weight: 700;
      color: var(--navy);
    }}
    .sp-value-green {{
      color: #15803d;
    }}
    .sp-value-red {{
      color: #b91c1c;
    }}
    .sp-sub {{
      font-size: 0.78rem;
      color: var(--muted);
      margin-top: 2px;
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
      background: rgba(244, 246, 250, 0.97);
      backdrop-filter: blur(8px);
      border-bottom: 1px solid var(--border);
      box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
      padding: 10px 20px;
      margin-top: 14px;
    }}
    .sticky-search-inner {{
      max-width: 1140px;
      margin: 0 auto;
      display: flex;
      gap: 8px;
      align-items: center;
    }}
    .search-btn {{
      padding: 11px 18px;
      border-radius: 10px;
      border: none;
      background: var(--navy);
      color: #fff;
      font-size: 0.9rem;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
    }}
    .search-btn:hover {{ background: var(--navy-light); }}
    .search-clear-btn {{
      padding: 11px 14px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--muted);
      font-size: 0.88rem;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
      display: none;
    }}
    .search-clear-btn:hover {{ color: var(--navy); border-color: var(--navy-light); }}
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
      align-items: center;
      gap: 10px;
    }}
    .cat-tabs, .status-tabs {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }}
    .cat-tab {{
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--navy);
      padding: 9px 16px;
      border-radius: 10px;
      font-size: 0.9rem;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.15s;
    }}
    .cat-tab.active {{
      background: var(--navy);
      border-color: var(--navy);
      color: #fff;
    }}
    .status-tab {{
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--muted);
      padding: 6px 12px;
      border-radius: 8px;
      font-size: 0.82rem;
      font-weight: 600;
      cursor: pointer;
    }}
    .status-tab.active {{
      background: #e2e8f0;
      color: var(--text);
      border-color: #cbd5e1;
    }}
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
    .cat-pills-rows {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .cat-pills-row {{
      display: flex;
      align-items: flex-start;
      gap: 10px;
      padding: 10px 12px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
    }}
    .master-cat-btn {{
      flex: 0 0 180px;
      border: 1.5px solid var(--navy);
      background: #eef2f7;
      color: var(--navy);
      padding: 8px 12px;
      border-radius: 8px;
      font-size: 0.85rem;
      font-weight: 700;
      cursor: pointer;
      text-align: left;
      transition: all 0.15s;
      white-space: nowrap;
    }}
    .master-cat-btn:hover {{
      background: #dbeafe;
    }}
    .master-cat-btn.active-green {{
      background: #16a34a;
      border-color: #15803d;
      color: #ffffff;
      box-shadow: 0 2px 6px rgba(22, 163, 74, 0.25);
    }}
    .pills {{
      flex: 1;
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      align-items: center;
    }}
    .pill {{
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--text);
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 0.82rem;
      font-weight: 500;
      cursor: pointer;
      transition: all 0.15s;
    }}
    .pill:hover {{ border-color: var(--navy-light); color: var(--navy); }}
    .pill.active {{
      background: var(--navy);
      border-color: var(--navy);
      color: #fff;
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
      font-weight: 600;
      color: #0f172a;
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
      padding-top: 12px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .action-links {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
    }}
    .btn-link {{
      display: inline-block;
      padding: 7px 14px;
      border-radius: 8px;
      background: var(--navy);
      color: #fff;
      text-decoration: none;
      font-size: 0.84rem;
      font-weight: 600;
    }}
    .btn-link:hover {{ background: var(--navy-light); }}
    .btn-secondary {{
      background: #eef2f7;
      color: var(--navy);
    }}
    .btn-secondary:hover {{ background: #e2e8f0; }}
    .full-text-details summary {{
      cursor: pointer;
      font-size: 0.85rem;
      font-weight: 600;
      color: var(--muted);
      user-select: none;
    }}
    .full-text-details summary:hover {{ color: var(--navy); }}
    .full-text-pre {{
      margin-top: 10px;
      padding: 14px;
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
  <header>
    <div class="header-inner">
      <div class="cal-ticker" id="calTicker" style="display:none;" aria-live="polite">
        <div class="cal-weekday-block">
          <div class="cal-weekday-abbr" id="calWeekday">---</div>
          <span class="cal-day-tag" id="calDayTag">PRÓXIMO</span>
        </div>
        <div class="cal-day-num-block">
          <div class="cal-date-num" id="calDateNum">--</div>
          <div class="cal-month-sub" id="calMonthSub">---</div>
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
      <p class="header-meta-footer">
        Última atualização: {esc(atualizado_em)} &bull;
        <a href="https://www.ufmg.br/drca/educacao-basica-ebap/" target="_blank">EBAP</a> &bull;
        <a href="https://www.ufmg.br/drca/graduacao/" target="_blank">Graduação</a>
      </p>
    </div>
  </header>

  <section class="stats-bar">
    <div class="stat-card"><div class="stat-num" id="statProcs">{total_proc}</div><div class="stat-label" id="statProcsLabel">Processos Exibidos</div></div>
    <div class="stat-card"><div class="stat-num" id="statChamadas">{total_disp + total_encerrado + total_prev}</div><div class="stat-label">Chamadas</div></div>
    <div class="stat-card"><div class="stat-num" id="statVigentes" style="color:#15803d;">{total_disp}</div><div class="stat-label">Vigentes</div></div>
    <div class="stat-card"><div class="stat-num" id="statEncerrados" style="color:#b91c1c;">{total_encerrado}</div><div class="stat-label">Prazo Encerrado</div></div>
    <div class="stat-card"><div class="stat-num" id="statPrevisao" style="color:#b45309;">{total_prev}</div><div class="stat-label">Com Previsão</div></div>
    <div class="stat-card"><div class="stat-num" id="statNaoPub" style="color:#475569;">{total_nao_pub}</div><div class="stat-label">Não Publicados</div></div>
  </section>

  <section class="selected-proc-banner" id="selectedProcBanner">
    <div class="selected-proc-inner">
      <div>
        <div class="sp-label">Processo Seletivo Selecionado</div>
        <div class="sp-value" id="spNome">—</div>
      </div>
      <div>
        <div class="sp-label">Quantidade de Chamadas</div>
        <div class="sp-value" id="spQtd">—</div>
        <div class="sp-sub" id="spBreakdown"></div>
      </div>
      <div>
        <div class="sp-label">Chamada Vigente</div>
        <div class="sp-value sp-value-green" id="spVigente">—</div>
      </div>
      <div>
        <div class="sp-label">Data Final (Registro Acadêmico)</div>
        <div class="sp-value sp-value-green" id="spDataFinal">—</div>
      </div>
    </div>
  </section>

  <div class="sticky-search-bar">
    <div class="sticky-search-inner">
      <input id="searchInput" class="search-input" type="search" placeholder="🔍 Buscar processo ou chamada (ex.: centro pedagogico 2 chamada, 1 chamada, pec-g, transferencia)..." />
      <button id="searchBtn" class="search-btn" type="button">Buscar</button>
      <button id="clearSearchBtn" class="search-clear-btn" type="button">Limpar</button>
    </div>
  </div>

  <section class="controls">
    <div class="top-filter-row">
      <div class="cat-tabs" id="catTabs">
        <button class="cat-tab active" data-cat="all">Todos</button>
        <button class="cat-tab" data-cat="ebap">🏫 Educação Básica (EBAP)</button>
        <button class="cat-tab" data-cat="graduacao">🎓 Graduação</button>
      </div>
      <div class="status-tabs" id="statusTabs">
        <button class="status-tab active" data-status="all">Todos os status</button>
        <button class="status-tab" data-status="disponivel">Vigentes</button>
        <button class="status-tab" data-status="encerrado">Prazo encerrado</button>
        <button class="status-tab" data-status="previsao">Com previsão</button>
        <button class="status-tab" data-status="nao_publicado">Não publicados</button>
      </div>
    </div>
    <div class="cat-pills-rows" id="filterPills">
      <div class="cat-pills-row" data-row-cat="ebap">
        <button class="master-cat-btn" data-master-cat="ebap" type="button">🏫 Educação Básica</button>
        <div class="pills">{"".join(ebap_pills)}</div>
      </div>
      <div class="cat-pills-row" data-row-cat="graduacao">
        <button class="master-cat-btn" data-master-cat="graduacao" type="button">🎓 Graduação</button>
        <div class="pills">{"".join(grad_pills)}</div>
      </div>
    </div>
  </section>

  <main id="cardsContainer">
    {sections_html}
    <div id="emptyState" class="empty-state">Nenhum processo ou chamada encontrada para o filtro/busca atual.</div>
  </main>

  <script>
    const catTabs = document.querySelectorAll('.cat-tab');
    const statusTabs = document.querySelectorAll('.status-tab');
    const masterCatBtns = document.querySelectorAll('.master-cat-btn');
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
    const spNome = document.getElementById('spNome');
    const spQtd = document.getElementById('spQtd');
    const spBreakdown = document.getElementById('spBreakdown');
    const spVigente = document.getElementById('spVigente');
    const spDataFinal = document.getElementById('spDataFinal');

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
      clearSearchBtn.style.display = (searchInput.value.trim() || submittedQuery) ? 'inline-block' : 'none';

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
        const hasVisibleCard = Array.from(sec.querySelectorAll('.chamada-card')).some(c => c.style.display !== 'none');
        sec.style.display = hasVisibleCard ? '' : 'none';
      }});
      emptyState.style.display = visible === 0 ? 'block' : 'none';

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
        const visibleSubs = Array.from(card.querySelectorAll('.chamada-subcard')).filter(sc => sc.style.display !== 'none');
        visibleSubs.forEach(sc => {{
          cChamadas++;
          const st = sc.dataset.substatus;
          if (st === 'disponivel') cVigentes++;
          else if (st === 'encerrado') cEncerrados++;
          else if (st === 'previsao') cPrevisao++;
        }});
      }});

      statProcs.textContent = visibleCards.length;
      statChamadas.textContent = cChamadas;
      statVigentes.textContent = cVigentes;
      statEncerrados.textContent = cEncerrados;
      statPrevisao.textContent = cPrevisao;
      statNaoPub.textContent = cNaoPub;

      // Quando 1 processo especifico esta visivel (selecionado nos botoes ou unico resultado da busca), mostra o banner resumo dele
      if (visibleCards.length === 1) {{
        const card = visibleCards[0];
        const procName = card.dataset.procName || card.querySelector('.chamada-header h3')?.textContent || '—';
        spNome.textContent = procName;

        if (card.dataset.status === 'nao_publicado') {{
          spQtd.textContent = '0';
          spBreakdown.textContent = 'Ainda não publicado';
          spVigente.textContent = 'Nenhuma';
          spVigente.className = 'sp-value';
          spDataFinal.textContent = 'Sem previsão';
          spDataFinal.className = 'sp-value';
        }} else {{
          // Considera todas as chamadas do processo selecionado para o resumo completo dele
          const allSubs = Array.from(card.querySelectorAll('.chamada-subcard'));
          const vigSubs = allSubs.filter(s => s.dataset.substatus === 'disponivel');
          const encSubs = allSubs.filter(s => s.dataset.substatus === 'encerrado');
          const prevSubs = allSubs.filter(s => s.dataset.substatus === 'previsao');

          spQtd.textContent = allSubs.length;
          const parts = [];
          if (vigSubs.length) parts.push(vigSubs.length + (vigSubs.length === 1 ? ' vigente' : ' vigentes'));
          if (encSubs.length) parts.push(encSubs.length + (encSubs.length === 1 ? ' encerrada' : ' encerradas'));
          if (prevSubs.length) parts.push(prevSubs.length + ' com previsão');
          spBreakdown.textContent = parts.join(' • ');

          if (vigSubs.length > 0) {{
            const atual = vigSubs[vigSubs.length - 1];
            spVigente.textContent = atual.dataset.chamadaName || 'Vigente';
            spVigente.className = 'sp-value sp-value-green';
            spDataFinal.textContent = atual.dataset.deadlineBr || 'Sem data final definida';
            spDataFinal.className = 'sp-value sp-value-green';
          }} else if (prevSubs.length > 0) {{
            const pSub = prevSubs[0];
            spVigente.textContent = 'Aguardando (' + (pSub.dataset.chamadaName || 'Chamada') + ')';
            spVigente.className = 'sp-value';
            spDataFinal.textContent = pSub.dataset.aviso || 'Com previsão';
            spDataFinal.className = 'sp-value';
          }} else {{
            spVigente.textContent = 'Nenhuma vigente';
            spVigente.className = 'sp-value sp-value-red';
            const lastEnc = encSubs[encSubs.length - 1];
            spDataFinal.textContent = lastEnc?.dataset.deadlineBr ? ('Encerrada em ' + lastEnc.dataset.deadlineBr) : 'Encerrada';
            spDataFinal.className = 'sp-value sp-value-red';
          }}
        }}
        spBanner.style.display = 'block';
      }} else {{
        spBanner.style.display = 'none';
      }}
    }}

    searchInput.addEventListener('input', () => {{
      clearSearchBtn.style.display = (searchInput.value.trim() || submittedQuery) ? 'inline-block' : 'none';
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
        submittedQuery = '';
        catTabs.forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        activeCat = btn.dataset.cat;
        activeProc = 'all';
        pills.forEach(p => p.classList.remove('active'));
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

    pills.forEach(btn => {{
      btn.addEventListener('click', () => {{
        submittedQuery = '';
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
      }});
    }});

    // Reavalia prazos no cliente usando a data atual do computador (subcards + linhas + caixas)
    (function highlightExpiredToday() {{
      const now = new Date();
      const todayIso = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
      document.querySelectorAll('tr[data-deadline]').forEach(tr => {{
        if (tr.dataset.deadline < todayIso) tr.classList.add('row-expired');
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

      // Seleciona o dia atual (se tiver informacao) + os proximos 3 dias com informacao (pulando dias sem evento)
      function selectWindowDays(allDays, refIso) {{
        const isTodayEntry = (d) => d.data === refIso || (d.data_fim && d.data <= refIso && refIso <= d.data_fim);
        const todayEntries = allDays.filter(isTodayEntry);
        const futureEntries = allDays.filter(d => d.data > refIso && !isTodayEntry(d));
        const selected = [];
        todayEntries.forEach(d => selected.push({{ ...d, _isToday: true }}));
        // Pega os proximos 3 dias distintos com informacao
        const seenFutureDates = new Set();
        for (const d of futureEntries) {{
          if (!seenFutureDates.has(d.data) && seenFutureDates.size >= 3) break;
          seenFutureDates.add(d.data);
          selected.push({{ ...d, _isToday: false }});
        }}
        if (selected.length === 0) {{
          const last = allDays[allDays.length - 1];
          selected.push({{ ...last, _isToday: false }});
        }}
        return selected;
      }}

      const windowDays = selectWindowDays(dias, todayIso);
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

      function renderCurrent(animateText = true) {{
        const curDay = windowDays[dayIdx];
        const totalItems = curDay.itens.length;

        // A data permanece estatica enquanto rodam os itens do mesmo dia
        ticker.classList.toggle('theme-today', Boolean(curDay._isToday));
        dayTagEl.textContent = curDay._isToday ? 'HOJE' : 'PRÓXIMO';
        const dStr = shortDayNum(curDay);
        dateNumEl.textContent = dStr;
        dateNumEl.style.fontSize = dStr.length > 2 ? '1.75rem' : '2.5rem';
        if (monthSubEl) monthSubEl.textContent = curDay.mes_label || (curDay.data || '').slice(0, 7);
        const wAbbr = abbrWeekday(curDay.dia_semana);
        weekdayEl.textContent = wAbbr;
        weekdayEl.style.fontSize = wAbbr.length > 3 ? '1.15rem' : '1.75rem';

        const dayLabel = windowDays.length > 1 ? ('Dia ' + (dayIdx + 1) + '/' + windowDays.length + ' • ') : '';
        counterEl.textContent = dayLabel + 'Info ' + (itemIdx + 1) + '/' + totalItems;

        if (animateText) {{
          eventTextEl.style.opacity = '0.2';
          setTimeout(() => {{
            eventTextEl.textContent = curDay.itens[itemIdx];
            eventTextEl.style.opacity = '1';
          }}, 150);
        }} else {{
          eventTextEl.textContent = curDay.itens[itemIdx];
        }}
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
