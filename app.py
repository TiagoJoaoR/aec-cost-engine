import argparse
import contextlib
import json
import logging
import math
import re
import secrets
import socket
import sqlite3
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from db import AREAS, DB_PATH, get_connection, get_precos_locais_audit, init_db, recalcular_artigo

WAYBACK_INDEX_PATH = Path(__file__).parent / "orcamentos_eu_arquivo" / "wayback_index.json"
INTERNO_DB_PATH = Path(__file__).parent / "dados_internos" / "03_gold" / "interno.db"
MAX_POST_BODY_BYTES = 65536
logger = logging.getLogger("gerador_precos.app")


def query_interno_resumo(interno_db_path: Path) -> dict:
    if not interno_db_path.exists():
        return {"available": False}
    uri = f"file:{interno_db_path.as_posix()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()
            }
            n_cl = conn.execute("SELECT COUNT(*) FROM compras_linhas").fetchone()[0] if "compras_linhas" in tables else 0
            n_forn = conn.execute("SELECT COUNT(*) FROM fornecedores").fetchone()[0] if "fornecedores" in tables else 0
            n_obras = conn.execute("SELECT COUNT(*) FROM obras WHERE tipo_obra = 'obra'").fetchone()[0] if "obras" in tables else 0
            tot_phc = (
                conn.execute("SELECT COALESCE(ROUND(SUM(total_liquido_efetivo), 2), 0) FROM compras_linhas").fetchone()[0]
                if "compras_linhas" in tables
                else 0.0
            )
            n_pdf = conn.execute("SELECT COUNT(*) FROM faturas_pdf").fetchone()[0] if "faturas_pdf" in tables else 0
            n_pdf_lidas = (
                conn.execute("SELECT COUNT(*) FROM faturas_pdf WHERE total_liquido_efetivo_eur IS NOT NULL").fetchone()[0]
                if "faturas_pdf" in tables
                else 0
            )
            n_pdf_linhas = (
                conn.execute("SELECT COUNT(*) FROM faturas_pdf_linhas").fetchone()[0]
                if "faturas_pdf_linhas" in tables
                else 0
            )
            tot_pdf = (
                conn.execute("SELECT COALESCE(ROUND(SUM(total_liquido_efetivo_eur), 2), 0) FROM faturas_pdf WHERE COALESCE(estado_at,'N') != 'A'").fetchone()[0]
                if "faturas_pdf" in tables
                else 0.0
            )

            racios = (
                [dict(r) for r in conn.execute("SELECT * FROM v_racio_indiretos_vs_faturacao").fetchall()]
                if "v_racio_indiretos_vs_faturacao" in tables
                else []
            )
            rubricas = (
                [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT rubrica_custo,
                               COUNT(*) AS num_faturas,
                               SUM(CASE WHEN total_liquido_efetivo_eur IS NOT NULL THEN 1 ELSE 0 END) AS com_valor,
                               ROUND(SUM(COALESCE(total_liquido_efetivo_eur, 0)), 2) AS total_liquido_eur
                        FROM faturas_pdf
                        WHERE tipo_custo_macro = 'custo_indireto' AND COALESCE(estado_at, 'N') != 'A'
                        GROUP BY rubrica_custo
                        ORDER BY total_liquido_eur DESC
                        """
                    ).fetchall()
                ]
                if "faturas_pdf" in tables
                else []
            )

            sum_ind = sum(r["custos_indiretos_eur"] for r in racios if (r.get("faturacao_liquida_eur") or 0) > 0)
            sum_fat = sum(r["faturacao_liquida_eur"] for r in racios if (r.get("faturacao_liquida_eur") or 0) > 0)
            pct_sugerido = round(100.0 * sum_ind / sum_fat, 2) if sum_fat > 0 else None

            return {
                "available": True,
                "kpis": {
                    "phc_linhas": n_cl,
                    "fornecedores": n_forn,
                    "obras_reais": n_obras,
                    "total_phc_eur": tot_phc,
                    "pdfs_total": n_pdf,
                    "pdfs_com_valor": n_pdf_lidas,
                    "pdfs_linhas": n_pdf_linhas,
                    "total_pdfs_eur": tot_pdf,
                    "pct_indiretos_sugerido": pct_sugerido,
                },
                "racio_indiretos": racios,
                "rubricas_indiretos": rubricas,
            }
    except sqlite3.Error as exc:
        logger.warning("Erro ao consultar resumo de interno.db: %s", exc)
        return {"available": False, "error": "Falha ao ler base interna"}


def query_melhor_fornecedor(interno_db_path: Path, q: str, limit: int = 60) -> list[dict]:
    if not interno_db_path.exists():
        return []
    limit = max(1, min(limit, 200))
    tokens = [t.strip().lower() for t in re.split(r"\s+", (q or "").strip()) if len(t.strip()) >= 2][:6]
    uri = f"file:{interno_db_path.as_posix()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }

            where_phc = [
                "cl.is_nota_credito = 0",
                "cl.is_nota_lancamento = 0",
                "cl.quantidade > 0",
                "cl.preco_unitario_historico > 0",
                "cl.categoria_custo NOT IN ('material_generico', 'fse_estrutura')",
            ]
            params_phc: list = []
            for tok in tokens:
                where_phc.append("(LOWER(cl.descricao) LIKE ? OR LOWER(cl.ref_artigo) LIKE ? OR LOWER(COALESCE(f.nome,'')) LIKE ?)")
                p = f"%{tok}%"
                params_phc.extend([p, p, p])

            results: list[dict] = []

            if "compras_linhas" in tables:
                sql_phc = f"""
                    WITH ranked AS (
                        SELECT
                            cl.ref_artigo,
                            cl.descricao,
                            cl.unidade,
                            COALESCE(f.nome, 'Fornecedor PHC') AS fornecedor,
                            cl.preco_unitario_historico,
                            cl.preco_unitario_ine,
                            cl.total_liquido_efetivo,
                            cl.data_documento,
                            cl.frescura,
                            ROW_NUMBER() OVER (
                                PARTITION BY cl.ref_artigo, COALESCE(cl.fornecedor_uid, '')
                                ORDER BY COALESCE(cl.data_documento, '0000-00-00') DESC, cl.linha_uid DESC
                            ) AS rn
                        FROM compras_linhas cl
                        LEFT JOIN fornecedores f ON f.fornecedor_uid = cl.fornecedor_uid
                        WHERE {" AND ".join(where_phc)}
                    )
                    SELECT
                        'PHC Compra' AS fonte,
                        ref_artigo AS codigo,
                        MAX(CASE WHEN rn = 1 THEN descricao END) AS descricao,
                        MAX(CASE WHEN rn = 1 THEN COALESCE(unidade, 'ud') END) AS unidade,
                        MAX(CASE WHEN rn = 1 THEN fornecedor END) AS fornecedor,
                        COUNT(*) AS num_compras,
                        ROUND(MIN(preco_unitario_historico), 2) AS preco_min_hist,
                        ROUND(MAX(CASE WHEN rn = 1 THEN preco_unitario_historico END), 2) AS ultimo_preco_hist,
                        ROUND(MAX(CASE WHEN rn = 1 THEN COALESCE(preco_unitario_ine, preco_unitario_historico) END), 2) AS preco_ine,
                        ROUND(SUM(total_liquido_efetivo), 2) AS gasto_total_eur,
                        MAX(data_documento) AS ultima_data,
                        MAX(CASE WHEN rn = 1 THEN frescura END) AS frescura
                    FROM ranked
                    GROUP BY ref_artigo, fornecedor
                    LIMIT ?
                """
                for r in conn.execute(sql_phc, params_phc + [limit]).fetchall():
                    results.append(dict(r))

            if "faturas_pdf_linhas" in tables:
                where_pdf = ["pl.preco_unitario_historico > 0"]
                params_pdf: list = []
                for tok in tokens:
                    where_pdf.append("(LOWER(pl.descricao) LIKE ? OR LOWER(COALESCE(pl.ref_artigo,'')) LIKE ? OR LOWER(pl.fornecedor_normalizado) LIKE ?)")
                    p = f"%{tok}%"
                    params_pdf.extend([p, p, p])
                sql_pdf = f"""
                    WITH ranked AS (
                        SELECT
                            COALESCE(pl.ref_artigo, 'PDF') AS codigo,
                            pl.descricao,
                            COALESCE(pl.unidade, 'ud') AS unidade,
                            pl.fornecedor_normalizado AS fornecedor,
                            pl.preco_unitario_historico,
                            pl.preco_unitario_ine,
                            COALESCE(pl.total_linha_eur, 0) AS total_linha_eur,
                            pl.data_documento,
                            pl.frescura,
                            ROW_NUMBER() OVER (
                                PARTITION BY LOWER(TRIM(pl.descricao)), pl.fornecedor_normalizado
                                ORDER BY COALESCE(pl.data_documento, '0000-00-00') DESC, pl.linha_uid DESC
                            ) AS rn
                        FROM faturas_pdf_linhas pl
                        WHERE {" AND ".join(where_pdf)}
                    )
                    SELECT
                        'Fatura PDF' AS fonte,
                        MAX(CASE WHEN rn = 1 THEN codigo END) AS codigo,
                        MAX(CASE WHEN rn = 1 THEN descricao END) AS descricao,
                        MAX(CASE WHEN rn = 1 THEN unidade END) AS unidade,
                        fornecedor,
                        COUNT(*) AS num_compras,
                        ROUND(MIN(preco_unitario_historico), 2) AS preco_min_hist,
                        ROUND(MAX(CASE WHEN rn = 1 THEN preco_unitario_historico END), 2) AS ultimo_preco_hist,
                        ROUND(MAX(CASE WHEN rn = 1 THEN COALESCE(preco_unitario_ine, preco_unitario_historico) END), 2) AS preco_ine,
                        ROUND(SUM(total_linha_eur), 2) AS gasto_total_eur,
                        MAX(data_documento) AS ultima_data,
                        MAX(CASE WHEN rn = 1 THEN frescura END) AS frescura
                    FROM ranked
                    GROUP BY LOWER(TRIM(descricao)), fornecedor
                    LIMIT ?
                """
                for r in conn.execute(sql_pdf, params_pdf + [limit]).fetchall():
                    results.append(dict(r))

            if tokens:
                results.sort(key=lambda x: (x.get("preco_ine") or 999999999.0, -(x.get("gasto_total_eur") or 0.0)))
            else:
                results.sort(key=lambda x: -(x.get("gasto_total_eur") or 0.0))

            trimmed = results[:limit]
            if tokens and trimmed:
                trimmed[0]["melhor_opcao"] = True
            return trimmed
    except sqlite3.Error as exc:
        logger.warning("Erro ao pesquisar melhor fornecedor em interno.db: %s", exc)
        return []


def query_fichas_proprias(interno_db_path: Path, q: str = "", capitulo: str = "", origem: str = "", limit: int = 150) -> dict:
    if not interno_db_path.exists():
        return {"available": False, "total_fichas": 0, "fichas": [], "mo": [], "equipamentos": []}
    limit = max(1, min(limit, 500))
    uri = f"file:{interno_db_path.as_posix()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "fichas_proprias" not in tables:
                return {"available": False, "total_fichas": 0, "fichas": [], "mo": [], "equipamentos": []}
            total_all = conn.execute("SELECT COUNT(*) FROM fichas_proprias").fetchone()[0]
            where = []
            params: list = []
            if q.strip():
                like = f"%{q.strip().lower()}%"
                where.append("(LOWER(ficha_codigo) LIKE ? OR LOWER(titulo) LIKE ? OR LOWER(capitulo) LIKE ?)")
                params.extend([like, like, like])
            if capitulo.strip():
                where.append("capitulo = ?")
                params.append(capitulo.strip())
            if origem.strip():
                where.append("origem_rendimentos = ?")
                params.append(origem.strip())
            sql = "SELECT * FROM fichas_proprias"
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY (origem_rendimentos = 'triangulado_lnec_gerador') DESC, capitulo, ficha_codigo LIMIT ?"
            params.append(limit)
            fichas = [dict(r) for r in conn.execute(sql, params).fetchall()]
            mo = [dict(r) for r in conn.execute("SELECT * FROM custos_horarios_mo ORDER BY custo_hora_real_eur DESC").fetchall()]
            eq = [dict(r) for r in conn.execute("SELECT * FROM custos_horarios_equipamentos ORDER BY custo_hora_real_eur DESC").fetchall()]
            return {"available": True, "total_fichas": total_all, "fichas": fichas, "mo": mo, "equipamentos": eq}
    except sqlite3.Error as exc:
        logger.warning("Erro ao ler fichas_proprias: %s", exc)
        return {"available": False, "total_fichas": 0, "fichas": [], "mo": [], "equipamentos": []}


def query_ficha_propria_detail(interno_db_path: Path, codigo: str) -> dict | None:
    if not interno_db_path.exists() or not codigo:
        return None
    uri = f"file:{interno_db_path.as_posix()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            f = conn.execute("SELECT * FROM fichas_proprias WHERE ficha_codigo = ?", (codigo,)).fetchone()
            if not f:
                return None
            linhas = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM fichas_proprias_linhas WHERE ficha_codigo = ? ORDER BY ordem", (codigo,)
                ).fetchall()
            ]
            return {"ficha": dict(f), "linhas": linhas}
    except sqlite3.Error as exc:
        logger.warning("Erro ao ler detalhe ficha_propria %s: %s", codigo, exc)
        return None


def format_area(area: str) -> str:
    if area in AREAS:
        return AREAS[area]
    if area.startswith("bc3_"):
        return "BC3: " + area[4:].replace("_", " ").title()
    return area


def sanitize_fts_query(q: str) -> str:
    """Turn free user text into a safe FTS5 query while preserving explicit AND/OR/NOT/*."""
    q = q.strip()
    if not q:
        return ""
    # If user uses explicit FTS syntax, try as-is first; caller falls back if needed
    return q


def query_artigos(
    q: str,
    area: str | None,
    capitulo: str | None,
    limit: int = 60,
    db_path: Path = DB_PATH,
) -> list[dict]:
    limit = max(1, min(limit, 200))
    with get_connection(db_path) as conn:
        where_extra = []
        params_extra: list = []
        if area:
            where_extra.append("a.area = ?")
            params_extra.append(area)
        if capitulo:
            where_extra.append("a.capitulo = ?")
            params_extra.append(capitulo)

        if q.strip():
            # Try FTS5 first; fall back to token LIKE search if FTS syntax fails (e.g., '-', '/')
            rows = None
            try:
                sql = """
                    SELECT a.uid, a.area, a.codigo, a.titulo, a.unidade, a.preco,
                           a.capitulo, a.subcapitulo, a.subsubcapitulo
                    FROM artigos_fts f
                    JOIN artigos a ON a.rowid = f.rowid
                    WHERE artigos_fts MATCH ?
                """
                if where_extra:
                    sql += " AND " + " AND ".join(where_extra)
                sql += " ORDER BY bm25(artigos_fts, 0.5, 10.0, 10.0, 1.0, 3.0, 2.0, 1.5) LIMIT ?"
                rows = conn.execute(sql, [sanitize_fts_query(q)] + params_extra + [limit]).fetchall()
            except Exception:
                rows = None

            if rows is None or (len(rows) == 0 and any(ch in q for ch in "-/.,()")):
                tokens = [t for t in q.split() if t]
                like_clauses = []
                like_params = []
                for tok in tokens:
                    like_clauses.append(
                        "(a.codigo LIKE ? OR a.titulo LIKE ? OR a.descricao LIKE ? OR a.capitulo LIKE ? OR a.subcapitulo LIKE ?)"
                    )
                    p = f"%{tok}%"
                    like_params.extend([p, p, p, p, p])
                sql = """
                    SELECT a.uid, a.area, a.codigo, a.titulo, a.unidade, a.preco,
                           a.capitulo, a.subcapitulo, a.subsubcapitulo
                    FROM artigos a
                    WHERE """ + " AND ".join(like_clauses + where_extra) + " ORDER BY a.codigo LIMIT ?"
                rows = conn.execute(sql, like_params + params_extra + [limit]).fetchall()
        else:
            sql = """
                SELECT a.uid, a.area, a.codigo, a.titulo, a.unidade, a.preco,
                       a.capitulo, a.subcapitulo, a.subsubcapitulo
                FROM artigos a
            """
            if where_extra:
                sql += " WHERE " + " AND ".join(where_extra)
            sql += " ORDER BY a.area, a.capitulo, a.codigo LIMIT ?"
            rows = conn.execute(sql, params_extra + [limit]).fetchall()

        results = []
        for r in rows:
            d = dict(r)
            d["area_label"] = format_area(d["area"])
            results.append(d)
        return results


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="pt">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="csrf-token" content="__CSRF_TOKEN__" />
  <title>Base de Dados de Preços — Construção Civil</title>
  <style>
    :root {
      --bg: #f4f6f9;
      --surface: #ffffff;
      --surface-2: #f8fafc;
      --border: #dde3ec;
      --text: #182230;
      --muted: #5b687a;
      --primary: #1d4ed8;
      --primary-hover: #1e40af;
      --primary-soft: #eff6ff;
      --accent: #0f766e;
      --accent-soft: #f0fdfa;
      --warn: #b45309;
      --warn-soft: #fffbeb;
      --danger: #b91c1c;
      --danger-soft: #fef2f2;
      --radius: 10px;
      --shadow: 0 2px 10px rgba(15, 23, 42, 0.06);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }
    header {
      background: #0f172a;
      color: #fff;
      padding: 14px 24px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      position: sticky;
      top: 0;
      z-index: 20;
      box-shadow: 0 2px 12px rgba(0,0,0,0.18);
    }
    .brand { display: flex; align-items: center; gap: 12px; }
    .brand-icon {
      width: 38px; height: 38px; border-radius: 9px;
      background: linear-gradient(135deg, #2563eb, #0ea5e9);
      display: grid; place-items: center; font-weight: 800; font-size: 18px;
    }
    .brand h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -0.2px; }
    .brand p { margin: 2px 0 0; font-size: 12px; color: #94a3b8; }

    .nav-tabs { display: flex; gap: 8px; flex-wrap: wrap; }
    .tab-btn {
      background: rgba(255,255,255,0.08);
      color: #e2e8f0;
      border: 1px solid rgba(255,255,255,0.14);
      padding: 8px 15px;
      border-radius: 8px;
      cursor: pointer;
      font-size: 13.5px;
      font-weight: 600;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      transition: all 0.15s;
    }
    .tab-btn:hover { background: rgba(255,255,255,0.16); color: #fff; }
    .tab-btn.active { background: #2563eb; border-color: #3b82f6; color: #fff; }
    .badge {
      background: #f59e0b; color: #111827; font-size: 11px; font-weight: 800;
      padding: 1px 7px; border-radius: 999px;
    }

    main { max-width: 1440px; margin: 18px auto; padding: 0 18px 40px; }
    .view { display: none; }
    .view.active { display: block; }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      padding: 16px;
    }

    .search-bar {
      display: grid;
      grid-template-columns: 2fr 1fr 1.2fr auto;
      gap: 10px;
      margin-bottom: 16px;
      align-items: center;
    }
    @media (max-width: 900px) {
      .search-bar { grid-template-columns: 1fr; }
    }
    input[type="text"], input[type="number"], select {
      width: 100%;
      padding: 10px 12px;
      border: 1px solid var(--border);
      border-radius: 8px;
      font-size: 14px;
      background: #fff;
      color: var(--text);
      outline: none;
      transition: border-color 0.15s, box-shadow 0.15s;
    }
    input:focus, select:focus {
      border-color: var(--primary);
      box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.12);
    }

    .btn {
      padding: 9px 14px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: #fff;
      color: var(--text);
      font-size: 13.5px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      white-space: nowrap;
      transition: all 0.15s;
      text-decoration: none;
    }
    .btn:hover { background: var(--surface-2); border-color: #cbd5e1; }
    .btn-primary { background: var(--primary); border-color: var(--primary); color: #fff; }
    .btn-primary:hover { background: var(--primary-hover); }
    .btn-accent { background: var(--accent); border-color: var(--accent); color: #fff; }
    .btn-accent:hover { background: #0d5e57; }
    .btn-danger { background: var(--danger-soft); border-color: #fecaca; color: var(--danger); }
    .btn-danger:hover { background: #fee2e2; }
    .btn-sm { padding: 5px 10px; font-size: 12.5px; border-radius: 6px; }

    .split-layout {
      display: grid;
      grid-template-columns: minmax(0, 1.3fr) minmax(340px, 1fr);
      gap: 16px;
      align-items: start;
    }
    @media (max-width: 900px) {
      .split-layout { grid-template-columns: 1fr; }
    }

    table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
    th {
      text-align: left;
      padding: 9px 10px;
      background: var(--surface-2);
      border-bottom: 1px solid var(--border);
      color: var(--muted);
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.3px;
      position: sticky;
      top: 0;
    }
    td {
      padding: 9px 10px;
      border-bottom: 1px solid #eef2f6;
      vertical-align: middle;
    }
    tr.clickable { cursor: pointer; transition: background 0.1s; }
    tr.clickable:hover { background: var(--primary-soft); }
    tr.clickable.selected { background: #dbeafe; }

    .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
    .code { font-family: Consolas, monospace; font-weight: 700; font-size: 12.5px; color: #1e3a8a; }
    .subtext { font-size: 11.5px; color: var(--muted); margin-top: 2px; }

    .pill {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      white-space: nowrap;
    }
    .pill-obra_nova { background: #dbeafe; color: #1e40af; }
    .pill-reabilitacao { background: #fef3c7; color: #92400e; }
    .pill-espacos_urbanos { background: #dcfce7; color: #166534; }
    .pill-orcamentos_eu { background: #ffedd5; color: #9a3412; }
    .pill-bc3 { background: #f3e8ff; color: #6b21a8; }

    .pill-material { background: #e0f2fe; color: #0369a1; }
    .pill-mao_de_obra { background: #fef3c7; color: #92400e; }
    .pill-maquinaria { background: #ede9fe; color: #5b21b6; }
    .pill-custos_diretos { background: #f1f5f9; color: #475569; }
    .pill-outro { background: #f1f5f9; color: #475569; }

    .table-scroll { max-height: 68vh; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px; }
    .detail-panel { position: sticky; top: 82px; }

    .price-box {
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: center;
      justify-content: space-between;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
      margin: 12px 0;
    }
    .price-big { font-size: 24px; font-weight: 800; color: var(--primary); }
    .price-recalc { font-size: 18px; font-weight: 800; color: var(--accent); }

    .ine-box {
      display: grid;
      grid-template-columns: 1fr 1fr auto;
      gap: 8px;
      align-items: end;
      background: var(--warn-soft);
      border: 1px solid #fde68a;
      border-radius: 8px;
      padding: 10px 12px;
      margin: 10px 0;
      font-size: 12.5px;
    }
    .ine-box label { display: block; font-weight: 600; color: var(--warn); margin-bottom: 3px; }
    .ine-box select { padding: 6px 8px; font-size: 12.5px; }

    .summary-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 12px;
      margin-top: 16px;
    }
    .summary-tile {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
    }
    .summary-tile .lbl { font-size: 12px; color: var(--muted); font-weight: 600; }
    .summary-tile .val { font-size: 22px; font-weight: 800; margin-top: 4px; }
    .summary-tile.highlight { background: var(--primary-soft); border-color: #bfdbfe; }
    .summary-tile.highlight .val { color: var(--primary); }

    .toast {
      position: fixed;
      bottom: 20px;
      right: 20px;
      background: #0f172a;
      color: #fff;
      padding: 10px 16px;
      border-radius: 8px;
      font-size: 13.5px;
      font-weight: 600;
      box-shadow: 0 6px 20px rgba(0,0,0,0.22);
      opacity: 0;
      transform: translateY(10px);
      transition: all 0.2s;
      pointer-events: none;
      z-index: 99;
    }
    .toast.show { opacity: 1; transform: translateY(0); }

    .empty-state { text-align: center; padding: 36px 20px; color: var(--muted); }
    .toolbar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }
    .hint { font-size: 12px; color: var(--muted); }

    @media print {
      header, .no-print { display: none !important; }
      body { background: #fff; }
      main { max-width: 100%; margin: 0; padding: 0; }
      .card { border: none; box-shadow: none; padding: 0; }
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="brand-icon">€</div>
      <div>
        <h1>Base de Dados de Preços — Construção Civil</h1>
        <p id="header-stats">A carregar base de dados...</p>
      </div>
    </div>
    <nav class="nav-tabs">
      <button class="tab-btn active" onclick="switchTab('pesquisa', this)">Pesquisar Artigos</button>
      <button class="tab-btn" onclick="switchTab('orcamento', this)">
        Estimativa / Orçamento <span class="badge" id="budget-count">0</span>
      </button>
      <button class="tab-btn" onclick="switchTab('locais', this)">Preços Locais (Viseu)</button>
      <button class="tab-btn" onclick="switchTab('interno', this)">Base Interna &amp; Fornecedores</button>
      <button class="tab-btn" onclick="switchTab('fichas', this)">Fichas Próprias</button>
      <button class="tab-btn" onclick="switchTab('estado', this)">Estado da BD</button>
    </nav>
  </header>

  <main>
    <!-- TAB 1: PESQUISA -->
    <section id="view-pesquisa" class="view active">
      <div class="card" style="margin-bottom:14px;">
        <div class="search-bar">
          <input type="text" id="q-input" placeholder="Pesquisar artigos... Ex: betão limpeza, reboco projetado, tijolo 15, CHH005" autofocus />
          <select id="area-select">
            <option value="">Todas as áreas</option>
          </select>
          <select id="cap-select">
            <option value="">Todos os capítulos</option>
          </select>
          <button class="btn btn-primary" onclick="runSearch()">Pesquisar</button>
        </div>
        <div class="hint">
          Dica: clica num artigo para ver a decomposição completa (materiais, mão de obra e maquinaria) ou clica em <strong>+ Orçamento</strong> para montar uma estimativa rápida.
        </div>
      </div>

      <div class="split-layout">
        <div class="card">
          <div class="toolbar">
            <strong id="results-label">Resultados</strong>
            <span class="hint">Preços de referência em Portugal (€, sem IVA)</span>
          </div>
          <div class="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>Área</th>
                  <th>Código</th>
                  <th>Unidade de Obra</th>
                  <th class="num">Preço</th>
                  <th>Ud</th>
                  <th></th>
                </tr>
              </thead>
              <tbody id="results-tbody">
                <tr><td colspan="6" class="empty-state">A carregar...</td></tr>
              </tbody>
            </table>
          </div>
        </div>

        <div class="card detail-panel" id="detail-panel">
          <div class="empty-state">
            <div style="font-size:32px; margin-bottom:8px;">📋</div>
            <strong>Seleciona um artigo na tabela</strong>
            <p class="hint">Aqui verás a descrição técnica, a decomposição de materiais/mão de obra/maquinaria, o recálculo com preços locais de Viseu e a atualização pelos índices oficiais do INE.</p>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 2: ORCAMENTO -->
    <section id="view-orcamento" class="view">
      <div class="card">
        <div class="toolbar no-print">
          <div style="display:flex; gap:10px; align-items:center; flex:1; min-width:260px;">
            <input type="text" id="budget-title" value="Estimativa Orçamental — Obra Viseu" style="max-width:420px; font-weight:700;" />
          </div>
          <div style="display:flex; gap:8px; flex-wrap:wrap;">
            <button class="btn btn-accent" onclick="exportBudgetCSV()">Exportar Excel (.csv)</button>
            <button class="btn" onclick="window.print()">Imprimir / PDF</button>
            <button class="btn btn-danger" onclick="clearBudget()">Limpar Lista</button>
          </div>
        </div>

        <h2 id="print-title" style="margin:0 0 12px; font-size:19px;">Estimativa Orçamental — Obra Viseu</h2>

        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Código</th>
                <th>Área</th>
                <th>Descrição do Artigo</th>
                <th>Ud</th>
                <th class="num" style="width:110px;">Quantidade</th>
                <th class="num" style="width:120px;">P. Unit. (€)</th>
                <th class="num" style="width:125px;">Subtotal (€)</th>
                <th class="no-print"></th>
              </tr>
            </thead>
            <tbody id="budget-tbody"></tbody>
          </table>
        </div>

        <div class="toolbar no-print" style="margin-top:16px; padding-top:14px; border-top:1px solid var(--border);">
          <div style="display:flex; gap:14px; flex-wrap:wrap; align-items:center;">
            <label style="font-size:13px; font-weight:600;">
              Margem / Custos Indiretos (%):
              <input type="number" id="budget-margin" value="0" min="0" max="100" step="1" style="width:80px; margin-left:6px; padding:6px 8px;" onchange="renderBudget()" />
            </label>
            <label style="font-size:13px; font-weight:600;">
              IVA:
              <select id="budget-iva" style="width:105px; margin-left:6px; padding:6px 8px;" onchange="renderBudget()">
                <option value="0">Sem IVA (0%)</option>
                <option value="6">IVA 6%</option>
                <option value="23" selected>IVA 23%</option>
              </select>
            </label>
          </div>
        </div>

        <div class="summary-grid" id="budget-summary"></div>
        <div class="hint" style="margin-top:12px;">
          Nota: Valores de estimativa interna. Índices de revisão de custos: Fonte INE — Índice de Custos de Construção de Habitação Nova (ICCHN, Base 2021).
        </div>
      </div>
    </section>

    <!-- TAB 3: PRECOS LOCAIS -->
    <section id="view-locais" class="view">
      <div class="card" style="margin-bottom:14px;">
        <div class="toolbar">
          <div>
            <strong>Calibrar Preços Reais Locais (Viseu / Fornecedores)</strong>
            <div class="hint">Ao alterares um recurso abaixo (ex.: hora de oficial/ajudante ou betão), todos os artigos compostos que usam esse recurso são recalculados automaticamente!</div>
          </div>
        </div>
        <div style="display:grid; grid-template-columns: 2fr 1fr auto; gap:10px; align-items:center;">
          <input type="text" id="unit-q" placeholder="Procurar recurso unitário... Ex: betão, estruturista, tijolo, mo113, cimento" />
          <select id="unit-tipo" onchange="loadUnitarios()">
            <option value="">Todos os tipos</option>
            <option value="mao_de_obra">Mão de obra</option>
            <option value="material">Materiais</option>
            <option value="maquinaria">Maquinaria</option>
          </select>
          <button class="btn btn-primary" onclick="loadUnitarios()">Procurar</button>
        </div>
      </div>

      <div class="card">
        <div class="table-scroll" style="max-height: 65vh;">
          <table>
            <thead>
              <tr>
                <th>Código</th>
                <th>Tipo</th>
                <th>Descrição</th>
                <th>Ud</th>
                <th class="num">Artigos</th>
                <th class="num">Ref. (€)</th>
                <th style="width:120px;">Local (€)</th>
                <th style="width:150px;">Fornecedor</th>
                <th>Ação</th>
              </tr>
            </thead>
            <tbody id="unitarios-tbody">
              <tr><td colspan="9" class="empty-state">A carregar recursos mais usados...</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 4: BASE INTERNA & FORNECEDORES -->
    <section id="view-interno" class="view">
      <div class="card" style="margin-bottom:14px;">
        <div class="toolbar">
          <div>
            <strong>Inteligência de Compras Internas — Melhor Fornecedor &amp; Custos Indiretos</strong>
            <div class="hint">Cruza faturas reais do PHC + arquivo PDF (2023–2026) indexadas pelo INE (ICCHN), recomendando o melhor fornecedor e quantificando o peso real dos custos indiretos.</div>
          </div>
          <button class="btn btn-accent" id="btn-apply-indiretos" style="display:none;" onclick="applyRealIndirectMargin()">Aplicar % Indiretos Reais no Orçamento</button>
        </div>
        <div class="summary-grid" id="interno-kpis"></div>
      </div>

      <div class="card" style="margin-bottom:14px;">
        <div class="toolbar">
          <strong>Procurar Melhor Preço &amp; Fornecedor na Nossa Base Interna</strong>
          <span class="hint">Ordenado pelo melhor preço atualizado pelo INE quando pesquisas um material</span>
        </div>
        <div style="display:grid; grid-template-columns: 1fr auto; gap:10px; align-items:center; margin-bottom:12px;">
          <input type="text" id="interno-q" placeholder="Ex: betão, tout venant, cimento, vidro, giratória, gesso, impermeabilização..." />
          <button class="btn btn-primary" onclick="searchInternoFornecedor()">Procurar Fornecedor</button>
        </div>
        <div class="table-scroll" style="max-height: 46vh;">
          <table>
            <thead>
              <tr>
                <th>Fonte</th>
                <th>Fornecedor</th>
                <th>Artigo / Descrição Real</th>
                <th>Ud</th>
                <th class="num">Compras</th>
                <th class="num">Últ. Preço</th>
                <th class="num">Preço Hoje (INE)</th>
                <th>Data / Frescura</th>
                <th></th>
              </tr>
            </thead>
            <tbody id="interno-forn-tbody">
              <tr><td colspan="9" class="empty-state">A carregar histórico de compras...</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="split-layout">
        <div class="card">
          <div class="toolbar"><strong>Rácio Real: Custos Diretos vs. Indiretos vs. Faturação (SAF-T)</strong></div>
          <table>
            <thead>
              <tr>
                <th>Empresa</th>
                <th class="num">Ano</th>
                <th class="num">Diretos (€)</th>
                <th class="num">Indiretos (€)</th>
                <th class="num">Faturação (€)</th>
                <th class="num">% Indiretos</th>
              </tr>
            </thead>
            <tbody id="interno-racio-tbody"></tbody>
          </table>
        </div>

        <div class="card">
          <div class="toolbar"><strong>Desdobramento dos Custos Indiretos (2023–2026)</strong></div>
          <table>
            <thead>
              <tr>
                <th>Rubrica Indireta</th>
                <th class="num">Faturas</th>
                <th class="num">Total Líquido (€)</th>
              </tr>
            </thead>
            <tbody id="interno-rubricas-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 5: FICHAS PRÓPRIAS -->
    <section id="view-fichas" class="view">
      <div class="card" style="margin-bottom:14px;">
        <div class="toolbar">
          <div>
            <strong>Catálogo de Fichas Próprias de Decomposição de Custos</strong>
            <div class="hint">Rendimentos triangulados (LNEC/Orçamentos.eu + Gerador) × Custos Horários Reais (MO + Máquinas PHC) × Preços Reais (Novipredium 2026 / PHC INE).</div>
          </div>
          <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
            <select id="fp-origem" onchange="loadFichasProprias()" style="width:210px;">
              <option value="">Todas as origens</option>
              <option value="triangulado_lnec_gerador">Núcleo Calibrado (25)</option>
              <option value="calibrado_orcamentos_eu">Orçamentos.eu / LNEC</option>
              <option value="calibrado_obra_nova">Obra Nova (Calibrado)</option>
              <option value="calibrado_reabilitacao">Reabilitação (Calibrado)</option>
            </select>
            <input type="text" id="fp-q" placeholder="Filtrar ficha... Ex: betão, tijolo, etics, gesso" style="width:260px;" />
            <button class="btn btn-primary" onclick="loadFichasProprias()">Filtrar</button>
          </div>
        </div>
      </div>

      <div class="split-layout" style="margin-bottom:16px;">
        <div class="card">
          <div class="toolbar">
            <strong id="fp-count-label">Fichas Próprias</strong>
            <span class="hint">Clica numa ficha para inspecionar a decomposição</span>
          </div>
          <div class="table-scroll" style="max-height:52vh;">
            <table>
              <thead>
                <tr>
                  <th>Código</th>
                  <th>Trabalho</th>
                  <th>Ud</th>
                  <th class="num">Direto (€)</th>
                  <th class="num">c/ Indir.</th>
                  <th class="num">Venda Sug.</th>
                  <th></th>
                </tr>
              </thead>
              <tbody id="fp-tbody">
                <tr><td colspan="7" class="empty-state">A carregar fichas próprias...</td></tr>
              </tbody>
            </table>
          </div>
        </div>

        <div class="card detail-panel" id="fp-detail-panel">
          <div class="empty-state">
            <div style="font-size:30px; margin-bottom:6px;">📐</div>
            <strong>Seleciona uma Ficha Própria</strong>
            <p class="hint">Vais ver a decomposição transparente por Mão de Obra, Materiais, Equipamentos e Subempreitadas, com a origem real de cada preço, regras de medição e exclusões.</p>
          </div>
        </div>
      </div>

      <div class="split-layout">
        <div class="card">
          <div class="toolbar">
            <div>
              <strong>Calculadora de Custo/Hora — Mão de Obra (14m + TSU + AT + EPIs / 1.720h)</strong>
              <div class="hint">Alterar o salário base recalcula automaticamente todas as Fichas Próprias!</div>
            </div>
          </div>
          <div class="table-scroll" style="max-height:42vh;">
            <table>
              <thead>
                <tr>
                  <th>Cód.</th>
                  <th>Categoria</th>
                  <th style="width:110px;">Base (€/mês)</th>
                  <th class="num">€/h Real</th>
                  <th></th>
                </tr>
              </thead>
              <tbody id="fp-mo-tbody"></tbody>
            </table>
          </div>
        </div>

        <div class="card">
          <div class="toolbar">
            <div>
              <strong>Calculadora de Custo/Hora — Equipamentos &amp; Máquinas (PHC + Gasóleo)</strong>
              <div class="hint">Alterar o fixo mensal ou gasóleo recalcula todas as Fichas Próprias em cascata!</div>
            </div>
          </div>
          <div class="table-scroll" style="max-height:42vh;">
            <table>
              <thead>
                <tr>
                  <th>Cód.</th>
                  <th>Equipamento</th>
                  <th style="width:105px;">Fixo/mês (€)</th>
                  <th class="num">€/h Real</th>
                  <th></th>
                </tr>
              </thead>
              <tbody id="fp-eq-tbody"></tbody>
            </table>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 6: ESTADO DA BD -->
    <section id="view-estado" class="view">
      <div class="card" style="margin-bottom:14px;">
        <div class="toolbar">
          <div>
            <strong>Painel de Estado da Base de Dados</strong>
            <div class="hint">Resumo em tempo real de artigos, áreas, índices do INE e progresso do arquivo Orçamentos.eu.</div>
          </div>
          <button class="btn btn-primary" onclick="loadStatusDashboard()">Atualizar agora</button>
        </div>
        <div class="summary-grid" id="status-kpis"></div>
      </div>

      <div class="split-layout">
        <div class="card">
          <div class="toolbar"><strong>Artigos por Área</strong></div>
          <table>
            <thead>
              <tr><th>Área</th><th class="num">Artigos</th><th style="width:45%;">Distribuição</th></tr>
            </thead>
            <tbody id="status-areas-tbody"></tbody>
          </table>

          <div class="toolbar" style="margin-top:18px;"><strong>Progresso do Arquivo Orçamentos.eu (Wayback Machine)</strong></div>
          <div id="status-wayback-box"></div>
        </div>

        <div class="card">
          <div class="toolbar"><strong>Últimos Índices Oficiais INE (ICCHN — Base 2021)</strong></div>
          <table>
            <thead>
              <tr><th>Mês</th><th class="num">Total</th><th class="num">Materiais</th><th class="num">Mão-de-obra</th></tr>
            </thead>
            <tbody id="status-ine-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>
  </main>

  <div id="toast" class="toast"></div>

  <script>
    const CSRF_TOKEN = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
    let META = null;
    let SELECTED_UID = null;
    let CURRENT_DETAIL = null;
    let SEARCH_TIMER = null;
    let BUDGET = [];
    try {
      const savedBudget = JSON.parse(localStorage.getItem("orcamento_local_v1") || "[]");
      if (Array.isArray(savedBudget)) BUDGET = savedBudget;
    } catch (_) {
      BUDGET = [];
    }

    function safeClassToken(v) {
      return String(v || "outro").replace(/[^a-zA-Z0-9_-]/g, "");
    }

    const fmtEur = v => (v === null || v === undefined || isNaN(v)) ? "N/D" : Number(v).toLocaleString("pt-PT", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " €";
    const fmtNum = (v, d = 2) => (v === null || v === undefined || isNaN(v)) ? "" : Number(v).toLocaleString("pt-PT", { minimumFractionDigits: d, maximumFractionDigits: d });

    function showToast(msg) {
      const t = document.getElementById("toast");
      t.textContent = msg;
      t.classList.add("show");
      setTimeout(() => t.classList.remove("show"), 2600);
    }

    function formatTipo(t) {
      const map = {
        material: "Material",
        mao_de_obra: "Mão de obra",
        maquinaria: "Maquinaria",
        custos_diretos: "Custos diretos",
        residuos: "Resíduos",
        outro: "Outro",
      };
      return map[t] || t || "";
    }

    function areaPillClass(area) {
      if (area === "obra_nova") return "pill-obra_nova";
      if (area === "reabilitacao") return "pill-reabilitacao";
      if (area === "espacos_urbanos") return "pill-espacos_urbanos";
      if (area === "orcamentos_eu") return "pill-orcamentos_eu";
      return "pill-bc3";
    }

    function switchTab(name, btn) {
      document.querySelectorAll(".view").forEach(v => v.classList.remove("active"));
      document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
      document.getElementById("view-" + name).classList.add("active");
      btn.classList.add("active");
      if (name === "orcamento") renderBudget();
      if (name === "locais") loadUnitarios();
      if (name === "interno") loadInternoDashboard();
      if (name === "fichas") loadFichasProprias();
      if (name === "estado") loadStatusDashboard();
    }

    async function init() {
      const r = await fetch("/api/meta");
      META = await r.json();
      const ineTxt = META.last_ine ? ` · INE ${META.last_ine.periodo_label}` : "";
      document.getElementById("header-stats").textContent =
        `${META.total_artigos.toLocaleString("pt-PT")} artigos · ${META.total_unitarios.toLocaleString("pt-PT")} unitários · ${META.total_locais} preços locais${ineTxt}`;

      const areaSel = document.getElementById("area-select");
      areaSel.innerHTML = `<option value="">Todas as áreas (${META.total_artigos})</option>`;
      META.areas.forEach(a => {
        const opt = document.createElement("option");
        opt.value = a.area;
        opt.textContent = `${a.label} (${a.count})`;
        areaSel.appendChild(opt);
      });
      populateChapters();
      updateBudgetBadge();
      runSearch();
    }

    function populateChapters() {
      const area = document.getElementById("area-select").value;
      const capSel = document.getElementById("cap-select");
      capSel.innerHTML = `<option value="">Todos os capítulos</option>`;
      const seen = new Set();
      META.chapters
        .filter(c => !area || c.area === area)
        .forEach(c => {
          if (seen.has(c.capitulo)) return;
          seen.add(c.capitulo);
          const opt = document.createElement("option");
          opt.value = c.capitulo;
          opt.textContent = c.capitulo;
          capSel.appendChild(opt);
        });
    }

    async function runSearch() {
      const q = document.getElementById("q-input").value.trim();
      const area = document.getElementById("area-select").value;
      const cap = document.getElementById("cap-select").value;
      const params = new URLSearchParams({ q, area, capitulo: cap, limit: 80 });
      const r = await fetch("/api/search?" + params.toString());
      const rows = await r.json();

      document.getElementById("results-label").textContent =
        q ? `Resultados para "${q}" (${rows.length})` : `Artigos (${rows.length} mostrados)`;

      const tbody = document.getElementById("results-tbody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="6" class="empty-state">Sem resultados. Tenta menos palavras ou outro capítulo.</td></tr>`;
        return;
      }

      tbody.innerHTML = rows.map(row => {
        const sel = row.uid === SELECTED_UID ? "selected" : "";
        const caminho = [row.capitulo, row.subcapitulo].filter(Boolean).join(" › ");
        return `
          <tr class="clickable ${sel}" data-uid="${escapeHtml(row.uid)}">
            <td><span class="pill ${areaPillClass(row.area)}">${escapeHtml(row.area_label)}</span></td>
            <td class="code">${escapeHtml(row.codigo)}</td>
            <td>
              <div style="font-weight:600;">${escapeHtml(row.titulo)}</div>
              <div class="subtext">${escapeHtml(caminho)}</div>
            </td>
            <td class="num" style="font-weight:700;">${fmtEur(row.preco)}</td>
            <td>${escapeHtml(row.unidade || "")}</td>
            <td>
              <button class="btn btn-sm btn-accent" data-action="quick-add" data-uid="${escapeHtml(row.uid)}">+ Orçamento</button>
            </td>
          </tr>
        `;
      }).join("");
    }

    async function loadDetail(uid, ineBase = "", ineAlvo = "") {
      SELECTED_UID = uid;
      document.querySelectorAll("#results-tbody tr").forEach(tr => {
        tr.classList.toggle("selected", tr.dataset.uid === uid);
      });
      const params = new URLSearchParams({ uid });
      if (ineBase && ineAlvo) {
        params.set("ine_base", ineBase);
        params.set("ine_alvo", ineAlvo);
      }
      const r = await fetch("/api/artigo?" + params.toString());
      const data = await r.json();
      if (!data || !data.artigo) return;
      CURRENT_DETAIL = data;
      renderDetail(data, ineBase, ineAlvo);
    }

    function renderDetail(data, ineBase, ineAlvo) {
      const a = data.artigo;
      const caminho = [a.capitulo, a.subcapitulo, a.subsubcapitulo].filter(Boolean).join(" › ");
      const hasAdj = data.n_precos_locais > 0 || data.ine;
      const precoUsar = hasAdj ? data.preco_recalculado : data.preco_ref;
      const difPct = (hasAdj && data.preco_ref) ? (((data.preco_recalculado / data.preco_ref) - 1) * 100) : 0;

      const ineOpts = (META.ine_periods || []).map(p =>
        `<option value="${escapeHtml(p.periodo)}">${escapeHtml(p.periodo)} (${escapeHtml(p.periodo_label)})</option>`
      ).join("");

      const defaultAlvo = ineAlvo || (META.last_ine ? META.last_ine.periodo : "");
      const isHttpUrl = Boolean(a.url && /^https?:\/\//i.test(a.url));

      const linhasHtml = (data.linhas || []).map(l => `
        <tr>
          <td class="code">${escapeHtml(l.unitario_codigo || "—")}</td>
          <td><span class="pill pill-${safeClassToken(l.tipo || 'outro')}">${escapeHtml(formatTipo(l.tipo))}</span></td>
          <td>${escapeHtml(l.descricao)}</td>
          <td class="num">${fmtNum(l.rendimento, 3)} ${escapeHtml(l.unidade)}</td>
          <td class="num">${fmtEur(hasAdj ? l.preco_efetivo : l.preco_ref)}</td>
          <td class="num" style="font-weight:700;">${fmtEur(l.importancia)}</td>
        </tr>
      `).join("");

      document.getElementById("detail-panel").innerHTML = `
        <div style="display:flex; justify-content:space-between; align-items:start; gap:8px;">
          <div>
            <span class="pill ${areaPillClass(a.area)}">${escapeHtml(data.area_label)}</span>
            <span class="code" style="margin-left:6px; font-size:14px;">${escapeHtml(a.codigo)}</span>
          </div>
          <button class="btn btn-sm btn-accent" onclick="addCurrentToBudget()">+ Adicionar ao Orçamento</button>
        </div>

        <h2 style="margin:8px 0 4px; font-size:17px;">${escapeHtml(a.titulo)}</h2>
        <div class="subtext">${escapeHtml(caminho)}</div>

        <div class="price-box">
          <div>
            <div class="hint">Preço de Referência</div>
            <div class="price-big">${fmtEur(data.preco_ref)} <span style="font-size:13px; color:var(--muted);">/ ${escapeHtml(a.unidade || "")}</span></div>
          </div>
          ${hasAdj ? `
            <div style="text-align:right;">
              <div class="hint">Recalculado (${difPct >= 0 ? "+" : ""}${difPct.toFixed(1)}%)</div>
              <div class="price-recalc">${fmtEur(data.preco_recalculado)} <span style="font-size:12px;">/ ${escapeHtml(a.unidade || "")}</span></div>
            </div>
          ` : ""}
        </div>

        <p style="font-size:13px; color:#334155; margin:8px 0 12px;">${escapeHtml(a.descricao || "")}</p>

        ${META.ine_periods && META.ine_periods.length ? `
          <div class="ine-box">
            <div>
              <label>Atualizar por INE — Mês Base</label>
              <select id="ine-base-sel">
                <option value="">(Sem ajuste INE)</option>
                ${ineOpts}
              </select>
            </div>
            <div>
              <label>Mês Alvo</label>
              <select id="ine-alvo-sel">${ineOpts}</select>
            </div>
            <button class="btn btn-sm btn-primary" onclick="applyIneOnDetail()">Aplicar</button>
          </div>
        ` : ""}

        <div id="detail-interno-box" style="margin:10px 0;"></div>

        <div style="display:flex; justify-content:space-between; align-items:center; margin:12px 0 6px;">
          <strong style="font-size:13.5px;">Decomposição de Custos (${(data.linhas || []).length} linhas)</strong>
          ${isHttpUrl ? `<a class="btn btn-sm" href="${escapeHtml(a.url)}" target="_blank" rel="noopener noreferrer">Abrir no Motor de Custos AEC ↗</a>` : ""}
        </div>

        <div class="table-scroll" style="max-height: 36vh;">
          <table>
            <thead>
              <tr>
                <th>Unit.</th>
                <th>Tipo</th>
                <th>Descrição</th>
                <th class="num">Rend.</th>
                <th class="num">P.Unit</th>
                <th class="num">Import.</th>
              </tr>
            </thead>
            <tbody>${linhasHtml || `<tr><td colspan="6" class="empty-state">Sem decomposição.</td></tr>`}</tbody>
          </table>
        </div>
      `;

      const bSel = document.getElementById("ine-base-sel");
      const aSel = document.getElementById("ine-alvo-sel");
      if (bSel && ineBase) bSel.value = ineBase;
      if (aSel && defaultAlvo) aSel.value = defaultAlvo;
      loadDetailInternoSuggestion(a.titulo);
    }

    let INTERNO_SUGGESTED_PCT = null;
    let LAST_INTERNO_ROWS = [];

    function frescuraBadge(f) {
      if (f === "atual") return "🟢 Atual";
      if (f === "moderado") return "🟡 6-18m";
      if (f === "datado") return "🔴 >18m";
      return "⚪ S/data";
    }

    async function loadDetailInternoSuggestion(titulo) {
      const box = document.getElementById("detail-interno-box");
      if (!box) return;
      const stop = new Set(["para", "com", "sem", "de", "da", "do", "dos", "das", "em", "por", "tipo", "obra", "execução", "fornecimento", "aplicação", "colocação"]);
      const words = String(titulo || "").toLowerCase().replace(/[^a-zà-ÿ0-9\s]/gi, " ").split(/\s+/).filter(w => w.length >= 4 && !stop.has(w));
      if (!words.length) { box.innerHTML = ""; return; }
      const q = words.slice(0, 2).join(" ");
      try {
        const r = await fetch("/api/interno/melhor_fornecedor?limit=3&q=" + encodeURIComponent(q));
        if (!r.ok) { box.innerHTML = ""; return; }
        const rows = await r.json();
        if (!rows.length) { box.innerHTML = ""; return; }
        const best = rows[0];
        box.innerHTML = `
          <div style="background:var(--accent-soft); border:1px solid #99f6e4; border-radius:8px; padding:10px 12px; font-size:12.5px;">
            <strong style="color:var(--accent);">💡 Melhor Preço na Base Interna (${escapeHtml(q)}):</strong>
            <div style="margin-top:4px;">
              <strong>${escapeHtml(best.fornecedor)}</strong> — ${escapeHtml(best.descricao)} ·
              <strong>${fmtEur(best.preco_ine)}</strong> / ${escapeHtml(best.unidade || "ud")}
              <span class="hint">(orig: ${fmtEur(best.ultimo_preco_hist)} em ${escapeHtml(best.ultima_data || "-")} · ${frescuraBadge(best.frescura)})</span>
            </div>
          </div>
        `;
      } catch (_) {
        box.innerHTML = "";
      }
    }

    async function loadInternoDashboard() {
      const r = await fetch("/api/interno/resumo");
      const data = await r.json();
      const kpiBox = document.getElementById("interno-kpis");
      if (!data.available) {
        kpiBox.innerHTML = `<div class="empty-state">Base interna (interno.db) ainda não gerada. Corre <code>python dados_internos/src/pipeline_etl.py</code>.</div>`;
        return;
      }
      const k = data.kpis;
      INTERNO_SUGGESTED_PCT = k.pct_indiretos_sugerido;
      const btnInd = document.getElementById("btn-apply-indiretos");
      if (btnInd && INTERNO_SUGGESTED_PCT !== null && INTERNO_SUGGESTED_PCT !== undefined) {
        btnInd.style.display = "inline-flex";
        btnInd.textContent = `Usar % Indiretos Reais (${fmtNum(INTERNO_SUGGESTED_PCT, 1)}%) no Orçamento`;
      }
      kpiBox.innerHTML = `
        <div class="summary-tile highlight"><div class="lbl">Compras PHC + Faturas PDF</div><div class="val">${(k.phc_linhas + k.pdfs_com_valor).toLocaleString("pt-PT")}</div></div>
        <div class="summary-tile"><div class="lbl">PDFs Catalogados (Lidos)</div><div class="val">${k.pdfs_com_valor.toLocaleString("pt-PT")} / ${k.pdfs_total.toLocaleString("pt-PT")}</div></div>
        <div class="summary-tile"><div class="lbl">Volume PDFs (2023–2026)</div><div class="val">${fmtEur(k.total_pdfs_eur)}</div></div>
        <div class="summary-tile"><div class="lbl">% Custos Indiretos / Faturação</div><div class="val">${k.pct_indiretos_sugerido !== null ? fmtNum(k.pct_indiretos_sugerido, 1) + "%" : "N/D"}</div></div>
      `;

      document.getElementById("interno-racio-tbody").innerHTML = (data.racio_indiretos || []).map(x => `
        <tr>
          <td><strong>${escapeHtml(x.empresa_codigo)}</strong></td>
          <td class="num">${x.ano}</td>
          <td class="num">${fmtEur(x.custos_diretos_eur)}</td>
          <td class="num"><strong>${fmtEur(x.custos_indiretos_eur)}</strong></td>
          <td class="num">${x.faturacao_liquida_eur > 0 ? fmtEur(x.faturacao_liquida_eur) : "—"}</td>
          <td class="num"><strong>${x.pct_indiretos_sobre_faturacao !== null ? fmtNum(x.pct_indiretos_sobre_faturacao, 1) + "%" : "—"}</strong></td>
        </tr>
      `).join("") || `<tr><td colspan="6" class="empty-state">Sem dados SAF-T / PDF.</td></tr>`;

      document.getElementById("interno-rubricas-tbody").innerHTML = (data.rubricas_indiretos || []).map(x => `
        <tr>
          <td><code>${escapeHtml(x.rubrica_custo)}</code></td>
          <td class="num">${x.com_valor} / ${x.num_faturas}</td>
          <td class="num"><strong>${fmtEur(x.total_liquido_eur)}</strong></td>
        </tr>
      `).join("") || `<tr><td colspan="3" class="empty-state">Sem custos indiretos.</td></tr>`;

      searchInternoFornecedor();
    }

    async function searchInternoFornecedor() {
      const q = (document.getElementById("interno-q").value || "").trim();
      const r = await fetch("/api/interno/melhor_fornecedor?limit=80&q=" + encodeURIComponent(q));
      const rows = await r.json();
      LAST_INTERNO_ROWS = rows;
      const tbody = document.getElementById("interno-forn-tbody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="9" class="empty-state">Nenhum registo interno encontrado para "${escapeHtml(q)}".</td></tr>`;
        return;
      }
      tbody.innerHTML = rows.map((row, idx) => {
        const bestTag = row.melhor_opcao ? ` <span class="pill" style="background:#dcfce7;color:#166534;">🏆 Melhor</span>` : "";
        return `
          <tr data-interno-idx="${idx}">
            <td><span class="pill">${escapeHtml(row.fonte)}</span></td>
            <td><strong>${escapeHtml(row.fornecedor)}</strong>${bestTag}</td>
            <td><span class="code">${escapeHtml(row.codigo || "")}</span> ${escapeHtml(row.descricao)}</td>
            <td>${escapeHtml(row.unidade || "ud")}</td>
            <td class="num">${row.num_compras}</td>
            <td class="num">${fmtEur(row.ultimo_preco_hist)}</td>
            <td class="num" style="font-weight:700; color:var(--primary);">${fmtEur(row.preco_ine)}</td>
            <td><span class="hint">${escapeHtml(row.ultima_data || "-")} · ${frescuraBadge(row.frescura)}</span></td>
            <td><button class="btn btn-sm btn-accent" data-action="add-interno-budget">+ Orçamento</button></td>
          </tr>
        `;
      }).join("");
    }

    function applyRealIndirectMargin() {
      if (INTERNO_SUGGESTED_PCT === null || INTERNO_SUGGESTED_PCT === undefined) return;
      document.getElementById("budget-margin").value = Math.round(INTERNO_SUGGESTED_PCT * 10) / 10;
      renderBudget();
      showToast(`Margem de custos indiretos ajustada para ${fmtNum(INTERNO_SUGGESTED_PCT, 1)}%`);
    }

    let FICHAS_CACHE = [];
    let SELECTED_FP = null;

    async function loadFichasProprias() {
      const q = (document.getElementById("fp-q").value || "").trim();
      const origem = (document.getElementById("fp-origem").value || "").trim();
      const params = new URLSearchParams({ q, origem, limit: 150 });
      const r = await fetch("/api/interno/fichas?" + params.toString());
      const data = await r.json();
      const tbody = document.getElementById("fp-tbody");
      if (!data.available) {
        tbody.innerHTML = `<tr><td colspan="7" class="empty-state">Fichas Próprias ainda não compiladas. Corre <code>python -m dados_internos.src.compilar_fichas_proprias</code>.</td></tr>`;
        return;
      }
      FICHAS_CACHE = data.fichas || [];
      document.getElementById("fp-count-label").textContent = `Fichas Próprias (${FICHAS_CACHE.length} mostradas de ${(data.total_fichas || FICHAS_CACHE.length).toLocaleString("pt-PT")})`;

      tbody.innerHTML = FICHAS_CACHE.map((f, idx) => `
        <tr class="clickable ${f.ficha_codigo === SELECTED_FP ? "selected" : ""}" data-fp-code="${escapeHtml(f.ficha_codigo)}" data-fp-idx="${idx}">
          <td class="code">${escapeHtml(f.ficha_codigo)}</td>
          <td>
            <div style="font-weight:600;">${escapeHtml(f.titulo)}</div>
            <div class="subtext">${escapeHtml(f.capitulo)}</div>
          </td>
          <td>${escapeHtml(f.unidade)}</td>
          <td class="num">${fmtEur(f.custo_direto_total)}</td>
          <td class="num">${fmtEur(f.preco_custo_com_indiretos)}</td>
          <td class="num" style="font-weight:700; color:var(--primary);">${fmtEur(f.preco_venda_sugerido)}</td>
          <td><button class="btn btn-sm btn-accent" data-action="add-fp-budget">+ Orç.</button></td>
        </tr>
      `).join("") || `<tr><td colspan="7" class="empty-state">Nenhuma ficha encontrada.</td></tr>`;

      document.getElementById("fp-mo-tbody").innerHTML = (data.mo || []).map(m => `
        <tr data-mo-code="${escapeHtml(m.categoria_codigo)}">
          <td class="code">${escapeHtml(m.categoria_codigo)}</td>
          <td><strong>${escapeHtml(m.categoria_nome)}</strong></td>
          <td><input type="number" step="10" min="0" class="mo-sal-input" value="${Number(m.salario_base_mensal).toFixed(2)}" style="padding:5px 7px; font-size:13px;" /></td>
          <td class="num" style="font-weight:700; color:var(--accent);">${fmtEur(m.custo_hora_real_eur)}/h</td>
          <td><button class="btn btn-sm btn-primary" data-action="save-mo">Guardar</button></td>
        </tr>
      `).join("");

      document.getElementById("fp-eq-tbody").innerHTML = (data.equipamentos || []).map(e => `
        <tr data-eq-code="${escapeHtml(e.equip_codigo)}">
          <td class="code">${escapeHtml(e.equip_codigo)}</td>
          <td>
            <strong>${escapeHtml(e.nome)}</strong>
            <div class="subtext">${escapeHtml(e.fonte_custo || "")} · ${fmtNum(e.consumo_combustivel_lh, 1)} L/h</div>
          </td>
          <td><input type="number" step="10" min="0" class="eq-fixo-input" value="${Number(e.custo_fixo_mensal_eur).toFixed(2)}" style="padding:5px 7px; font-size:13px;" /></td>
          <td class="num" style="font-weight:700; color:var(--accent);">${fmtEur(e.custo_hora_real_eur)}/h</td>
          <td><button class="btn btn-sm btn-primary" data-action="save-eq">Guardar</button></td>
        </tr>
      `).join("");

      if (SELECTED_FP) loadFichaDetail(SELECTED_FP);
    }

    async function loadFichaDetail(codigo) {
      SELECTED_FP = codigo;
      document.querySelectorAll("#fp-tbody tr").forEach(tr => {
        tr.classList.toggle("selected", tr.dataset.fpCode === codigo);
      });
      const r = await fetch("/api/interno/ficha?codigo=" + encodeURIComponent(codigo));
      if (!r.ok) return;
      const data = await r.json();
      const f = data.ficha;
      const linhasHtml = (data.linhas || []).map(l => `
        <tr>
          <td><span class="pill pill-${safeClassToken(l.tipo)}">${escapeHtml(formatTipo(l.tipo))}</span></td>
          <td>
            <div>${escapeHtml(l.descricao)}</div>
            <div class="subtext">${escapeHtml(l.fornecedor_ref || l.fonte_preco)} · ${escapeHtml(l.data_preco || "")}</div>
          </td>
          <td class="num">${fmtNum(l.rendimento, 3)} ${escapeHtml(l.unidade)}</td>
          <td class="num">${fmtEur(l.preco_unitario)}</td>
          <td class="num" style="font-weight:700;">${fmtEur(l.importancia)}</td>
        </tr>
      `).join("");

      document.getElementById("fp-detail-panel").innerHTML = `
        <div style="display:flex; justify-content:space-between; align-items:start; gap:8px;">
          <div>
            <span class="code" style="font-size:14px;">${escapeHtml(f.ficha_codigo)}</span>
            <span class="pill" style="margin-left:6px;">${escapeHtml(f.capitulo)}</span>
          </div>
          <button class="btn btn-sm btn-accent" data-action="add-fp-detail" data-fp-code="${escapeHtml(f.ficha_codigo)}">+ Adicionar ao Orçamento</button>
        </div>
        <h2 style="margin:8px 0 6px; font-size:17px;">${escapeHtml(f.titulo)}</h2>
        <div class="price-box">
          <div>
            <div class="hint">Custo Direto Próprio</div>
            <div class="price-big">${fmtEur(f.custo_direto_total)} <span style="font-size:12px; color:var(--muted);">/ ${escapeHtml(f.unidade)}</span></div>
          </div>
          <div style="text-align:right;">
            <div class="hint">c/ Indiretos (+${fmtNum(f.pct_indiretos, 1)}%) → Venda (+${fmtNum(f.pct_margem, 0)}%)</div>
            <div class="price-recalc">${fmtEur(f.preco_venda_sugerido)} <span style="font-size:12px;">/ ${escapeHtml(f.unidade)}</span></div>
          </div>
        </div>
        <p style="font-size:13px; color:#334155; margin:8px 0;">${escapeHtml(f.descricao_tecnica || "")}</p>
        <div class="hint" style="margin-bottom:10px;">
          <strong>Medição:</strong> ${escapeHtml(f.regras_medicao || "—")}<br/>
          <strong>Exclusões:</strong> ${escapeHtml(f.exclusoes || "—")}
        </div>
        <div class="table-scroll" style="max-height:36vh;">
          <table>
            <thead>
              <tr><th>Tipo</th><th>Recurso / Origem Real</th><th class="num">Rend.</th><th class="num">P.Unit</th><th class="num">Import.</th></tr>
            </thead>
            <tbody>${linhasHtml}</tbody>
          </table>
        </div>
      `;
    }

    async function saveMoRate(code, tr) {
      const sal = Number(tr.querySelector(".mo-sal-input").value);
      if (isNaN(sal) || sal <= 0) { showToast("Indica um salário base válido (> 0)."); return; }
      const r = await fetch("/api/interno/mo", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
        body: JSON.stringify({ categoria_codigo: code, salario_base_mensal: sal }),
      });
      const res = await r.json().catch(() => ({}));
      if (r.ok) {
        showToast(`${code} atualizado para ${fmtEur(res.custo_hora_real_eur)}/h (${res.fichas_recalculadas} fichas recalculadas!)`);
        loadFichasProprias();
      } else {
        showToast(res.error || "Erro ao guardar taxa de MO.");
      }
    }

    async function saveEqRate(code, tr) {
      const fixo = Number(tr.querySelector(".eq-fixo-input").value);
      if (isNaN(fixo) || fixo < 0) { showToast("Indica um custo fixo válido (>= 0)."); return; }
      const r = await fetch("/api/interno/equipamento", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF_TOKEN },
        body: JSON.stringify({ equip_codigo: code, custo_fixo_mensal_eur: fixo }),
      });
      const res = await r.json().catch(() => ({}));
      if (r.ok) {
        showToast(`${code} atualizado para ${fmtEur(res.custo_hora_real_eur)}/h (${res.fichas_recalculadas} fichas recalculadas!)`);
        loadFichasProprias();
      } else {
        showToast(res.error || "Erro ao guardar taxa de equipamento.");
      }
    }

    function addFichaPropriaToBudget(f) {
      if (!f) return;
      const uid = `fp:${f.ficha_codigo}`;
      const existing = BUDGET.find(x => x.uid === uid);
      if (existing) {
        existing.quantidade = Number(existing.quantidade) + 1;
      } else {
        BUDGET.push({
          uid,
          area_label: "Ficha Própria",
          codigo: f.ficha_codigo,
          titulo: f.titulo,
          unidade: f.unidade || "ud",
          quantidade: 1,
          preco: Number(f.preco_venda_sugerido || f.custo_direto_total || 0),
        });
      }
      saveBudget();
      showToast(`Adicionada Ficha Própria [${f.ficha_codigo}] ao orçamento`);
    }

    function applyIneOnDetail() {
      if (!SELECTED_UID) return;
      const b = document.getElementById("ine-base-sel").value;
      const a = document.getElementById("ine-alvo-sel").value;
      loadDetail(SELECTED_UID, b, a);
    }

    async function quickAdd(uid) {
      const r = await fetch("/api/artigo?uid=" + encodeURIComponent(uid));
      const data = await r.json();
      if (!data || !data.artigo) return;
      addItemToBudget(data);
    }

    function addCurrentToBudget() {
      if (!CURRENT_DETAIL) return;
      addItemToBudget(CURRENT_DETAIL);
    }

    function addItemToBudget(data) {
      const a = data.artigo;
      const hasAdj = data.n_precos_locais > 0 || data.ine;
      const unitPrice = hasAdj ? data.preco_recalculado : (data.preco_ref || 0);
      const existing = BUDGET.find(x => x.uid === a.uid);
      if (existing) {
        existing.quantidade = Number(existing.quantidade) + 1;
      } else {
        BUDGET.push({
          uid: a.uid,
          area_label: data.area_label,
          codigo: a.codigo,
          titulo: a.titulo,
          unidade: a.unidade || "ud",
          quantidade: 1,
          preco: Number(unitPrice || 0),
        });
      }
      saveBudget();
      showToast(`Adicionado [${a.codigo}] ao orçamento`);
    }

    function saveBudget() {
      localStorage.setItem("orcamento_local_v1", JSON.stringify(BUDGET));
      updateBudgetBadge();
    }

    function updateBudgetBadge() {
      document.getElementById("budget-count").textContent = BUDGET.length;
    }

    function renderBudget() {
      const title = document.getElementById("budget-title").value || "Estimativa Orçamental";
      document.getElementById("print-title").textContent = title;
      const tbody = document.getElementById("budget-tbody");

      if (!BUDGET.length) {
        tbody.innerHTML = `<tr><td colspan="8" class="empty-state">O orçamento ainda está vazio. Vai a <strong>Pesquisar Artigos</strong> e clica em <strong>+ Orçamento</strong>.</td></tr>`;
        document.getElementById("budget-summary").innerHTML = "";
        return;
      }

      tbody.innerHTML = BUDGET.map((item, idx) => {
        const sub = (Number(item.quantidade) || 0) * (Number(item.preco) || 0);
        return `
          <tr>
            <td class="code">${escapeHtml(item.codigo)}</td>
            <td>${escapeHtml(item.area_label)}</td>
            <td>${escapeHtml(item.titulo)}</td>
            <td>${escapeHtml(item.unidade)}</td>
            <td class="num"><input type="number" step="0.1" min="0" value="${item.quantidade}" style="text-align:right; padding:6px 8px;" onchange="updateBudgetItem(${idx}, 'quantidade', this.value)" /></td>
            <td class="num"><input type="number" step="0.01" min="0" value="${item.preco.toFixed(2)}" style="text-align:right; padding:6px 8px;" onchange="updateBudgetItem(${idx}, 'preco', this.value)" /></td>
            <td class="num" style="font-weight:700;">${fmtEur(sub)}</td>
            <td class="no-print"><button class="btn btn-sm btn-danger" onclick="removeBudgetItem(${idx})">✕</button></td>
          </tr>
        `;
      }).join("");

      const direto = BUDGET.reduce((acc, it) => acc + (Number(it.quantidade) || 0) * (Number(it.preco) || 0), 0);
      const marginPct = Number(document.getElementById("budget-margin").value) || 0;
      const comMargem = direto * (1 + marginPct / 100);
      const ivaPct = Number(document.getElementById("budget-iva").value) || 0;
      const valorIva = comMargem * (ivaPct / 100);
      const totalFinal = comMargem + valorIva;

      const nLabel = BUDGET.length === 1 ? "1 artigo" : `${BUDGET.length} artigos`;
      document.getElementById("budget-summary").innerHTML = `
        <div class="summary-tile"><div class="lbl">Custo Direto (${nLabel})</div><div class="val">${fmtEur(direto)}</div></div>
        <div class="summary-tile"><div class="lbl">Subtotal c/ Margem (+${marginPct}%)</div><div class="val">${fmtEur(comMargem)}</div></div>
        <div class="summary-tile"><div class="lbl">IVA (${ivaPct}%)</div><div class="val">${fmtEur(valorIva)}</div></div>
        <div class="summary-tile highlight"><div class="lbl">Total Estimado Final</div><div class="val">${fmtEur(totalFinal)}</div></div>
      `;
    }

    function updateBudgetItem(idx, field, val) {
      BUDGET[idx][field] = Number(val) || 0;
      saveBudget();
      renderBudget();
    }

    function removeBudgetItem(idx) {
      BUDGET.splice(idx, 1);
      saveBudget();
      renderBudget();
    }

    function clearBudget() {
      if (!BUDGET.length) return;
      if (!confirm("Tens a certeza que queres limpar todos os artigos do orçamento?")) return;
      BUDGET = [];
      saveBudget();
      renderBudget();
    }

    function exportBudgetCSV() {
      if (!BUDGET.length) { showToast("Adiciona primeiro alguns artigos."); return; }
      const marginPct = Number(document.getElementById("budget-margin").value) || 0;
      const ivaPct = Number(document.getElementById("budget-iva").value) || 0;
      const sep = ";";
      const numPT = v => Number(v || 0).toFixed(2).replace(".", ",");
      const sanitizeCsv = s => {
        const str = String(s || "");
        return /^[=+\-@\t\r]/.test(str) ? "'" + str : str;
      };
      const esc = s => '"' + sanitizeCsv(s).replace(/"/g, '""') + '"';

      const lines = [
        ["Codigo", "Area", "Descricao", "Unidade", "Quantidade", "Preco Unitario (EUR)", "Subtotal (EUR)"].join(sep)
      ];
      let direto = 0;
      BUDGET.forEach(it => {
        const sub = (Number(it.quantidade) || 0) * (Number(it.preco) || 0);
        direto += sub;
        lines.push([
          esc(it.codigo), esc(it.area_label), esc(it.titulo), esc(it.unidade),
          numPT(it.quantidade), numPT(it.preco), numPT(sub)
        ].join(sep));
      });
      const comMargem = direto * (1 + marginPct / 100);
      const totalFinal = comMargem * (1 + ivaPct / 100);
      lines.push("");
      lines.push(["", "", "", "", "", esc("Custo Direto"), numPT(direto)].join(sep));
      lines.push(["", "", "", "", "", esc(`Com Margem (+${marginPct}%)`), numPT(comMargem)].join(sep));
      lines.push(["", "", "", "", "", esc(`Total c/ IVA (${ivaPct}%)`), numPT(totalFinal)].join(sep));

      const blob = new Blob(["\uFEFF" + lines.join("\r\n")], { type: "text/csv;charset=utf-8;" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      const slug = (document.getElementById("budget-title").value || "estimativa").toLowerCase().replace(/[^a-z0-9]+/g, "_");
      a.download = `${slug}.csv`;
      a.click();
      showToast("Ficheiro CSV (Excel) exportado!");
    }

    async function loadUnitarios() {
      const q = document.getElementById("unit-q").value.trim();
      const tipo = document.getElementById("unit-tipo").value;
      const params = new URLSearchParams({ q, tipo, limit: 80 });
      const r = await fetch("/api/unitarios?" + params.toString());
      const rows = await r.json();
      const tbody = document.getElementById("unitarios-tbody");

      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="9" class="empty-state">Sem recursos encontrados.</td></tr>`;
        return;
      }

      tbody.innerHTML = rows.map(u => {
        const locVal = u.preco_local !== null && u.preco_local !== undefined ? Number(u.preco_local).toFixed(2) : "";
        const fornVal = u.fornecedor || "";
        return `
          <tr data-code="${escapeHtml(u.unitario_codigo)}">
            <td class="code">${escapeHtml(u.unitario_codigo)}</td>
            <td><span class="pill pill-${safeClassToken(u.tipo || 'outro')}">${escapeHtml(formatTipo(u.tipo))}</span></td>
            <td>${escapeHtml(u.descricao || "")}</td>
            <td>${escapeHtml(u.unidade || "")}</td>
            <td class="num"><strong>${u.n_artigos}</strong></td>
            <td class="num">${fmtEur(u.preco_ref)}</td>
            <td><input type="number" step="0.01" min="0" class="pl-val-input" value="${locVal}" placeholder="Ref." style="padding:5px 7px; font-size:13px;" /></td>
            <td><input type="text" class="pl-forn-input" value="${escapeHtml(fornVal)}" placeholder="Ex: Viseu" style="padding:5px 7px; font-size:13px;" /></td>
            <td style="white-space:nowrap;">
              <button class="btn btn-sm btn-primary" data-action="save-local">Guardar</button>
              ${locVal !== "" ? `<button class="btn btn-sm btn-danger" data-action="delete-local">✕</button>` : ""}
            </td>
          </tr>
        `;
      }).join("");
    }

    async function saveLocalPrice(code, tr) {
      const val = tr.querySelector(".pl-val-input").value;
      const forn = tr.querySelector(".pl-forn-input").value;
      if (!val || isNaN(Number(val)) || Number(val) < 0) { showToast("Indica um preço numérico válido (>= 0)."); return; }
      const r = await fetch("/api/precos_locais", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": CSRF_TOKEN,
        },
        body: JSON.stringify({ unitario_codigo: code, preco_local: Number(val), fornecedor: forn }),
      });
      if (r.ok) {
        showToast(`Preço local guardado para ${code}`);
        init();
        loadUnitarios();
        if (SELECTED_UID) loadDetail(SELECTED_UID);
      } else {
        const err = await r.json().catch(() => ({}));
        showToast(err.error || "Erro ao guardar preço local.");
      }
    }

    async function deleteLocalPrice(code) {
      const r = await fetch("/api/precos_locais?codigo=" + encodeURIComponent(code), {
        method: "DELETE",
        headers: { "X-CSRF-Token": CSRF_TOKEN },
      });
      if (r.ok) {
        showToast(`Preço local removido (${code})`);
        init();
        loadUnitarios();
        if (SELECTED_UID) loadDetail(SELECTED_UID);
      } else {
        const err = await r.json().catch(() => ({}));
        showToast(err.error || "Erro ao remover preço local.");
      }
    }

    async function loadStatusDashboard() {
      const r = await fetch("/api/status");
      const s = await r.json();

      document.getElementById("status-kpis").innerHTML = `
        <div class="summary-tile highlight"><div class="lbl">Total de Unidades de Obra</div><div class="val">${s.total_artigos.toLocaleString("pt-PT")}</div></div>
        <div class="summary-tile"><div class="lbl">Linhas de Decomposição</div><div class="val">${s.total_decomposicao.toLocaleString("pt-PT")}</div></div>
        <div class="summary-tile"><div class="lbl">Recursos Unitários Únicos</div><div class="val">${s.total_unitarios.toLocaleString("pt-PT")}</div></div>
        <div class="summary-tile"><div class="lbl">Preços Locais (Viseu)</div><div class="val">${s.total_locais}</div></div>
        <div class="summary-tile"><div class="lbl">Tamanho da BD</div><div class="val">${fmtNum(s.db_size_mb, 1)} MB</div></div>
      `;

      const maxA = Math.max(1, ...s.areas.map(a => a.count));
      document.getElementById("status-areas-tbody").innerHTML = s.areas.map(a => {
        const pct = Math.round((a.count / maxA) * 100);
        return `
          <tr>
            <td><span class="pill ${areaPillClass(a.area)}">${escapeHtml(a.label)}</span></td>
            <td class="num"><strong>${a.count.toLocaleString("pt-PT")}</strong></td>
            <td>
              <div style="background:#e2e8f0; height:10px; border-radius:999px; overflow:hidden;">
                <div style="background:#2563eb; width:${pct}%; height:100%;"></div>
              </div>
            </td>
          </tr>
        `;
      }).join("");

      if (s.wayback && s.wayback.groups && s.wayback.groups.length) {
        const wb = s.wayback;
        const pctTot = wb.total_util ? Math.round((wb.done_util / wb.total_util) * 100) : 0;
        const rowsHtml = wb.groups.map(g => {
          const util = g.total - g.skipped;
          const done = g.ok + g.no_clean;
          const pct = util ? Math.round((done / util) * 100) : 100;
          return `
            <tr>
              <td><strong>${escapeHtml(g.label)}</strong></td>
              <td class="num">${g.ok.toLocaleString("pt-PT")}</td>
              <td class="num">${g.fichas_bd.toLocaleString("pt-PT")}</td>
              <td class="num">${g.pending.toLocaleString("pt-PT")}</td>
              <td style="width:120px;">
                <div style="background:#e2e8f0; height:8px; border-radius:999px; overflow:hidden;">
                  <div style="background:${g.pending === 0 ? '#16a34a' : '#f59e0b'}; width:${pct}%; height:100%;"></div>
                </div>
              </td>
            </tr>
          `;
        }).join("");
        document.getElementById("status-wayback-box").innerHTML = `
          <div class="hint" style="margin-bottom:8px;">Progresso útil global: <strong>${pctTot}%</strong> (${wb.done_util.toLocaleString("pt-PT")} / ${wb.total_util.toLocaleString("pt-PT")} páginas úteis · ${wb.skipped} duplicados ignorados)</div>
          <table>
            <thead><tr><th>Grupo</th><th class="num">Guardados</th><th class="num">Fichas BD</th><th class="num">Faltam</th><th>Progresso</th></tr></thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        `;
      } else {
        document.getElementById("status-wayback-box").innerHTML = `<div class="hint">Sem arquivo Wayback indexado.</div>`;
      }

      document.getElementById("status-ine-tbody").innerHTML = (s.ine_recent || []).map(i => `
        <tr>
          <td><strong>${escapeHtml(i.periodo_label)}</strong> <span class="hint">(${i.periodo})</span></td>
          <td class="num">${fmtNum(i.total, 2)}</td>
          <td class="num">${fmtNum(i.materiais, 2)}</td>
          <td class="num">${fmtNum(i.mao_de_obra, 2)}</td>
        </tr>
      `).join("") || `<tr><td colspan="4" class="empty-state">Sem dados INE.</td></tr>`;

      init();
    }

    function escapeHtml(s) {
      return String(s || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    document.getElementById("results-tbody").addEventListener("click", e => {
      const quickBtn = e.target.closest("button[data-action='quick-add']");
      if (quickBtn) {
        e.stopPropagation();
        if (quickBtn.dataset.uid) quickAdd(quickBtn.dataset.uid);
        return;
      }
      const tr = e.target.closest("tr[data-uid]");
      if (tr && tr.dataset.uid) loadDetail(tr.dataset.uid);
    });

    document.getElementById("unitarios-tbody").addEventListener("click", e => {
      const btn = e.target.closest("button[data-action]");
      if (!btn) return;
      const tr = btn.closest("tr[data-code]");
      if (!tr || !tr.dataset.code) return;
      if (btn.dataset.action === "save-local") saveLocalPrice(tr.dataset.code, tr);
      if (btn.dataset.action === "delete-local") deleteLocalPrice(tr.dataset.code);
    });

    document.getElementById("q-input").addEventListener("input", () => {
      clearTimeout(SEARCH_TIMER);
      SEARCH_TIMER = setTimeout(runSearch, 220);
    });
    document.getElementById("q-input").addEventListener("keydown", e => {
      if (e.key === "Enter") { clearTimeout(SEARCH_TIMER); runSearch(); }
    });
    document.getElementById("area-select").addEventListener("change", () => {
      populateChapters();
      runSearch();
    });
    document.getElementById("cap-select").addEventListener("change", runSearch);
    document.getElementById("budget-title").addEventListener("input", () => {
      document.getElementById("print-title").textContent = document.getElementById("budget-title").value;
    });
    document.getElementById("unit-q").addEventListener("keydown", e => {
      if (e.key === "Enter") loadUnitarios();
    });
    document.getElementById("interno-q").addEventListener("keydown", e => {
      if (e.key === "Enter") searchInternoFornecedor();
    });
    document.getElementById("fp-q").addEventListener("keydown", e => {
      if (e.key === "Enter") loadFichasProprias();
    });
    document.getElementById("fp-tbody").addEventListener("click", e => {
      const btn = e.target.closest("button[data-action='add-fp-budget']");
      const tr = e.target.closest("tr[data-fp-code]");
      if (!tr) return;
      if (btn) {
        e.stopPropagation();
        addFichaPropriaToBudget(FICHAS_CACHE[Number(tr.dataset.fpIdx)]);
        return;
      }
      loadFichaDetail(tr.dataset.fpCode);
    });
    document.getElementById("fp-detail-panel").addEventListener("click", e => {
      const btn = e.target.closest("button[data-action='add-fp-detail']");
      if (!btn) return;
      const f = FICHAS_CACHE.find(x => x.ficha_codigo === btn.dataset.fpCode);
      addFichaPropriaToBudget(f);
    });
    document.getElementById("fp-mo-tbody").addEventListener("click", e => {
      const btn = e.target.closest("button[data-action='save-mo']");
      if (!btn) return;
      const tr = btn.closest("tr[data-mo-code]");
      if (tr) saveMoRate(tr.dataset.moCode, tr);
    });
    document.getElementById("fp-eq-tbody").addEventListener("click", e => {
      const btn = e.target.closest("button[data-action='save-eq']");
      if (!btn) return;
      const tr = btn.closest("tr[data-eq-code]");
      if (tr) saveEqRate(tr.dataset.eqCode, tr);
    });
    document.getElementById("interno-forn-tbody").addEventListener("click", e => {
      const btn = e.target.closest("button[data-action='add-interno-budget']");
      if (!btn) return;
      const tr = btn.closest("tr[data-interno-idx]");
      if (!tr) return;
      const row = LAST_INTERNO_ROWS[Number(tr.dataset.internoIdx)];
      if (!row) return;
      const uid = `interno:${row.fonte}:${row.codigo}:${row.fornecedor}`;
      const existing = BUDGET.find(x => x.uid === uid);
      if (existing) {
        existing.quantidade = Number(existing.quantidade) + 1;
      } else {
        BUDGET.push({
          uid,
          area_label: `${row.fonte} (${row.fornecedor})`,
          codigo: row.codigo || "INT",
          titulo: row.descricao,
          unidade: row.unidade || "ud",
          quantidade: 1,
          preco: Number(row.preco_ine || row.ultimo_preco_hist || 0),
        });
      }
      saveBudget();
      showToast(`Adicionado preço real de ${row.fornecedor} ao orçamento`);
    });

    init();
  </script>
</body>
</html>
"""


class PrecosServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        db_path: Path = DB_PATH,
        interno_db_path: Path = INTERNO_DB_PATH,
    ):
        super().__init__(server_address, RequestHandlerClass)
        self.db_path = Path(db_path)
        self.interno_db_path = Path(interno_db_path)
        self.csrf_token = secrets.token_urlsafe(32)


class PrecosHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        logger.debug("%s - %s", self.address_string(), format % args)

    def _db_path(self) -> Path:
        return getattr(self.server, "db_path", DB_PATH)

    def _interno_db_path(self) -> Path:
        return getattr(self.server, "interno_db_path", INTERNO_DB_PATH)

    def _csrf_token(self) -> str:
        return getattr(self.server, "csrf_token", "")

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_port
        return {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}

    def _check_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self._allowed_hosts():
            self._send_json({"error": "Host header inválido"}, status=403)
            return False
        return True

    def _check_csrf_and_origin(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip().lower()
        port = self.server.server_port
        allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        if origin and origin not in allowed_origins:
            self._send_json({"error": "Origin não permitido"}, status=403)
            return False
        expected = self._csrf_token()
        provided = (self.headers.get("X-CSRF-Token") or "").strip()
        if expected and not secrets.compare_digest(provided, expected):
            self._send_json({"error": "Token CSRF inválido ou em falta"}, status=403)
            return False
        return True

    def _send_security_headers(self, is_html: bool = False):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if is_html:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            )
        else:
            self.send_header("Cache-Control", "no-store")

    def _drain_unread_body(self, max_drain: int = 262144) -> None:
        """Discard small unread POST bodies before responding so Windows TCP does not send RST."""
        if getattr(self, "_body_read", False) or self.command != "POST":
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return
        to_read = min(max(length, 0), max_drain)
        remaining = to_read
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 8192))
            if not chunk:
                break
            remaining -= len(chunk)
        self._body_read = True

    def _send_json(self, payload, status=200):
        if status >= 400:
            self._drain_unread_body()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self._send_security_headers(is_html=False)
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_html(self, html: str, status=200):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers(is_html=True)
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _parse_int_param(qs: dict, key: str, default: int, min_val: int, max_val: int) -> int | None:
        raw = qs.get(key, [str(default)])[0]
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return None
        return max(min_val, min(val, max_val))

    def do_GET(self):
        if not self._check_host():
            return
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        db_path = self._db_path()

        if parsed.path in ("/", "/index.html"):
            self._send_html(HTML_PAGE.replace("__CSRF_TOKEN__", self._csrf_token()))
            return

        if parsed.path == "/api/meta":
            with get_connection(db_path) as conn:
                total_artigos = conn.execute("SELECT COUNT(*) AS n FROM artigos").fetchone()["n"]
                total_unitarios = conn.execute(
                    "SELECT COUNT(DISTINCT unitario_codigo) AS n FROM decomposicao WHERE unitario_codigo != ''"
                ).fetchone()["n"]
                total_locais = conn.execute("SELECT COUNT(*) AS n FROM precos_locais").fetchone()["n"]
                areas = [
                    {"area": r["area"], "label": format_area(r["area"]), "count": r["n"]}
                    for r in conn.execute("SELECT area, COUNT(*) AS n FROM artigos GROUP BY area ORDER BY n DESC").fetchall()
                ]
                chapters = [
                    {"area": r["area"], "capitulo": r["capitulo"], "count": r["n"]}
                    for r in conn.execute(
                        "SELECT area, capitulo, COUNT(*) AS n FROM artigos WHERE capitulo IS NOT NULL GROUP BY area, capitulo ORDER BY capitulo"
                    ).fetchall()
                ]
                ine_periods = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT periodo, periodo_label, total, materiais, mao_de_obra FROM indices_ine ORDER BY periodo DESC LIMIT 72"
                    ).fetchall()
                ]
            self._send_json(
                {
                    "total_artigos": total_artigos,
                    "total_unitarios": total_unitarios,
                    "total_locais": total_locais,
                    "areas": areas,
                    "chapters": chapters,
                    "ine_periods": ine_periods,
                    "last_ine": ine_periods[0] if ine_periods else None,
                }
            )
            return

        if parsed.path == "/api/status":
            with get_connection(db_path) as conn:
                total_artigos = conn.execute("SELECT COUNT(*) AS n FROM artigos").fetchone()["n"]
                total_decomp = conn.execute("SELECT COUNT(*) AS n FROM decomposicao").fetchone()["n"]
                total_unitarios = conn.execute(
                    "SELECT COUNT(DISTINCT unitario_codigo) AS n FROM decomposicao WHERE unitario_codigo != ''"
                ).fetchone()["n"]
                total_locais = conn.execute("SELECT COUNT(*) AS n FROM precos_locais").fetchone()["n"]
                areas = [
                    {"area": r["area"], "label": format_area(r["area"]), "count": r["n"]}
                    for r in conn.execute("SELECT area, COUNT(*) AS n FROM artigos GROUP BY area ORDER BY n DESC").fetchall()
                ]
                ine_recent = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT periodo, periodo_label, total, materiais, mao_de_obra FROM indices_ine ORDER BY periodo DESC LIMIT 12"
                    ).fetchall()
                ]

            wb_summary = None
            if WAYBACK_INDEX_PATH.exists():
                try:
                    wb_items = json.loads(WAYBACK_INDEX_PATH.read_text(encoding="utf-8")).get("items", {})
                    labels = {
                        "1_docs": "1. Documentos (PDF/Excel)",
                        "2_projetos": "2. Projetos & Tabelas",
                        "3_fichas": "3. Fichas de Rendimento",
                        "4a_fichas_extra": "4a. Fichas Extra",
                        "4b_tabelas_precos": "4b. Tabelas de Preços",
                        "4c_guias_tecnicos": "4c. Guias & Artigos",
                    }
                    by_g = {}
                    total_util = 0
                    done_util = 0
                    skipped_tot = 0
                    for v in wb_items.values():
                        g = v.get("grupo", "outros")
                        st = v.get("status", "pending")
                        if st == "skipped":
                            skipped_tot += 1
                            continue
                        total_util += 1
                        if st in ("ok", "no_clean_snapshot", "failed"):
                            done_util += 1
                        slot = by_g.setdefault(
                            g,
                            {"grupo": g, "label": labels.get(g, g), "total": 0, "ok": 0, "fichas_bd": 0, "no_clean": 0, "skipped": 0, "pending": 0},
                        )
                        slot["total"] += 1
                        if st == "ok":
                            slot["ok"] += 1
                        elif st in ("no_clean_snapshot", "failed"):
                            slot["no_clean"] += 1
                        else:
                            slot["pending"] += 1
                        if v.get("artigo_codigo"):
                            slot["fichas_bd"] += 1
                    wb_summary = {
                        "total_util": total_util,
                        "done_util": done_util,
                        "skipped": skipped_tot,
                        "groups": [by_g[k] for k in sorted(by_g.keys())],
                    }
                except Exception:
                    wb_summary = None

            db_size_mb = round(db_path.stat().st_size / (1024 * 1024), 2) if db_path.exists() else 0.0
            self._send_json(
                {
                    "total_artigos": total_artigos,
                    "total_decomposicao": total_decomp,
                    "total_unitarios": total_unitarios,
                    "total_locais": total_locais,
                    "db_size_mb": db_size_mb,
                    "areas": areas,
                    "ine_recent": ine_recent,
                    "wayback": wb_summary,
                }
            )
            return

        if parsed.path == "/api/search":
            q = qs.get("q", [""])[0]
            area = qs.get("area", [""])[0] or None
            capitulo = qs.get("capitulo", [""])[0] or None
            limit = self._parse_int_param(qs, "limit", 60, 1, 200)
            if limit is None:
                self._send_json({"error": "Parâmetro 'limit' inválido"}, status=400)
                return
            self._send_json(query_artigos(q, area, capitulo, limit, db_path=db_path))
            return

        if parsed.path == "/api/artigo":
            uid = qs.get("uid", [""])[0]
            ine_base = qs.get("ine_base", [""])[0] or None
            ine_alvo = qs.get("ine_alvo", [""])[0] or None
            with get_connection(db_path) as conn:
                res = recalcular_artigo(conn, uid, periodo_base=ine_base, periodo_alvo=ine_alvo)
            if not res:
                self._send_json({"error": "Artigo não encontrado"}, status=404)
                return
            res["area_label"] = format_area(res["artigo"]["area"])
            self._send_json(res)
            return

        if parsed.path == "/api/unitarios":
            q = qs.get("q", [""])[0].strip()
            tipo = qs.get("tipo", [""])[0].strip() or None
            limit = self._parse_int_param(qs, "limit", 80, 1, 200)
            if limit is None:
                self._send_json({"error": "Parâmetro 'limit' inválido"}, status=400)
                return
            with get_connection(db_path) as conn:
                where = []
                params: list = []
                if q:
                    where.append("(unitario_codigo LIKE ? OR descricao LIKE ?)")
                    like = f"%{q}%"
                    params.extend([like, like])
                if tipo:
                    where.append("tipo = ?")
                    params.append(tipo)
                sql = "SELECT * FROM v_unitarios"
                if where:
                    sql += " WHERE " + " AND ".join(where)
                sql += " ORDER BY (preco_local IS NOT NULL) DESC, n_artigos DESC LIMIT ?"
                params.append(limit)
                rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            self._send_json(rows)
            return

        if parsed.path == "/api/audit_locais":
            codigo = qs.get("codigo", [""])[0].strip() or None
            limit = self._parse_int_param(qs, "limit", 50, 1, 500)
            if limit is None:
                self._send_json({"error": "Parâmetro 'limit' inválido"}, status=400)
                return
            with get_connection(db_path) as conn:
                rows = get_precos_locais_audit(conn, codigo=codigo, limit=limit)
            self._send_json(rows)
            return

        if parsed.path == "/api/interno/resumo":
            self._send_json(query_interno_resumo(self._interno_db_path()))
            return

        if parsed.path == "/api/interno/melhor_fornecedor":
            q = qs.get("q", [""])[0].strip()
            limit = self._parse_int_param(qs, "limit", 60, 1, 200)
            if limit is None:
                self._send_json({"error": "Parâmetro 'limit' inválido"}, status=400)
                return
            self._send_json(query_melhor_fornecedor(self._interno_db_path(), q=q, limit=limit))
            return

        if parsed.path == "/api/interno/fichas":
            q = qs.get("q", [""])[0].strip()
            cap = qs.get("capitulo", [""])[0].strip()
            origem = qs.get("origem", [""])[0].strip()
            limit = self._parse_int_param(qs, "limit", 150, 1, 500)
            if limit is None:
                self._send_json({"error": "Parâmetro 'limit' inválido"}, status=400)
                return
            self._send_json(query_fichas_proprias(self._interno_db_path(), q=q, capitulo=cap, origem=origem, limit=limit))
            return

        if parsed.path == "/api/interno/ficha":
            codigo = qs.get("codigo", [""])[0].strip()
            if not codigo or len(codigo) > 64:
                self._send_json({"error": "Parâmetro 'codigo' inválido"}, status=400)
                return
            det = query_ficha_propria_detail(self._interno_db_path(), codigo)
            if not det:
                self._send_json({"error": "Ficha própria não encontrada"}, status=404)
                return
            self._send_json(det)
            return

        self._send_json({"error": "Not found"}, status=404)

    def do_POST(self):
        if not self._check_host() or not self._check_csrf_and_origin():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/precos_locais":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json({"error": "Content-Length inválido"}, status=400)
                return
            if length <= 0:
                self._send_json({"error": "Corpo do pedido vazio"}, status=400)
                return
            if length > MAX_POST_BODY_BYTES:
                self._send_json({"error": "Corpo do pedido excede o limite permitido"}, status=413)
                return

            try:
                raw_body = self.rfile.read(length).decode("utf-8")
                self._body_read = True
                data = json.loads(raw_body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "JSON inválido"}, status=400)
                return
            if not isinstance(data, dict):
                self._send_json({"error": "Payload deve ser um objeto JSON"}, status=400)
                return

            code = str(data.get("unitario_codigo") or "").strip()
            if not code or len(code) > 64:
                self._send_json({"error": "unitario_codigo inválido"}, status=400)
                return
            try:
                preco = float(data.get("preco_local"))
            except (TypeError, ValueError):
                self._send_json({"error": "preco_local deve ser numérico"}, status=400)
                return
            if not math.isfinite(preco) or preco < 0:
                self._send_json({"error": "preco_local deve ser finito e >= 0"}, status=400)
                return

            forn = str(data.get("fornecedor") or "").strip()[:120]
            notas = str(data.get("notas") or "").strip()[:500]
            now = datetime.now(timezone.utc).isoformat()
            with get_connection(self._db_path()) as conn:
                conn.execute(
                    """
                    INSERT INTO precos_locais (unitario_codigo, preco_local, fornecedor, notas, atualizado_em)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(unitario_codigo) DO UPDATE SET
                        preco_local=excluded.preco_local,
                        fornecedor=excluded.fornecedor,
                        notas=excluded.notas,
                        atualizado_em=excluded.atualizado_em
                    """,
                    (code, preco, forn, notas, now),
                )
                conn.commit()
            self._send_json({"ok": True})
            return

        if parsed.path in ("/api/interno/mo", "/api/interno/equipamento"):
            from dados_internos.src.compilar_fichas_proprias import (
                calcular_custo_hora_equipamento,
                calcular_custo_hora_mo,
                recalcular_todas_fichas,
            )
            from dados_internos.src.interno_db import get_connection as get_int_conn

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json({"error": "Content-Length inválido"}, status=400)
                return
            if length <= 0 or length > MAX_POST_BODY_BYTES:
                self._send_json({"error": "Corpo do pedido inválido"}, status=413 if length > MAX_POST_BODY_BYTES else 400)
                return
            try:
                raw_body = self.rfile.read(length).decode("utf-8")
                self._body_read = True
                data = json.loads(raw_body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "JSON inválido"}, status=400)
                return
            if not isinstance(data, dict):
                self._send_json({"error": "Payload deve ser um objeto JSON"}, status=400)
                return

            int_path = self._interno_db_path()
            if not int_path.exists():
                self._send_json({"error": "Base interna não encontrada"}, status=404)
                return

            now = datetime.now(timezone.utc).isoformat()
            if parsed.path == "/api/interno/mo":
                code = str(data.get("categoria_codigo") or "").strip()
                try:
                    sal = float(data.get("salario_base_mensal"))
                except (TypeError, ValueError):
                    self._send_json({"error": "salario_base_mensal inválido"}, status=400)
                    return
                if not code or len(code) > 32 or not math.isfinite(sal) or sal <= 0:
                    self._send_json({"error": "Parâmetros MO inválidos"}, status=400)
                    return
                with get_int_conn(int_path) as iconn:
                    cur_row = iconn.execute(
                        "SELECT * FROM custos_horarios_mo WHERE categoria_codigo = ?", (code,)
                    ).fetchone()
                    if not cur_row:
                        self._send_json({"error": "Categoria MO não encontrada"}, status=404)
                        return
                    c_anual, c_hora = calcular_custo_hora_mo(
                        salario_base_mensal=sal,
                        meses_ano=float(cur_row["meses_ano"]),
                        subs_alimentacao_dia=float(cur_row["subs_alimentacao_dia"]),
                        dias_trabalho_ano=float(cur_row["dias_trabalho_ano"]),
                        tsu_pct=float(cur_row["tsu_pct"]),
                        seguro_at_pct=float(cur_row["seguro_at_pct"]),
                        epis_ferramentas_ano=float(cur_row["epis_ferramentas_ano"]),
                        horas_produtivas_ano=float(cur_row["horas_produtivas_ano"]),
                    )
                    iconn.execute(
                        """
                        UPDATE custos_horarios_mo
                        SET salario_base_mensal = ?, custo_anual_empresa_eur = ?, custo_hora_real_eur = ?, atualizado_em = ?
                        WHERE categoria_codigo = ?
                        """,
                        (sal, c_anual, c_hora, now, code),
                    )
                    n_rec = recalcular_todas_fichas(iconn)
                self._send_json({"ok": True, "custo_hora_real_eur": c_hora, "fichas_recalculadas": n_rec})
                return

            # /api/interno/equipamento
            code = str(data.get("equip_codigo") or "").strip()
            try:
                fixo = float(data.get("custo_fixo_mensal_eur"))
            except (TypeError, ValueError):
                self._send_json({"error": "custo_fixo_mensal_eur inválido"}, status=400)
                return
            if not code or len(code) > 32 or not math.isfinite(fixo) or fixo < 0:
                self._send_json({"error": "Parâmetros de equipamento inválidos"}, status=400)
                return
            with get_int_conn(int_path) as iconn:
                cur_row = iconn.execute(
                    "SELECT * FROM custos_horarios_equipamentos WHERE equip_codigo = ?", (code,)
                ).fetchone()
                if not cur_row:
                    self._send_json({"error": "Equipamento não encontrado"}, status=404)
                    return
                c_hora = calcular_custo_hora_equipamento(
                    custo_fixo_mensal_eur=fixo,
                    horas_uteis_mes=float(cur_row["horas_uteis_mes"]),
                    consumo_combustivel_lh=float(cur_row["consumo_combustivel_lh"]),
                    preco_combustivel_l=float(cur_row["preco_combustivel_l"]),
                    manutencao_hora_eur=float(cur_row["manutencao_hora_eur"]),
                )
                iconn.execute(
                    """
                    UPDATE custos_horarios_equipamentos
                    SET custo_fixo_mensal_eur = ?, custo_hora_real_eur = ?, atualizado_em = ?
                    WHERE equip_codigo = ?
                    """,
                    (fixo, c_hora, now, code),
                )
                n_rec = recalcular_todas_fichas(iconn)
            self._send_json({"ok": True, "custo_hora_real_eur": c_hora, "fichas_recalculadas": n_rec})
            return
        self._send_json({"error": "Not found"}, status=404)

    def do_DELETE(self):
        if not self._check_host() or not self._check_csrf_and_origin():
            return
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/precos_locais":
            code = qs.get("codigo", [""])[0].strip()
            if not code or len(code) > 64:
                self._send_json({"error": "Parâmetro 'codigo' inválido"}, status=400)
                return
            with get_connection(self._db_path()) as conn:
                conn.execute("DELETE FROM precos_locais WHERE unitario_codigo = ?", (code,))
                conn.commit()
            self._send_json({"ok": True})
            return

        if parsed.path in ("/api/interno/mo", "/api/interno/equipamento"):
            from dados_internos.src.compilar_fichas_proprias import (
                calcular_custo_hora_equipamento,
                calcular_custo_hora_mo,
                recalcular_todas_fichas,
            )
            from dados_internos.src.interno_db import get_connection as get_int_conn

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json({"error": "Content-Length inválido"}, status=400)
                return
            if length <= 0 or length > MAX_POST_BODY_BYTES:
                self._send_json({"error": "Corpo do pedido inválido"}, status=413 if length > MAX_POST_BODY_BYTES else 400)
                return
            try:
                raw_body = self.rfile.read(length).decode("utf-8")
                self._body_read = True
                data = json.loads(raw_body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "JSON inválido"}, status=400)
                return
            if not isinstance(data, dict):
                self._send_json({"error": "Payload deve ser um objeto JSON"}, status=400)
                return

            int_path = self._interno_db_path()
            if not int_path.exists():
                self._send_json({"error": "Base interna não encontrada"}, status=404)
                return

            now = datetime.now(timezone.utc).isoformat()
            if parsed.path == "/api/interno/mo":
                code = str(data.get("categoria_codigo") or "").strip()
                try:
                    sal = float(data.get("salario_base_mensal"))
                except (TypeError, ValueError):
                    self._send_json({"error": "salario_base_mensal inválido"}, status=400)
                    return
                if not code or len(code) > 32 or not math.isfinite(sal) or sal <= 0:
                    self._send_json({"error": "Parâmetros MO inválidos"}, status=400)
                    return
                with get_int_conn(int_path) as iconn:
                    cur_row = iconn.execute(
                        "SELECT * FROM custos_horarios_mo WHERE categoria_codigo = ?", (code,)
                    ).fetchone()
                    if not cur_row:
                        self._send_json({"error": "Categoria MO não encontrada"}, status=404)
                        return
                    c_anual, c_hora = calcular_custo_hora_mo(
                        salario_base_mensal=sal,
                        meses_ano=float(cur_row["meses_ano"]),
                        subs_alimentacao_dia=float(cur_row["subs_alimentacao_dia"]),
                        dias_trabalho_ano=float(cur_row["dias_trabalho_ano"]),
                        tsu_pct=float(cur_row["tsu_pct"]),
                        seguro_at_pct=float(cur_row["seguro_at_pct"]),
                        epis_ferramentas_ano=float(cur_row["epis_ferramentas_ano"]),
                        horas_produtivas_ano=float(cur_row["horas_produtivas_ano"]),
                    )
                    iconn.execute(
                        """
                        UPDATE custos_horarios_mo
                        SET salario_base_mensal = ?, custo_anual_empresa_eur = ?, custo_hora_real_eur = ?, atualizado_em = ?
                        WHERE categoria_codigo = ?
                        """,
                        (sal, c_anual, c_hora, now, code),
                    )
                    n_rec = recalcular_todas_fichas(iconn)
                self._send_json({"ok": True, "custo_hora_real_eur": c_hora, "fichas_recalculadas": n_rec})
                return

            # /api/interno/equipamento
            code = str(data.get("equip_codigo") or "").strip()
            try:
                fixo = float(data.get("custo_fixo_mensal_eur"))
            except (TypeError, ValueError):
                self._send_json({"error": "custo_fixo_mensal_eur inválido"}, status=400)
                return
            if not code or len(code) > 32 or not math.isfinite(fixo) or fixo < 0:
                self._send_json({"error": "Parâmetros de equipamento inválidos"}, status=400)
                return
            with get_int_conn(int_path) as iconn:
                cur_row = iconn.execute(
                    "SELECT * FROM custos_horarios_equipamentos WHERE equip_codigo = ?", (code,)
                ).fetchone()
                if not cur_row:
                    self._send_json({"error": "Equipamento não encontrado"}, status=404)
                    return
                c_hora = calcular_custo_hora_equipamento(
                    custo_fixo_mensal_eur=fixo,
                    horas_uteis_mes=float(cur_row["horas_uteis_mes"]),
                    consumo_combustivel_lh=float(cur_row["consumo_combustivel_lh"]),
                    preco_combustivel_l=float(cur_row["preco_combustivel_l"]),
                    manutencao_hora_eur=float(cur_row["manutencao_hora_eur"]),
                )
                iconn.execute(
                    """
                    UPDATE custos_horarios_equipamentos
                    SET custo_fixo_mensal_eur = ?, custo_hora_real_eur = ?, atualizado_em = ?
                    WHERE equip_codigo = ?
                    """,
                    (fixo, c_hora, now, code),
                )
                n_rec = recalcular_todas_fichas(iconn)
            self._send_json({"ok": True, "custo_hora_real_eur": c_hora, "fichas_recalculadas": n_rec})
            return
        self._send_json({"error": "Not found"}, status=404)


def pick_port(preferred: int) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return preferred


def main():
    parser = argparse.ArgumentParser(description="Interface Web Local da Base de Dados de Preços")
    parser.add_argument("--port", type=int, default=8765, help="Porta HTTP local (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Não abrir o navegador automaticamente")
    args = parser.parse_args()

    init_db()
    port = pick_port(args.port)
    url = f"http://127.0.0.1:{port}"
    server = PrecosServer(("127.0.0.1", port), PrecosHandler, db_path=DB_PATH)

    print("=" * 64)
    print("  Base de Dados de Preços — Interface Web Local")
    print(f"  Endereço: {url}")
    print("  Mantém esta janela aberta enquanto utilizares a aplicação.")
    print("  Para fechar, fecha esta janela ou prime Ctrl+C.")
    print("=" * 64)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor encerrado.")


if __name__ == "__main__":
    main()
