import sqlite3
from pathlib import Path
from datetime import datetime, timezone

DB_PATH = Path(__file__).parent / "precos.db"
SCHEMA_VERSION = 3

AREAS = {
    "obra_nova": "Obra Nova",
    "reabilitacao": "Reabilitação",
    "espacos_urbanos": "Espaços Urbanos",
    "orcamentos_eu": "Orçamentos.eu",
}


class ManagedConnection(sqlite3.Connection):
    """SQLite connection that commits/rolls back AND closes reliably on context-manager exit."""

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def get_connection(db_path: Path = DB_PATH, timeout: float = 5.0) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=timeout, factory=ManagedConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def make_uid(area: str, codigo: str) -> str:
    return f"{area}:{codigo}"


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Migrate single-area schema (codigo PK) to multi-area schema (uid PK = area:codigo)."""
    print("A migrar precos.db para suportar múltiplas áreas (Obra Nova, Reabilitação, Espaços Urbanos)...")
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.executescript(
        """
        DROP TRIGGER IF EXISTS artigos_ai;
        DROP TRIGGER IF EXISTS artigos_ad;
        DROP TRIGGER IF EXISTS artigos_au;
        DROP TABLE IF EXISTS artigos_fts;

        ALTER TABLE artigos RENAME TO artigos_old;
        ALTER TABLE decomposicao RENAME TO decomposicao_old;

        CREATE TABLE artigos (
            uid TEXT PRIMARY KEY,
            area TEXT NOT NULL DEFAULT 'obra_nova',
            codigo TEXT NOT NULL,
            titulo TEXT NOT NULL,
            capitulo TEXT,
            subcapitulo TEXT,
            subsubcapitulo TEXT,
            unidade TEXT,
            preco REAL,
            descricao TEXT,
            url TEXT UNIQUE NOT NULL,
            regiao TEXT DEFAULT 'Portugal (Referência Pública)',
            atualizado_em TEXT NOT NULL,
            UNIQUE(area, codigo)
        );

        CREATE TABLE decomposicao (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artigo_uid TEXT NOT NULL,
            artigo_codigo TEXT NOT NULL,
            unitario_codigo TEXT,
            tipo TEXT,
            unidade TEXT,
            descricao TEXT,
            rendimento REAL,
            preco_unitario REAL,
            importancia REAL,
            FOREIGN KEY (artigo_uid) REFERENCES artigos(uid) ON DELETE CASCADE
        );

        INSERT INTO artigos (
            uid, area, codigo, titulo, capitulo, subcapitulo, subsubcapitulo,
            unidade, preco, descricao, url, regiao, atualizado_em
        )
        SELECT
            'obra_nova:' || codigo, 'obra_nova', codigo, titulo, capitulo, subcapitulo, subsubcapitulo,
            unidade, preco, descricao, url, regiao, atualizado_em
        FROM artigos_old;

        INSERT INTO decomposicao (
            artigo_uid, artigo_codigo, unitario_codigo, tipo, unidade,
            descricao, rendimento, preco_unitario, importancia
        )
        SELECT
            'obra_nova:' || artigo_codigo, artigo_codigo, unitario_codigo, tipo, unidade,
            descricao, rendimento, preco_unitario, importancia
        FROM decomposicao_old;

        DROP TABLE decomposicao_old;
        DROP TABLE artigos_old;
        """
    )
    conn.execute("PRAGMA foreign_keys = ON;")
    print("Migração concluída com sucesso.")


def init_db(db_path: Path = DB_PATH) -> None:
    with get_connection(db_path) as conn:
        migrated = False
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(artigos)").fetchall()]
        if cols and "uid" not in cols:
            _migrate_v1_to_v2(conn)
            migrated = True

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS artigos (
                uid TEXT PRIMARY KEY,
                area TEXT NOT NULL DEFAULT 'obra_nova',
                codigo TEXT NOT NULL,
                titulo TEXT NOT NULL,
                capitulo TEXT,
                subcapitulo TEXT,
                subsubcapitulo TEXT,
                unidade TEXT,
                preco REAL,
                descricao TEXT,
                url TEXT UNIQUE NOT NULL,
                regiao TEXT DEFAULT 'Portugal (Referência Pública)',
                atualizado_em TEXT NOT NULL,
                UNIQUE(area, codigo)
            );

            CREATE TABLE IF NOT EXISTS decomposicao (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                artigo_uid TEXT NOT NULL,
                artigo_codigo TEXT NOT NULL,
                unitario_codigo TEXT,
                tipo TEXT,
                unidade TEXT,
                descricao TEXT,
                rendimento REAL,
                preco_unitario REAL,
                importancia REAL,
                FOREIGN KEY (artigo_uid) REFERENCES artigos(uid) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS indices_ine (
                periodo TEXT PRIMARY KEY,
                periodo_label TEXT NOT NULL,
                total REAL,
                materiais REAL,
                mao_de_obra REAL,
                atualizado_em TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS precos_locais (
                unitario_codigo TEXT PRIMARY KEY,
                preco_local REAL NOT NULL,
                fornecedor TEXT DEFAULT '',
                notas TEXT DEFAULT '',
                atualizado_em TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS precos_locais_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                unitario_codigo TEXT NOT NULL,
                acao TEXT NOT NULL,
                preco_anterior REAL,
                preco_novo REAL,
                fornecedor_anterior TEXT,
                fornecedor_novo TEXT,
                notas_anterior TEXT,
                notas_novo TEXT,
                registado_em TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_precos_locais_audit_codigo
                ON precos_locais_audit(unitario_codigo, id DESC);

            CREATE TRIGGER IF NOT EXISTS precos_locais_ai_audit
            AFTER INSERT ON precos_locais BEGIN
                INSERT INTO precos_locais_audit (
                    unitario_codigo, acao, preco_anterior, preco_novo,
                    fornecedor_anterior, fornecedor_novo, notas_anterior, notas_novo, registado_em
                ) VALUES (
                    new.unitario_codigo, 'INSERT', NULL, new.preco_local,
                    NULL, new.fornecedor, NULL, new.notas, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                );
            END;

            CREATE TRIGGER IF NOT EXISTS precos_locais_au_audit
            AFTER UPDATE ON precos_locais BEGIN
                INSERT INTO precos_locais_audit (
                    unitario_codigo, acao, preco_anterior, preco_novo,
                    fornecedor_anterior, fornecedor_novo, notas_anterior, notas_novo, registado_em
                ) VALUES (
                    new.unitario_codigo, 'UPDATE', old.preco_local, new.preco_local,
                    old.fornecedor, new.fornecedor, old.notas, new.notas, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                );
            END;

            CREATE TRIGGER IF NOT EXISTS precos_locais_ad_audit
            AFTER DELETE ON precos_locais BEGIN
                INSERT INTO precos_locais_audit (
                    unitario_codigo, acao, preco_anterior, preco_novo,
                    fornecedor_anterior, fornecedor_novo, notas_anterior, notas_novo, registado_em
                ) VALUES (
                    old.unitario_codigo, 'DELETE', old.preco_local, NULL,
                    old.fornecedor, NULL, old.notas, NULL, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                );
            END;

            CREATE INDEX IF NOT EXISTS idx_decomposicao_uid ON decomposicao(artigo_uid);
            CREATE INDEX IF NOT EXISTS idx_decomposicao_unitario ON decomposicao(unitario_codigo);
            CREATE INDEX IF NOT EXISTS idx_artigos_area ON artigos(area);
            CREATE INDEX IF NOT EXISTS idx_artigos_codigo ON artigos(codigo);
            CREATE INDEX IF NOT EXISTS idx_artigos_capitulo ON artigos(capitulo);

            DROP VIEW IF EXISTS v_unitarios;
            CREATE VIEW v_unitarios AS
            SELECT
                d.unitario_codigo,
                MIN(d.tipo) AS tipo,
                MIN(d.unidade) AS unidade,
                MIN(d.descricao) AS descricao,
                ROUND(AVG(d.preco_unitario), 2) AS preco_ref,
                pl.preco_local,
                pl.fornecedor,
                COUNT(DISTINCT d.artigo_uid) AS n_artigos
            FROM decomposicao d
            LEFT JOIN precos_locais pl ON pl.unitario_codigo = d.unitario_codigo
            WHERE d.unitario_codigo IS NOT NULL AND d.unitario_codigo != ''
            GROUP BY d.unitario_codigo;

            CREATE VIRTUAL TABLE IF NOT EXISTS artigos_fts USING fts5(
                area,
                codigo,
                titulo,
                descricao,
                capitulo,
                subcapitulo,
                subsubcapitulo,
                content='artigos',
                content_rowid='rowid'
            );

            CREATE TRIGGER IF NOT EXISTS artigos_ai AFTER INSERT ON artigos BEGIN
                INSERT INTO artigos_fts(rowid, area, codigo, titulo, descricao, capitulo, subcapitulo, subsubcapitulo)
                VALUES (new.rowid, new.area, new.codigo, new.titulo, new.descricao, new.capitulo, new.subcapitulo, new.subsubcapitulo);
            END;

            CREATE TRIGGER IF NOT EXISTS artigos_ad AFTER DELETE ON artigos BEGIN
                INSERT INTO artigos_fts(artigos_fts, rowid, area, codigo, titulo, descricao, capitulo, subcapitulo, subsubcapitulo)
                VALUES ('delete', old.rowid, old.area, old.codigo, old.titulo, old.descricao, old.capitulo, old.subcapitulo, old.subsubcapitulo);
            END;

            CREATE TRIGGER IF NOT EXISTS artigos_au AFTER UPDATE ON artigos BEGIN
                INSERT INTO artigos_fts(artigos_fts, rowid, area, codigo, titulo, descricao, capitulo, subcapitulo, subsubcapitulo)
                VALUES ('delete', old.rowid, old.area, old.codigo, old.titulo, old.descricao, old.capitulo, old.subcapitulo, old.subsubcapitulo);
                INSERT INTO artigos_fts(rowid, area, codigo, titulo, descricao, capitulo, subcapitulo, subsubcapitulo)
                VALUES (new.rowid, new.area, new.codigo, new.titulo, new.descricao, new.capitulo, new.subcapitulo, new.subsubcapitulo);
            END;
            """
        )

        if migrated:
            conn.execute("INSERT INTO artigos_fts(artigos_fts) VALUES('rebuild');")

        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")


