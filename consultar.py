import argparse
from db import AREAS, get_connection, init_db, recalcular_artigo


def format_area(area: str) -> str:
    if area in AREAS:
        return AREAS[area]
    if area.startswith("bc3_"):
        return "BC3: " + area[4:].replace("_", " ").title()
    return area


def search_artigos(query: str, area: str | None = None, limit: int = 20):
    with get_connection() as conn:
        if area:
            rows = conn.execute(
                """
                SELECT a.area, a.codigo, a.titulo, a.unidade, a.preco, a.capitulo, a.subcapitulo
                FROM artigos_fts f
                JOIN artigos a ON a.rowid = f.rowid
                WHERE artigos_fts MATCH ? AND a.area = ?
                ORDER BY bm25(artigos_fts, 0.5, 10.0, 10.0, 1.0, 3.0, 2.0, 1.5)
                LIMIT ?
                """,
                (query, area, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT a.area, a.codigo, a.titulo, a.unidade, a.preco, a.capitulo, a.subcapitulo
                FROM artigos_fts f
                JOIN artigos a ON a.rowid = f.rowid
                WHERE artigos_fts MATCH ?
                ORDER BY bm25(artigos_fts, 0.5, 10.0, 10.0, 1.0, 3.0, 2.0, 1.5)
                LIMIT ?
                """,
                (query, limit),
            ).fetchall()

    if not rows:
        print(f"Sem resultados para: {query}")
        return

    print(f"{'Área':<16} {'Código':<10} {'Preço':>10} {'Ud':<6} {'Título'}  [Capítulo > Subcapítulo]")
    print("-" * 115)
    for r in rows:
        preco_str = f"{r['preco']:.2f}€" if r["preco"] is not None else "N/D"
        area_lbl = format_area(r["area"])
        caminho_curto = " > ".join(p for p in [r["capitulo"], r["subcapitulo"]] if p)
        print(
            f"{area_lbl:<16} {r['codigo']:<10} {preco_str:>10} {(r['unidade'] or ''):<6} "
            f"{r['titulo']}  [{caminho_curto}]"
        )


def search_unitarios(query: str, limit: int = 20):
    like = f"%{query}%"
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM v_unitarios
            WHERE unitario_codigo LIKE ? OR descricao LIKE ? OR tipo LIKE ?
            ORDER BY n_artigos DESC
            LIMIT ?
            """,
            (like, like, like, limit),
        ).fetchall()

    if not rows:
        print(f"Sem recursos unitários encontrados para: {query}")
        return

    print(f"{'Código':<14} {'Tipo':<13} {'Ud':<5} {'Ref.':>8} {'Local':>8} {'Artigos':>8}  Descrição")
    print("-" * 110)
    for r in rows:
        ref_s = f"{r['preco_ref']:.2f}€" if r["preco_ref"] is not None else "N/D"
        loc_s = f"{r['preco_local']:.2f}€" if r["preco_local"] is not None else "—"
        print(
            f"{r['unitario_codigo']:<14} {(r['tipo'] or ''):<13} {(r['unidade'] or ''):<5} "
            f"{ref_s:>8} {loc_s:>8} {r['n_artigos']:>8}  {r['descricao']}"
        )


def show_codigo(
    codigo: str,
    area: str | None = None,
    ine_periodos: tuple[str, str] | None = None,
):
    with get_connection() as conn:
        if area:
            arts = conn.execute(
                "SELECT * FROM artigos WHERE UPPER(codigo) = UPPER(?) AND area = ?",
                (codigo, area),
            ).fetchall()
        else:
            arts = conn.execute(
                "SELECT * FROM artigos WHERE UPPER(codigo) = UPPER(?) ORDER BY area",
                (codigo,),
            ).fetchall()

        if not arts:
            print(f"Artigo '{codigo}' não encontrado na base de dados.")
            return

        p_base, p_alvo = ine_periodos if ine_periodos else (None, None)

        for art in arts:
            res = recalcular_artigo(conn, art["uid"], periodo_base=p_base, periodo_alvo=p_alvo)
            area_lbl = format_area(art["area"])
            caminho = " > ".join(p for p in [art["capitulo"], art["subcapitulo"], art["subsubcapitulo"]] if p)

            print(f"\n[{art['codigo']}] {art['titulo']}  ({area_lbl})")
            print(f"Caminho:   {caminho}")
            if art["preco"] is not None:
                print(f"Preço ref: {art['preco']:.2f}€ / {art['unidade']}")
            else:
                print("Preço ref: N/D")

            usou_ajuste = res and (res["n_precos_locais"] > 0 or res["ine"] is not None)
            if usou_ajuste:
                detalhes = []
                if res["n_precos_locais"] > 0:
                    detalhes.append(f"{res['n_precos_locais']} preço(s) local(is)")
                if res["ine"]:
                    detalhes.append(f"INE {res['ine']['periodo_base']}->{res['ine']['periodo_alvo']}")
                dif = (
                    ((res["preco_recalculado"] / art["preco"]) - 1.0) * 100.0
                    if art["preco"]
                    else 0.0
                )
                print(
                    f"Recalc.:   {res['preco_recalculado']:.2f}€ / {art['unidade']}  "
                    f"({dif:+.1f}% | {', '.join(detalhes)})"
                )
            elif ine_periodos:
                print(
                    f"Aviso:     Período INE ({p_base} ou {p_alvo}) não encontrado. "
                    "Corre: python indices_ine.py --atualizar"
                )

            print(f"URL:       {art['url']}")
            print(f"Descrição: {art['descricao']}\n")

            linhas = res["linhas"] if res else []
            if linhas:
                if usou_ajuste:
                    print(f"{'Unitário':<14} {'Tipo':<14} {'Ud':<5} {'Rend.':>8} {'P.Efet':>9} {'Import.':>9} {'Origem':<16} Descrição")
                    print("-" * 120)
                    for d in linhas:
                        print(
                            f"{d['unitario_codigo']:<14} {d['tipo']:<14} {d['unidade']:<5} "
                            f"{d['rendimento']:>8.3f} {d['preco_efetivo']:>9.2f} {d['importancia']:>9.2f} "
                            f"{d['origem']:<16} {d['descricao']}"
                        )
                else:
                    print(f"{'Unitário':<14} {'Tipo':<14} {'Ud':<5} {'Rend.':>8} {'P.Unit':>9} {'Import.':>9}  Descrição")
                    print("-" * 105)
                    for d in linhas:
                        print(
                            f"{d['unitario_codigo']:<14} {d['tipo']:<14} {d['unidade']:<5} "
                            f"{d['rendimento']:>8.3f} {d['preco_ref']:>9.2f} {d['importancia']:>9.2f}  {d['descricao']}"
                        )


def show_stats():
    with get_connection() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM artigos").fetchone()["n"]
        total_d = conn.execute("SELECT COUNT(*) AS n FROM decomposicao").fetchone()["n"]
        unitarios = conn.execute(
            "SELECT COUNT(DISTINCT unitario_codigo) AS n FROM decomposicao WHERE unitario_codigo != ''"
        ).fetchone()["n"]
        n_locais = conn.execute("SELECT COUNT(*) AS n FROM precos_locais").fetchone()["n"]
        n_ine = conn.execute("SELECT COUNT(*) AS n FROM indices_ine").fetchone()["n"]
        last_ine = conn.execute("SELECT * FROM indices_ine ORDER BY periodo DESC LIMIT 1").fetchone()
        areas = conn.execute(
            "SELECT area, COUNT(*) AS n FROM artigos GROUP BY area ORDER BY n DESC"
        ).fetchall()
        caps = conn.execute(
            "SELECT area, capitulo, COUNT(*) AS n FROM artigos GROUP BY area, capitulo ORDER BY area, n DESC"
        ).fetchall()

    print(f"Total de unidades de obra: {total}")
    print(f"Linhas de decomposição:    {total_d}")
    print(f"Preços unitários únicos:   {unitarios}")
    print(f"Preços locais (Viseu):     {n_locais}")
    if last_ine:
        print(
            f"Índices oficiais INE:      {n_ine} meses "
            f"(último: {last_ine['periodo_label']} | Mat={last_ine['materiais']:.2f}, MO={last_ine['mao_de_obra']:.2f})"
        )
    else:
        print(f"Índices oficiais INE:      0 meses (corre: python indices_ine.py --atualizar)")

    print("\nPor área:")
    for a in areas:
        print(f"  {format_area(a['area'])} ({a['area']}): {a['n']} artigos")
    print("\nPor capítulo:")
    current_area = None
    for c in caps:
        if c["area"] != current_area:
            current_area = c["area"]
            print(f"\n  [{format_area(current_area)}]")
        print(f"    {c['capitulo']}: {c['n']} artigos")


def main():
    init_db()
    parser = argparse.ArgumentParser(description="Consultar base de dados local do Motor de Custos AEC")
    parser.add_argument("query", nargs="?", help="Pesquisa por palavras-chave (ex: 'betão limpeza')")
    parser.add_argument("--codigo", help="Ver detalhe e decomposição de um código (ex: CHH005)")
    parser.add_argument("--unitarios", metavar="TERMO", help="Pesquisar recursos unitários simples (materiais, mão de obra, maquinaria)")
    parser.add_argument(
        "--area",
        help="Filtrar por área (ex: obra_nova, reabilitacao, espacos_urbanos, bc3_pladur)",
    )
    parser.add_argument(
        "--ine",
        nargs=2,
        metavar=("BASE", "ALVO"),
        help="Atualizar preço de --codigo com índices oficiais do INE entre dois meses (ex: --ine 2024-01 2026-10)",
    )
    parser.add_argument("--stats", action="store_true", help="Mostrar estatísticas da base de dados")
    parser.add_argument("--limit", type=int, default=20, help="Limite de resultados (default: 20)")
    args = parser.parse_args()

    if args.stats:
        show_stats()
    elif args.unitarios:
        search_unitarios(args.unitarios, args.limit)
    elif args.codigo:
        show_codigo(args.codigo, args.area, tuple(args.ine) if args.ine else None)
    elif args.query:
        search_artigos(args.query, args.area, args.limit)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
