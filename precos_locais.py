import argparse
import csv
import math
from datetime import datetime, timezone
from pathlib import Path

from db import DB_PATH, get_connection, get_precos_locais_audit, init_db


def sanitize_csv_cell(val) -> str:
    """Prevent Excel CSV formula injection by prefixing dangerous leading characters."""
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def parse_float(val: str) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace("€", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        num = float(s)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def exportar_top(
    limit: int = 50,
    tipo: str | None = None,
    output: str = "precos_locais_top.csv",
    db_path: Path = DB_PATH,
) -> None:
    with get_connection(db_path) as conn:
        if tipo:
            rows = conn.execute(
                """
                SELECT * FROM v_unitarios
                WHERE tipo = ?
                ORDER BY n_artigos DESC
                LIMIT ?
                """,
                (tipo, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM v_unitarios
                ORDER BY n_artigos DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    out_path = Path(output)
    # UTF-8 with BOM + ';' delimiter so Microsoft Excel in Portugal opens columns and accents cleanly
    with out_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(
            [
                "unitario_codigo",
                "tipo",
                "unidade",
                "descricao",
                "n_artigos",
                "preco_ref",
                "preco_local",
                "fornecedor",
                "notas",
            ]
        )
        for r in rows:
            p_ref = f"{r['preco_ref']:.2f}".replace(".", ",") if r["preco_ref"] is not None else ""
            p_loc = f"{r['preco_local']:.2f}".replace(".", ",") if r["preco_local"] is not None else ""
            writer.writerow(
                [
                    sanitize_csv_cell(r["unitario_codigo"]),
                    sanitize_csv_cell(r["tipo"]),
                    sanitize_csv_cell(r["unidade"]),
                    sanitize_csv_cell(r["descricao"]),
                    r["n_artigos"],
                    p_ref,
                    p_loc,
                    sanitize_csv_cell(r["fornecedor"] or ""),
                    "",
                ]
            )

    print(f"Exportados {len(rows)} recursos unitários mais usados para: {out_path.resolve()}")
    print("Abre o ficheiro no Excel, preenche a coluna 'preco_local' (e 'fornecedor') onde quiseres e importa com:")
    print(f'  python precos_locais.py --importar "{out_path.name}"')


def importar_csv(csv_path: str, db_path: Path = DB_PATH) -> tuple[int, int]:
    path = Path(csv_path)
    if not path.exists():
        print(f"Ficheiro não encontrado: {path}")
        return 0, 0

    raw = path.read_text(encoding="utf-8-sig")
    # Detect ';' vs ',' delimiter automatically
    first_line = raw.splitlines()[0] if raw.splitlines() else ""
    delim = ";" if first_line.count(";") >= first_line.count(",") else ","

    now = datetime.now(timezone.utc).isoformat()
    imported = 0
    skipped = 0
    with get_connection(db_path) as conn:
        reader = csv.DictReader(raw.splitlines(), delimiter=delim)
        for row in reader:
            code = (row.get("unitario_codigo") or "").strip().lstrip("'")
            preco = parse_float(row.get("preco_local") or "")
            if not code or preco is None or preco < 0:
                skipped += 1
                continue
            fornecedor = (row.get("fornecedor") or "").strip().lstrip("'")[:120]
            notas = (row.get("notas") or "").strip().lstrip("'")[:500]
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
                (code, preco, fornecedor, notas, now),
            )
            imported += 1
        conn.commit()

    print(f"Importados {imported} preços locais em precos.db (linhas em branco/inválidas ignoradas: {skipped}).")
    return imported, skipped


def definir_preco(
    codigo: str,
    preco: float,
    fornecedor: str = "",
    notas: str = "",
    db_path: Path = DB_PATH,
) -> None:
    if not math.isfinite(preco) or preco < 0:
        raise ValueError("Preço local deve ser finito e >= 0.")
    now = datetime.now(timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        ref = conn.execute(
            "SELECT descricao, preco_ref, n_artigos FROM v_unitarios WHERE unitario_codigo = ?",
            (codigo,),
        ).fetchone()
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
            (codigo, preco, fornecedor, notas, now),
        )
        conn.commit()

    if ref:
        diff = ((preco / ref["preco_ref"]) - 1.0) * 100.0 if ref["preco_ref"] else 0.0
        print(f"Guardado preço local para [{codigo}]: {preco:.2f}€ (Ref: {ref['preco_ref']:.2f}€, {diff:+.1f}%)")
        print(f"  Descrição: {ref['descricao']}")
        print(f"  Impacto:   recalcula automaticamente {ref['n_artigos']} unidades de obra em precos.db.")
    else:
        print(f"Guardado preço local para [{codigo}]: {preco:.2f}€ (aviso: código ainda não consta em decomposicao).")


def listar_locais() -> None:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT pl.*, v.tipo, v.unidade, v.descricao, v.preco_ref, v.n_artigos
            FROM precos_locais pl
            LEFT JOIN v_unitarios v ON v.unitario_codigo = pl.unitario_codigo
            ORDER BY COALESCE(v.n_artigos, 0) DESC, pl.unitario_codigo
            """
        ).fetchall()

    if not rows:
        print("Ainda não tens preços locais configurados.")
        print("Sugestão: python precos_locais.py --exportar-top 50")
        return

    print(f"\nPreços Locais configurados ({len(rows)}):")
    print(f"{'Código':<14} {'Ref.':>8} {'Local':>8} {'Dif.':>7} {'Artigos':>8} {'Fornecedor':<18} Descrição")
    print("-" * 105)
    for r in rows:
        ref = r["preco_ref"]
        loc = r["preco_local"]
        ref_s = f"{ref:.2f}€" if ref is not None else "N/D"
        dif_s = f"{((loc / ref) - 1) * 100:+.1f}%" if ref else "—"
        n_art = r["n_artigos"] or 0
        desc = (r["descricao"] or "")[:45]
        print(f"{r['unitario_codigo']:<14} {ref_s:>8} {loc:>7.2f}€ {dif_s:>7} {n_art:>8} {(r['fornecedor'] or ''):<18} {desc}")


def remover_preco(codigo: str, db_path: Path = DB_PATH) -> None:
    with get_connection(db_path) as conn:
        n = conn.execute("DELETE FROM precos_locais WHERE unitario_codigo = ?", (codigo,)).rowcount
        conn.commit()
    print(f"Removido preço local de '{codigo}'." if n else f"Código '{codigo}' não estava em precos_locais.")


def listar_historico(codigo: str | None = None, limit: int = 30, db_path: Path = DB_PATH) -> None:
    with get_connection(db_path) as conn:
        rows = get_precos_locais_audit(conn, codigo=codigo, limit=limit)
    if not rows:
        print("Sem registos no histórico de auditoria de preços locais.")
        return
    print(f"\nHistórico de auditoria de preços locais ({len(rows)} registos):")
    print(f"{'Data (UTC)':<24} {'Ação':<8} {'Código':<14} {'Antes':>9} {'Depois':>9}  Fornecedor")
    print("-" * 92)
    for r in rows:
        antes = f"{r['preco_anterior']:.2f}€" if r["preco_anterior"] is not None else "—"
        depois = f"{r['preco_novo']:.2f}€" if r["preco_novo"] is not None else "—"
        forn = r["fornecedor_novo"] if r["fornecedor_novo"] is not None else (r["fornecedor_anterior"] or "")
        print(f"{r['registado_em'][:23]:<24} {r['acao']:<8} {r['unitario_codigo']:<14} {antes:>9} {depois:>9}  {forn}")


def main():
    init_db()
    parser = argparse.ArgumentParser(description="Gerir preços locais reais (ex: Viseu / fornecedores) em precos.db")
    parser.add_argument("--exportar-top", nargs="?", const=50, type=int, metavar="N", help="Exportar os N recursos mais usados para CSV Excel (default: 50)")
    parser.add_argument("--tipo", choices=["material", "mao_de_obra", "maquinaria"], help="Filtrar --exportar-top por tipo")
    parser.add_argument("--saida", default="precos_locais_top.csv", help="Nome do CSV de saída (default: precos_locais_top.csv)")
    parser.add_argument("--importar", metavar="CSV", help="Importar preços locais a partir de um ficheiro CSV")
    parser.add_argument("--definir", nargs=2, metavar=("CODIGO", "PRECO"), help="Definir um preço local diretamente (ex: --definir mo045 22.49)")
    parser.add_argument("--fornecedor", default="", help="Fornecedor/localização (usado com --definir, ex: 'Viseu')")
    parser.add_argument("--notas", default="", help="Notas opcionais (usado com --definir)")
    parser.add_argument("--listar", action="store_true", help="Listar todos os preços locais configurados")
    parser.add_argument("--remover", metavar="CODIGO", help="Remover um preço local específico")
    parser.add_argument("--historico", nargs="?", const="", metavar="CODIGO", help="Ver histórico de auditoria de alterações (opcionalmente filtrado por código)")
    args = parser.parse_args()

    if args.exportar_top is not None:
        exportar_top(args.exportar_top, args.tipo, args.saida)
    elif args.importar:
        importar_csv(args.importar)
    elif args.definir:
        preco = parse_float(args.definir[1])
        if preco is None or preco < 0:
            parser.error("Preço inválido (deve ser numérico >= 0).")
        definir_preco(args.definir[0], preco, args.fornecedor, args.notas)
    elif args.listar:
        listar_locais()
    elif args.remover:
        remover_preco(args.remover)
    elif args.historico is not None:
        listar_historico(args.historico or None)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
