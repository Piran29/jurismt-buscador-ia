"""Sincronização incremental de PDFs de fontes oficiais explicitamente catalogadas.

Não descobre automaticamente novas edições ou acessa endpoints internos dos tribunais.
Executa sob demanda ou pelo Agendador de Tarefas do Windows.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import requests

from engine import DB_PATH, ROOT, connect, import_pdf, index_missing_segments, source_link_allowed

CATALOG = ROOT / "sources" / "official_catalog.json"
USER_AGENT = "JurisMT/1.3 (sincronizacao controlada de publicacoes oficiais)"
MAX_BYTES = 55 * 1024 * 1024


def load_catalog(path: Path = CATALOG) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    entries = payload["sources"]
    identifiers = set()
    for source in entries:
        if not isinstance(source, dict) or not {"id", "url", "tribunal", "edition"} <= source.keys():
            raise ValueError("Fonte incompleta no catálogo.")
        identifier = source["id"]
        if not isinstance(identifier, str) or not identifier or identifier in identifiers:
            raise ValueError("ID duplicado ou inválido no catálogo.")
        identifiers.add(identifier)
        if source["tribunal"] != "TJMT" or not source_link_allowed(source["url"], "TJMT"):
            raise ValueError("A sincronização automática aceita somente PDFs catalogados do TJMT.")
        parsed = urlparse(source["url"])
        if parsed.hostname != "cms-midia.tjmt.jus.br" or not parsed.path.lower().endswith(".pdf"):
            raise ValueError("Fonte fora do repositório oficial de PDFs do TJMT.")
        if parsed.query or parsed.fragment or parsed.port not in (None, 443):
            raise ValueError("URL da fonte deve ser direta e sem parâmetros.")
    return entries


def ensure_sync_log(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS sync_sources (
        source_id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        sha256 TEXT,
        status TEXT NOT NULL,
        checked_at TEXT NOT NULL,
        inserted INTEGER NOT NULL DEFAULT 0,
        duplicates INTEGER NOT NULL DEFAULT 0,
        message TEXT NOT NULL DEFAULT ''
    )""")
    conn.commit()


def robots_permits(session: requests.Session, url: str) -> bool:
    """Falha fechada quando robots.txt é inacessível ou indisponível."""
    parsed = urlparse(url)
    robots_url = f"https://{parsed.hostname}/robots.txt"
    response = session.get(robots_url, timeout=(8, 15), allow_redirects=False,
                           headers={"User-Agent": USER_AGENT}, stream=True)
    try:
        if response.status_code == 404:  # sem robots.txt publicado
            return True
        if response.status_code != 200:
            raise ValueError(f"robots.txt não pôde ser verificado (HTTP {response.status_code})")
        if int(response.headers.get("Content-Length", "0") or 0) > 256 * 1024:
            raise ValueError("robots.txt ultrapassa o limite de tamanho")
        data = response.raw.read(256 * 1024 + 1, decode_content=True)
        if len(data) > 256 * 1024:
            raise ValueError("robots.txt ultrapassa o limite de tamanho")
        parser = RobotFileParser()
        parser.parse(data.decode("utf-8", "replace").splitlines())
        return parser.can_fetch(USER_AGENT, url)
    finally:
        response.close()


def download_pdf(session: requests.Session, url: str) -> bytes:
    """Baixa somente URL oficial catalogada, sem redirecionamentos e com limite de bytes."""
    if not source_link_allowed(url, "TJMT") or urlparse(url).hostname != "cms-midia.tjmt.jus.br":
        raise ValueError("Fonte não está no domínio oficial de PDFs autorizado.")
    if not robots_permits(session, url):
        raise PermissionError("robots.txt restringe o acesso automatizado ao PDF.")
    response = session.get(url, timeout=(10, 90), allow_redirects=False,
                           stream=True, headers={"User-Agent": USER_AGENT, "Accept": "application/pdf"})
    try:
        if response.status_code != 200:
            raise ValueError(f"Download indisponível (HTTP {response.status_code})")
        if int(response.headers.get("Content-Length", "0") or 0) > MAX_BYTES:
            raise ValueError("O arquivo excede 55 MB.")
        output = bytearray()
        for part in response.iter_content(64 * 1024):
            output.extend(part)
            if len(output) > MAX_BYTES:
                raise ValueError("O arquivo excede 55 MB.")
        if not output.startswith(b"%PDF-"):
            raise ValueError("A resposta oficial não contém um PDF válido.")
        return bytes(output)
    finally:
        response.close()


