import sqlite3
import tempfile
import unittest
from pathlib import Path

from db import (
    SCHEMA_VERSION,
    get_connection,
    get_precos_locais_audit,
    infer_tipo,
    init_db,
    make_uid,
    recalcular_artigo,
    save_artigo,
)


class TestDatabaseAndRecalculation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_precos.db"
        init_db(self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_schema_version_and_connection_auto_close(self):
        with get_connection(self.db_path) as conn:
            ver = conn.execute("PRAGMA user_version;").fetchone()[0]
            self.assertEqual(ver, SCHEMA_VERSION)
        # ManagedConnection must close automatically on context exit
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1;")

    def test_infer_tipo(self):
        self.assertEqual(infer_tipo("mt01a", "Betão"), "material")
        self.assertEqual(infer_tipo("mo012", "Oficial"), "mao_de_obra")
        self.assertEqual(infer_tipo("mq003", "Grua"), "maquinaria")
        self.assertEqual(infer_tipo("%", "Custos diretos complementares"), "custos_diretos")
        self.assertEqual(infer_tipo("xx01", "Diversos"), "outro")

    def test_recalcular_artigo_with_local_prices_ine_and_direct_costs(self):
        artigo = {
            "area": "obra_nova",
            "codigo": "CHH005",
            "titulo": "Betão de limpeza",
            "capitulo": "Fundações",
            "unidade": "m³",
            "preco": 100.00,
            "descricao": "Betão simples de limpeza",
            "url": "https://example.test/obra_nova/Fundacoes/CHH005.html",
        }
        linhas = [
            {
                "unitario_codigo": "mt010",
                "unidade": "m³",
                "descricao": "Betão C12/15",
                "rendimento": 1.0,
                "preco_unitario": 80.0,
                "importancia": 80.0,
            },
            {
                "unitario_codigo": "mo010",
                "unidade": "h",
                "descricao": "Oficial",
                "rendimento": 1.0,
                "preco_unitario": 18.0,
                "importancia": 18.0,
            },
            {
                "unitario_codigo": "%",
                "unidade": "%",
                "descricao": "Custos diretos complementares",
                "rendimento": 2.0,
                "preco_unitario": 98.0,
                "importancia": 1.96,
            },
        ]
        uid = make_uid("obra_nova", "CHH005")
        with get_connection(self.db_path) as conn:
            save_artigo(conn, artigo, linhas)
            conn.execute(
                """
                INSERT INTO indices_ine (periodo, periodo_label, total, materiais, mao_de_obra, atualizado_em)
                VALUES
                    ('2024-01', 'jan 2024', 100.0, 100.0, 100.0, '2024-01-01T00:00:00Z'),
                    ('2025-01', 'jan 2025', 110.0, 120.0, 105.0, '2025-01-01T00:00:00Z')
                """
            )
            conn.execute(
                """
                INSERT INTO precos_locais (unitario_codigo, preco_local, fornecedor, notas, atualizado_em)
                VALUES ('mt010', 90.0, 'Fornecedor A', 'Tabela 2025', '2025-01-01T00:00:00Z')
                """
            )
            conn.commit()

            # 1) Only local override (no INE): mt010=90, mo010=18 => subtotal=108; +2% = 2.16 => 110.16
            res_local = recalcular_artigo(conn, uid)
            self.assertEqual(res_local["n_precos_locais"], 1)
            self.assertEqual(res_local["preco_recalculado"], 110.16)

            # 2) Local override + INE (mat x1.20 => 108.00, mo x1.05 => 18.90 => subtotal 126.90; +2% = 2.54 => 129.44)
            res_ine = recalcular_artigo(conn, uid, periodo_base="2024-01", periodo_alvo="2025-01")
            self.assertEqual(res_ine["preco_recalculado"], 129.44)

    def test_precos_locais_audit_triggers(self):
        with get_connection(self.db_path) as conn:
            conn.execute(
                "INSERT INTO precos_locais VALUES ('mo045', 20.0, 'Forn1', 'Init', '2026-01-01T00:00:00Z')"
            )
            conn.execute(
                "UPDATE precos_locais SET preco_local = 22.5, fornecedor = 'Forn2' WHERE unitario_codigo = 'mo045'"
            )
            conn.execute("DELETE FROM precos_locais WHERE unitario_codigo = 'mo045'")
            conn.commit()

            audit = get_precos_locais_audit(conn, codigo="mo045")
            self.assertEqual(len(audit), 3)
            # Ordered DESC by id
            self.assertEqual(audit[0]["acao"], "DELETE")
            self.assertEqual(audit[0]["preco_anterior"], 22.5)
            self.assertIsNone(audit[0]["preco_novo"])

            self.assertEqual(audit[1]["acao"], "UPDATE")
            self.assertEqual(audit[1]["preco_anterior"], 20.0)
            self.assertEqual(audit[1]["preco_novo"], 22.5)
            self.assertEqual(audit[1]["fornecedor_novo"], "Forn2")

            self.assertEqual(audit[2]["acao"], "INSERT")
            self.assertIsNone(audit[2]["preco_anterior"])
            self.assertEqual(audit[2]["preco_novo"], 20.0)


if __name__ == "__main__":
    unittest.main()
