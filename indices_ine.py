import argparse
import re
from datetime import datetime, timezone

import requests

from db import get_connection, init_db

INE_ICCHN_URL = "https://www.ine.pt/ine/json_indicador/pindica.jsp?op=2&varcd=0011748&Dim1=T&lang=PT"

MESES_PT = {
    "janeiro": 1,
    "fevereiro": 2,
    "março": 3,
    "marco": 3,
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


def parse_periodo_pt(label: str) -> str | None:
    """Convert 'Outubro de 2026' -> '2026-10'."""
    m = re.match(r"^\s*([A-Za-zÀ-ÿ]+)\s+de\s+(\d{4})\s*$", label.strip())
    if not m:
        return None
    mes = MESES_PT.get(m.group(1).lower())
    ano = int(m.group(2))
    if not mes:
        return None
    return f"{ano:04d}-{mes:02d}"


def atualizar_indices() -> int:
    print("A descarregar série histórica oficial do INE (ICCHN — Base 2021)...")
    r = requests.get(INE_ICCHN_URL, timeout=60)
    r.raise_for_status()
    payload = r.json()[0]
    dados = payload.get("Dados", {})
    now = datetime.now(timezone.utc).isoformat()

    count = 0
    with get_connection() as conn:
        for label, entries in dados.items():
            periodo = parse_periodo_pt(label)
            if not periodo:
                continue
            vals = {"total": None, "materiais": None, "mao_de_obra": None}
            for e in entries:
                if e.get("geocod") != "PT":
                    continue
                v_raw = e.get("valor")
                try:
                    v = float(v_raw) if v_raw not in (None, "") else None
                except ValueError:
                    v = None
                dim3 = str(e.get("dim_3", ""))
                if dim3 == "T":
                    vals["total"] = v
                elif dim3 == "1":
                    vals["materiais"] = v
                elif dim3 == "2":
                    vals["mao_de_obra"] = v

            if any(v is not None for v in vals.values()):
                conn.execute(
                    """
                    INSERT INTO indices_ine (periodo, periodo_label, total, materiais, mao_de_obra, atualizado_em)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(periodo) DO UPDATE SET
                        periodo_label=excluded.periodo_label,
                        total=excluded.total,
                        materiais=excluded.materiais,
                        mao_de_obra=excluded.mao_de_obra,
                        atualizado_em=excluded.atualizado_em
                    """,
                    (periodo, label, vals["total"], vals["materiais"], vals["mao_de_obra"], now),
                )
                count += 1
        conn.commit()

    print(f"Atualizados {count} meses de índices oficiais do INE (última atualização INE: {payload.get('DataUltimoAtualizacao')}).")
    return count


def listar_indices(n: int = 12) -> None:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM indices_ine ORDER BY periodo DESC LIMIT ?",
            (n,),
        ).fetchall()

    if not rows:
        print("Ainda não existem índices do INE em precos.db. Executa: python indices_ine.py --atualizar")
        return

    print(f"\nÚltimos {len(rows)} meses — INE ICCHN (Base 2021 = 100):")
    print(f"{'Período':<10} {'Mês':<20} {'Total':>9} {'Materiais':>11} {'Mão-de-obra':>12}")
    print("-" * 66)
    for r in rows:
        tot = f"{r['total']:.2f}" if r["total"] is not None else "N/D"
        mat = f"{r['materiais']:.2f}" if r["materiais"] is not None else "N/D"
        mo = f"{r['mao_de_obra']:.2f}" if r["mao_de_obra"] is not None else "N/D"
        print(f"{r['periodo']:<10} {r['periodo_label']:<20} {tot:>9} {mat:>11} {mo:>12}")


def comparar_periodos(p_base: str, p_alvo: str) -> None:
    with get_connection() as conn:
        b = conn.execute("SELECT * FROM indices_ine WHERE periodo = ?", (p_base,)).fetchone()
        a = conn.execute("SELECT * FROM indices_ine WHERE periodo = ?", (p_alvo,)).fetchone()

    if not b or not a:
        print(f"Período não encontrado ({p_base} ou {p_alvo}). Usa o formato AAAA-MM (ex: 2024-01 2026-10).")
        return

    def pct(v_old, v_new):
        return ((v_new / v_old) - 1.0) * 100.0 if v_old and v_new else 0.0

    print(f"\nVariação oficial INE ICCHN: {b['periodo_label']} ({p_base}) -> {a['periodo_label']} ({p_alvo})")
    print("-" * 72)
    print(f"  Total:       {b['total']:>7.2f} -> {a['total']:>7.2f}  ({pct(b['total'], a['total']):+6.2f}%)  [fator x{a['total']/b['total']:.4f}]")
    print(f"  Materiais:   {b['materiais']:>7.2f} -> {a['materiais']:>7.2f}  ({pct(b['materiais'], a['materiais']):+6.2f}%)  [fator x{a['materiais']/b['materiais']:.4f}]")
    print(f"  Mão-de-obra: {b['mao_de_obra']:>7.2f} -> {a['mao_de_obra']:>7.2f}  ({pct(b['mao_de_obra'], a['mao_de_obra']):+6.2f}%)  [fator x{a['mao_de_obra']/b['mao_de_obra']:.4f}]")


def main():
    init_db()
    parser = argparse.ArgumentParser(description="Gerir índices oficiais do INE (ICCHN — Construção Habitação Nova)")
    parser.add_argument("--atualizar", action="store_true", help="Descarregar/atualizar toda a série histórica oficial do INE")
    parser.add_argument("--listar", nargs="?", const=12, type=int, metavar="N", help="Mostrar os últimos N meses (default: 12)")
    parser.add_argument("--comparar", nargs=2, metavar=("BASE", "ALVO"), help="Comparar dois meses (ex: --comparar 2024-01 2026-10)")
    args = parser.parse_args()

    if args.atualizar:
        atualizar_indices()
        listar_indices(6)
    elif args.comparar:
        comparar_periodos(args.comparar[0], args.comparar[1])
    elif args.listar is not None:
        listar_indices(args.listar)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
