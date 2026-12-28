import tempfile
import unittest
from pathlib import Path

from db import get_connection, init_db, save_artigo
from importar_bc3 import decode_bc3_bytes, extract_articles, parse_bc3_file
from precos_locais import exportar_top, importar_csv, sanitize_csv_cell


class TestBc3AndCsv(unittest.TestCase):
    def test_bc3_parse_and_extract(self):
        bc3_sample = (
            "~V|TEST|FIEBDC-3/2016|TestSoft||ANSI|\n"
            "~C|ROOT##||Obra Teste|0||\n"
            "~C|CAP01#||Fundações|0||\n"
            "~C|ART01|m3|Betão armado|120.00||0|\n"
            "~C|MT01|m3|Betão pronto|100.00||3|\n"
            "~C|MO01|h|Oficial|20.00||1|\n"
            "~T|ART01|Descrição detalhada do betão armado.|\n"
            "~D|ROOT##|CAP01#\\1\\1\\|\n"
            "~D|CAP01#|ART01\\1\\1\\|\n"
            "~D|ART01|MT01\\1\\1.0\\MO01\\1\\1.0\\|\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            bc3_path = Path(tmpdir) / "sample.bc3"
            bc3_path.write_bytes(bc3_sample.encode("cp1252"))

            decoded = decode_bc3_bytes(bc3_path.read_bytes())
            self.assertIn("Fundações", decoded)

            parsed = parse_bc3_file(bc3_path)
            articles = extract_articles(parsed, area="bc3_test", source_label="Teste", filename="sample.bc3")
            self.assertEqual(len(articles), 1)
            artigo, decomp = articles[0]
            self.assertEqual(artigo["codigo"], "ART01")
            self.assertEqual(artigo["capitulo"], "Fundações")
            self.assertEqual(len(decomp), 2)
            tipos = {d["unitario_codigo"]: d["tipo"] for d in decomp}
            self.assertEqual(tipos["MT01"], "material")
            self.assertEqual(tipos["MO01"], "mao_de_obra")

    def test_csv_formula_sanitization_and_import_validation(self):
        self.assertEqual(sanitize_csv_cell("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
        self.assertEqual(sanitize_csv_cell("+SUM(A1:A2)"), "'+SUM(A1:A2)")
        self.assertEqual(sanitize_csv_cell("Betão normal"), "Betão normal")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "csv_test.db"
            csv_path = Path(tmpdir) / "out.csv"
            init_db(db_path)
            with get_connection(db_path) as conn:
                save_artigo(
                    conn,
                    {
                        "area": "obra_nova",
                        "codigo": "A001",
                        "titulo": "Teste",
                        "unidade": "m³",
                        "preco": 10.0,
                        "url": "https://example.test/A001.html",
                    },
                    [
                        {
                            "unitario_codigo": "mt001",
                            "unidade": "kg",
                            "descricao": "=HYPERLINK(\"http://evil\")",
                            "rendimento": 1.0,
                            "preco_unitario": 10.0,
                            "importancia": 10.0,
                        }
                    ],
                )
                conn.commit()

            exportar_top(limit=10, output=str(csv_path), db_path=db_path)
            exported_text = csv_path.read_text(encoding="utf-8-sig")
            self.assertIn("'=HYPERLINK", exported_text)

            # Import CSV with one valid row and one negative-price row (must be skipped)
            import_file = Path(tmpdir) / "in.csv"
            import_file.write_text(
                "unitario_codigo;preco_local;fornecedor;notas\n"
                "mt001;12,50;FornA;OK\n"
                "mt002;-4,00;FornB;Inválido\n",
                encoding="utf-8-sig",
            )
            imported, skipped = importar_csv(str(import_file), db_path=db_path)
            self.assertEqual(imported, 1)
            self.assertEqual(skipped, 1)



if __name__ == "__main__":
    unittest.main()
