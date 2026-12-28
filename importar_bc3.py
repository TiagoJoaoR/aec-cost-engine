import argparse
import re
import unicodedata
from pathlib import Path

from db import get_connection, init_db, save_artigo


TIPO_FIEBDC = {
    "1": "mao_de_obra",
    "2": "maquinaria",
    "3": "material",
    "4": "residuos",
    "5": "residuos",
}


def slugify(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", norm.lower()).strip("_")
    return slug or "importado"


def parse_bc3_float(val: str) -> float | None:
    if not val:
        return None
    # BC3 may separate multiple price scopes with '\' (e.g., "12.50\13.00")
    first = val.split("\\")[0].strip()
    if not first:
        return None
    # Handle both dot and comma decimal separators
    if "," in first and "." in first:
        first = first.replace(".", "").replace(",", ".")
    elif "," in first:
        first = first.replace(",", ".")
    try:
        return float(first)
    except ValueError:
        return None


def decode_bc3_bytes(raw: bytes) -> str:
    # Try UTF-8 with BOM or strict UTF-8 first
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    # Inspect ~V header in ASCII/latin-1 to check for DOS CP850/CP437 vs ANSI (CP1252)
    head = raw[:512].decode("latin-1", errors="ignore")
    m = re.search(r"~V\|([^~]*)", head)
    if m:
        fields = m.group(1).split("|")
        charset = fields[4].strip().upper() if len(fields) > 4 else ""
        if "850" in charset:
            return raw.decode("cp850", errors="replace")
        if "437" in charset:
            return raw.decode("cp437", errors="replace")
    return raw.decode("cp1252", errors="replace")


def parse_bc3_file(path: Path) -> dict:
    raw = path.read_bytes()
    text = decode_bc3_bytes(raw)

    # Split records starting with '~' at line start (or file start)
    # Normalize line endings first
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    chunks = re.split(r"(?:^|\n)~", text)

    version_info = {}
    concepts: dict[str, dict] = {}
    texts: dict[str, str] = {}
    decompositions: dict[str, list[tuple[str, float, float]]] = {}

    for chunk in chunks:
        if not chunk or "|" not in chunk:
            continue
        rec_type, _, rest = chunk.partition("|")
        rec_type = rec_type.strip().upper()
        fields = rest.split("|")

        if rec_type == "V":
            version_info = {
                "propriedade": fields[0].strip() if len(fields) > 0 else "",
                "versao": fields[1].strip() if len(fields) > 1 else "",
                "programa": fields[2].strip() if len(fields) > 2 else "",
                "cabecalho": fields[3].strip() if len(fields) > 3 else "",
            }

        elif rec_type == "C":
            if len(fields) < 1:
                continue
            raw_code = fields[0].strip()
            if not raw_code:
                continue
            # Multiple alias codes can be separated by '\'
            code = raw_code.split("\\")[0].strip()
            unidade = fields[1].strip() if len(fields) > 1 else ""
            resumen = fields[2].strip() if len(fields) > 2 else ""
            preco = parse_bc3_float(fields[3]) if len(fields) > 3 else None
            tipo_raw = fields[5].strip() if len(fields) > 5 else "0"

            concepts[code] = {
                "codigo": code,
                "unidade": unidade,
                "resumen": resumen,
                "preco": preco,
                "tipo_raw": tipo_raw,
            }

        elif rec_type == "T":
            if len(fields) >= 2:
                code = fields[0].strip().split("\\")[0].strip()
                desc = fields[1].strip()
                if code and desc:
                    texts[code] = re.sub(r"\s+", " ", desc)

        elif rec_type == "D":
            if len(fields) >= 2:
                parent = fields[0].strip().split("\\")[0].strip()
                children_field = fields[1].strip()
                if not parent or not children_field:
                    continue
                tokens = children_field.split("\\")
                children = decompositions.setdefault(parent, [])
                # Triplets: COD_HIJO \ FACTOR \ RENDIMIENTO
                i = 0
                while i + 2 < len(tokens):
                    child_code = tokens[i].strip()
                    factor = parse_bc3_float(tokens[i + 1])
                    rend = parse_bc3_float(tokens[i + 2])
                    if child_code:
                        children.append(
                            (
                                child_code,
                                factor if factor is not None else 1.0,
                                rend if rend is not None else 1.0,
                            )
                        )
                    i += 3

    return {
        "version": version_info,
        "concepts": concepts,
        "texts": texts,
        "decompositions": decompositions,
    }


def build_hierarchy(concepts: dict, decompositions: dict) -> dict[str, tuple[str | None, str | None, str | None]]:
    """Map each item code to (capitulo, subcapitulo, subsubcapitulo) from ## / # nodes."""
    chapter_map: dict[str, tuple[str | None, str | None, str | None]] = {}

    # Find root node(s): ending with '##' or chapter nodes ending with '#' that have no parent
    roots = [c for c in concepts if c.endswith("##")]
    if not roots:
        all_children = {ch for kids in decompositions.values() for ch, _, _ in kids}
        roots = [c for c in decompositions if c.endswith("#") and c not in all_children]

    def walk(node: str, path_titles: list[str], visited: set[str]):
        if node in visited:
            return
        visited.add(node)
        for child_code, _, _ in decompositions.get(node, []):
            c_obj = concepts.get(child_code)
            title = (c_obj["resumen"] if c_obj and c_obj["resumen"] else child_code.rstrip("#")).strip()
            if child_code.endswith("#"):
                walk(child_code, path_titles + [title], visited)
            else:
                cap = path_titles[0] if len(path_titles) > 0 else "Geral"
                subcap = path_titles[1] if len(path_titles) > 1 else None
                subsub = path_titles[2] if len(path_titles) > 2 else None
                if child_code not in chapter_map:
                    chapter_map[child_code] = (cap, subcap, subsub)

    for r in roots:
        if r.endswith("##"):
            walk(r, [], set())
        else:
            r_obj = concepts.get(r)
            title = (r_obj["resumen"] if r_obj and r_obj["resumen"] else r.rstrip("#")).strip()
            walk(r, [title], set())

    return chapter_map


def infer_bc3_tipo(child_code: str, child_concept: dict | None, child_desc: str) -> str:
    if child_concept:
        t = TIPO_FIEBDC.get(child_concept.get("tipo_raw", ""))
        if t:
            return t
    if "%" in child_code or (child_concept and child_concept.get("unidade") == "%"):
        return "custos_diretos"
    desc_low = (child_desc or "").lower()
    if "custos directos" in desc_low or "custos diretos" in desc_low or "costes indirectos" in desc_low:
        return "custos_diretos"
    code_low = child_code.lower()
    if code_low.startswith("mt"):
        return "material"
    if code_low.startswith("mo"):
        return "mao_de_obra"
    if code_low.startswith("mq"):
        return "maquinaria"
    return "outro"


def extract_articles(parsed: dict, area: str, source_label: str, filename: str) -> list[tuple[dict, list[dict]]]:
    concepts = parsed["concepts"]
    texts = parsed["texts"]
    decompositions = parsed["decompositions"]
    chapter_map = build_hierarchy(concepts, decompositions)

    # Decide which non-chapter codes are "unidades de obra" (partidas):
    # 1. Anything attached under a chapter (#) in chapter_map, OR
    # 2. Any non-chapter concept that has its own breakdown (~D), OR
    # 3. Fallback: if the BC3 has no hierarchy and no ~D, import all non-chapter concepts with price > 0.
    partida_codes = set(chapter_map.keys())
    for parent in decompositions:
        if not parent.endswith("#") and parent in concepts:
            # Exclude auxiliary resources that are only children of partidas if they have tipo 1/2/3
            t = concepts[parent].get("tipo_raw", "0")
            if t in ("0", ""):
                partida_codes.add(parent)

    if not partida_codes:
        partida_codes = {
            c for c, obj in concepts.items()
            if not c.endswith("#") and obj.get("preco") is not None
        }

    results = []
    for code in sorted(partida_codes):
        c_obj = concepts.get(code)
        if not c_obj:
            continue

        cap, subcap, subsub = chapter_map.get(code, ("Catálogo BC3", None, None))
        linhas_decomp = []
        subtotal_direto = 0.0

        for child_code, factor, rend in decompositions.get(code, []):
            qty = factor * rend
            ch = concepts.get(child_code)
            ch_desc = (ch["resumen"] if ch and ch["resumen"] else texts.get(child_code, child_code))
            ch_unit = ch["unidade"] if ch else ""
            ch_price = ch["preco"] if ch else None
            is_pct = ch_unit == "%" or child_code.startswith("%")

            ch_tipo = infer_bc3_tipo(child_code, ch, ch_desc)

            if is_pct:
                # Percentage over accumulated direct cost
                base_val = ch_price if (ch_price is not None and ch_price > 0) else subtotal_direto
                # In BC3, percentage rend is often stored as 0.02 (2%) or 2.0
                pct_display = qty * 100.0 if qty < 1.0 else qty
                imp = round(base_val * (pct_display / 100.0), 4)
                linhas_decomp.append(
                    {
                        "unitario_codigo": child_code,
                        "tipo": "custos_diretos",
                        "unidade": "%",
                        "descricao": ch_desc,
                        "rendimento": round(pct_display, 3),
                        "preco_unitario": round(base_val, 2),
                        "importancia": round(imp, 2),
                    }
                )
            else:
                imp = round(qty * ch_price, 4) if ch_price is not None else None
                if imp is not None:
                    subtotal_direto += imp
                linhas_decomp.append(
                    {
                        "unitario_codigo": child_code,
                        "tipo": ch_tipo,
                        "unidade": ch_unit,
                        "descricao": ch_desc,
                        "rendimento": round(qty, 4),
                        "preco_unitario": round(ch_price, 2) if ch_price is not None else None,
                        "importancia": round(imp, 2) if imp is not None else None,
                    }
                )

        preco_final = c_obj["preco"]
        if (preco_final is None or preco_final == 0) and linhas_decomp:
            total_calc = sum(l["importancia"] for l in linhas_decomp if l["importancia"] is not None)
            if total_calc > 0:
                preco_final = round(total_calc, 2)

        artigo = {
            "area": area,
            "codigo": code,
            "titulo": c_obj["resumen"] or code,
            "capitulo": cap,
            "subcapitulo": subcap,
            "subsubcapitulo": subsub,
            "unidade": c_obj["unidade"],
            "preco": round(preco_final, 2) if preco_final is not None else None,
            "descricao": texts.get(code) or c_obj["resumen"] or "",
            "url": f"bc3://{area}/{filename}#{code}",
            "regiao": source_label,
        }
        results.append((artigo, linhas_decomp))

    return results


def remove_area(area: str) -> int:
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM artigos WHERE area = ?", (area,))
        conn.commit()
        return cur.rowcount


def main():
    parser = argparse.ArgumentParser(description="Importar ficheiros FIEBDC-3 (.bc3) para precos.db")
    parser.add_argument("ficheiro", nargs="?", help="Caminho para o ficheiro .bc3 a importar")
    parser.add_argument(
        "--fonte",
        help="Nome curto da fonte/fabricante (ex: pladur, weber, sika). Cria a área 'bc3_<fonte>'.",
    )
    parser.add_argument(
        "--substituir",
        action="store_true",
        help="Apagar previamente artigos existentes desta mesma área antes de importar",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Apenas analisar e mostrar um resumo do .bc3 sem gravar na base de dados",
    )
    parser.add_argument(
        "--remover",
        metavar="AREA",
        help="Remover todos os artigos de uma área BC3 já importada (ex: bc3_pladur)",
    )
    args = parser.parse_args()

    init_db()

    if args.remover:
        if not args.remover.startswith("bc3_"):
            parser.error("Por segurança, --remover só permite apagar áreas importadas que comecem por 'bc3_'.")
        removed = remove_area(args.remover)
        print(f"Removidos {removed} artigos da área '{args.remover}'.")
        return

    if not args.ficheiro:
        parser.error("Indica o caminho para um ficheiro .bc3 (ou usa --remover <area>).")

    bc3_path = Path(args.ficheiro)
    if not bc3_path.exists():
        parser.error(f"Ficheiro não encontrado: {bc3_path}")

    parsed = parse_bc3_file(bc3_path)
    fonte_nome = args.fonte or bc3_path.stem
    area = f"bc3_{slugify(fonte_nome)}"
    prop = parsed["version"].get("propriedade", "")
    source_label = f"BC3: {fonte_nome}" + (f" ({prop})" if prop and prop.lower() not in fonte_nome.lower() else "")

    articles = extract_articles(parsed, area, source_label, bc3_path.name)
    total_decomp = sum(len(d) for _, d in articles)

    print(f"Ficheiro:      {bc3_path.name}")
    print(f"Área destino:  {area}")
    print(f"Fonte:         {source_label}")
    print(f"Conceitos BC3: {len(parsed['concepts'])}")
    print(f"Artigos:       {len(articles)} unidades de obra ({total_decomp} linhas de decomposição)")

    if args.preview:
        print("\n[Modo --preview] Primeiros 10 artigos detetados:")
        for art, decomp in articles[:10]:
            p = f"{art['preco']:.2f}€" if art["preco"] is not None else "N/D"
            print(f"  {art['codigo']:<12} {p:>10} {(art['unidade'] or ''):<6} {art['titulo']}  [{art['capitulo']}] ({len(decomp)} itens)")
        return

    with get_connection() as conn:
        if args.substituir:
            deleted = conn.execute("DELETE FROM artigos WHERE area = ?", (area,)).rowcount
            if deleted:
                print(f"Removidos {deleted} artigos antigos de '{area}'.")
        for art, decomp in articles:
            save_artigo(conn, art, decomp)
        conn.commit()

    print(f"\nImportação concluída! {len(articles)} artigos guardados em precos.db na área '{area}'.")
    print(f"Experimenta pesquisar com: python consultar.py \"<termo>\" --area {area}")


if __name__ == "__main__":
    main()