def sync_catalog(conn: sqlite3.Connection, sources: list[dict] | None = None,
                 session: requests.Session | None = None, dry_run: bool = False) -> list[dict]:
    """Idempotente: não reimporta a mesma versão de um PDF já concluído."""
    if sources is None:
        sources = load_catalog()
    ensure_sync_log(conn)
    owns_session = session is None
    if owns_session:
        session = requests.Session()
        session.trust_env = False
    results = []
    try:
        for source in sources:
            sid, url, edition = source["id"], source["url"], source["edition"]
            entry = {"id": sid, "status": "error", "inserted": 0, "duplicates": 0, "message": ""}
            previous = conn.execute("SELECT * FROM sync_sources WHERE source_id=?", (sid,)).fetchone()
            try:
                if previous and previous["status"] in ("imported", "unchanged") and previous["url"] == url:
                    entry.update(status="unchanged", message="Documento já importado; use uma nova fonte/ID para nova versão.")
                    results.append(entry)
                    continue
                if dry_run:
                    entry.update(status="preview", message="URL catalogada; nenhum acesso à rede efetuado.")
                    results.append(entry)
                    continue
                pdf = download_pdf(session, url)
                file_hash = hashlib.sha256(pdf).hexdigest()
                if previous and previous["sha256"] == file_hash and previous["status"] == "imported":
                    entry.update(status="unchanged", message="PDF já importado.")
                else:
                    totals = import_pdf(conn, pdf, edition, url)
                    if totals["found"] == 0:
                        raise ValueError("Nenhuma ementa válida extraída; confira o formato oficial.")
                    entry.update(status="imported", inserted=totals["inserted"],
                                 duplicates=totals["duplicates"],
                                 message=f"{totals['found']} ementas reconhecidas.")
                conn.execute("""INSERT INTO sync_sources
                    (source_id,url,sha256,status,checked_at,inserted,duplicates,message)
                    VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(source_id) DO UPDATE SET url=excluded.url,sha256=excluded.sha256,
                    status=excluded.status,checked_at=excluded.checked_at,inserted=excluded.inserted,
                    duplicates=excluded.duplicates,message=excluded.message""",
                    (sid, url, file_hash, entry["status"], datetime.now(timezone.utc).isoformat(),
                     entry["inserted"], entry["duplicates"], entry["message"]))
                conn.commit()
            except (requests.RequestException, ValueError, PermissionError, OSError, sqlite3.Error) as exc:
                entry["message"] = str(exc)[:500]
                # A falha permanece visível para nova tentativa no próximo agendamento.
                conn.execute("""INSERT INTO sync_sources
                    (source_id,url,status,checked_at,message)
                    VALUES (?,?,?,?,?)
                    ON CONFLICT(source_id) DO UPDATE SET status='error',
                    url=excluded.url,checked_at=excluded.checked_at,message=excluded.message""",
                    (sid, url, "error", datetime.now(timezone.utc).isoformat(), entry["message"]))
                conn.commit()
            results.append(entry)
    finally:
        if owns_session:
            session.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Sincronização incremental JurisMT — TJMT")
    parser.add_argument("--dry-run", action="store_true", help="Validar catálogo sem acessar a rede")
    parser.add_argument("--index", action="store_true", help="Indexar novos trechos com IA local")
    args = parser.parse_args()
    conn = connect(DB_PATH)
    try:
        report = sync_catalog(conn, dry_run=args.dry_run)
        for result in report:
            print(f"{result['id']}: {result['status']} | novos={result['inserted']} "
                  f"duplicados={result['duplicates']} | {result['message']}")
        if args.index and not args.dry_run and any(r["status"] == "imported" for r in report):
            from sentence_transformers import SentenceTransformer
            from engine import MODEL_NAME
            model = SentenceTransformer(MODEL_NAME, device="cpu")
            print(f"Trechos indexados: {index_missing_segments(conn, model)}")
        return 1 if any(r["status"] == "error" for r in report) else 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