def get_precos_locais_audit(conn: sqlite3.Connection, codigo: str | None = None, limit: int = 50) -> list[dict]:
    """Return recent audit trail entries for precos_locais changes."""
    limit = max(1, min(int(limit), 500))
    if codigo:
        rows = conn.execute(
            "SELECT * FROM precos_locais_audit WHERE unitario_codigo = ? ORDER BY id DESC LIMIT ?",
            (codigo, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM precos_locais_audit ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def infer_tipo(unitario_codigo: str, descricao: str) -> str:
    code = (unitario_codigo or "").lower().strip()
    desc = (descricao or "").lower()
    if code.startswith("mt"):
        return "material"
    if code.startswith("mo"):
        return "mao_de_obra"
    if code.startswith("mq"):
        return "maquinaria"
    if "custos directos" in desc or "custos diretos" in desc:
        return "custos_diretos"
    return "outro"


def save_artigo(conn: sqlite3.Connection, artigo: dict, linhas_decomp: list[dict]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    area = artigo.get("area", "obra_nova")
    uid = make_uid(area, artigo["codigo"])
    conn.execute(
        """
        INSERT INTO artigos (
            uid, area, codigo, titulo, capitulo, subcapitulo, subsubcapitulo,
            unidade, preco, descricao, url, regiao, atualizado_em
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(uid) DO UPDATE SET
            titulo=excluded.titulo,
            capitulo=excluded.capitulo,
            subcapitulo=excluded.subcapitulo,
            subsubcapitulo=excluded.subsubcapitulo,
            unidade=excluded.unidade,
            preco=excluded.preco,
            descricao=excluded.descricao,
            url=excluded.url,
            regiao=excluded.regiao,
            atualizado_em=excluded.atualizado_em
        """,
        (
            uid,
            area,
            artigo["codigo"],
            artigo["titulo"],
            artigo.get("capitulo"),
            artigo.get("subcapitulo"),
            artigo.get("subsubcapitulo"),
            artigo.get("unidade"),
            artigo.get("preco"),
            artigo.get("descricao"),
            artigo["url"],
            artigo.get("regiao", "Portugal (Referência Pública)"),
            now,
        ),
    )
    conn.execute("DELETE FROM decomposicao WHERE artigo_uid = ?", (uid,))
    for linha in linhas_decomp:
        conn.execute(
            """
            INSERT INTO decomposicao (
                artigo_uid, artigo_codigo, unitario_codigo, tipo, unidade,
                descricao, rendimento, preco_unitario, importancia
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                artigo["codigo"],
                linha.get("unitario_codigo"),
                linha.get("tipo") or infer_tipo(linha.get("unitario_codigo", ""), linha.get("descricao", "")),
                linha.get("unidade"),
                linha.get("descricao"),
                linha.get("rendimento"),
                linha.get("preco_unitario"),
                linha.get("importancia"),
            ),
        )


def get_existing_urls(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT url FROM artigos").fetchall()
    return {r["url"] for r in rows}


def get_ine_factors(
    conn: sqlite3.Connection,
    periodo_base: str | None = None,
    periodo_alvo: str | None = None,
) -> dict | None:
    """Return multiplicative factors (materiais, mao_de_obra, total) between two YYYY-MM periods."""
    if not periodo_base or not periodo_alvo:
        return None
    base = conn.execute("SELECT * FROM indices_ine WHERE periodo = ?", (periodo_base,)).fetchone()
    alvo = conn.execute("SELECT * FROM indices_ine WHERE periodo = ?", (periodo_alvo,)).fetchone()
    if not base or not alvo:
        return None
    return {
        "periodo_base": base["periodo"],
        "periodo_alvo": alvo["periodo"],
        "fator_materiais": (alvo["materiais"] / base["materiais"]) if base["materiais"] else 1.0,
        "fator_mao_de_obra": (alvo["mao_de_obra"] / base["mao_de_obra"]) if base["mao_de_obra"] else 1.0,
        "fator_total": (alvo["total"] / base["total"]) if base["total"] else 1.0,
    }


def recalcular_artigo(
    conn: sqlite3.Connection,
    artigo_uid: str,
    periodo_base: str | None = None,
    periodo_alvo: str | None = None,
    usar_precos_locais: bool = True,
) -> dict | None:
    """Recalculate an article's price using local overrides and/or INE ICCHN factors."""
    art = conn.execute("SELECT * FROM artigos WHERE uid = ?", (artigo_uid,)).fetchone()
    if not art:
        return None

    decomp_rows = conn.execute(
        """
        SELECT d.*, pl.preco_local, pl.fornecedor
        FROM decomposicao d
        LEFT JOIN precos_locais pl ON pl.unitario_codigo = d.unitario_codigo
        WHERE d.artigo_uid = ?
        ORDER BY d.id
        """,
        (artigo_uid,),
    ).fetchall()

    ine = get_ine_factors(conn, periodo_base, periodo_alvo)
    linhas = []
    subtotal_direto = 0.0
    n_locais = 0

    for d in decomp_rows:
        tipo = d["tipo"] or "outro"
        rend = d["rendimento"] or 0.0
        pu_ref = d["preco_unitario"] or 0.0
        origem = "ref"

        if tipo == "custos_diretos" and (d["unidade"] == "%" or not d["unitario_codigo"]):
            pu_eff = round(subtotal_direto, 2)
            imp_eff = round(subtotal_direto * (rend / 100.0), 2)
            origem = "calc"
        else:
            if usar_precos_locais and d["preco_local"] is not None:
                pu_eff = d["preco_local"]
                origem = f"local ({d['fornecedor']})" if d["fornecedor"] else "local"
                n_locais += 1
            else:
                pu_eff = pu_ref

            if ine:
                if tipo == "material":
                    pu_eff *= ine["fator_materiais"]
                elif tipo == "mao_de_obra":
                    pu_eff *= ine["fator_mao_de_obra"]
                else:
                    pu_eff *= ine["fator_total"]
                origem = f"{origem}+INE"

            pu_eff = round(pu_eff, 2)
            imp_eff = round(rend * pu_eff, 2)
            subtotal_direto += imp_eff

        linhas.append(
            {
                "unitario_codigo": d["unitario_codigo"] or "",
                "tipo": tipo,
                "unidade": d["unidade"] or "",
                "descricao": d["descricao"] or "",
                "rendimento": rend,
                "preco_ref": pu_ref,
                "preco_efetivo": pu_eff,
                "importancia": imp_eff,
                "origem": origem,
            }
        )

    preco_recalculado = round(sum(l["importancia"] for l in linhas), 2) if linhas else art["preco"]
    return {
        "artigo": dict(art),
        "preco_ref": art["preco"],
        "preco_recalculado": preco_recalculado,
        "n_precos_locais": n_locais,
        "ine": ine,
        "linhas": linhas,
    }
