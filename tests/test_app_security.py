import http.client
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path

from app import HTML_PAGE, MAX_POST_BODY_BYTES, PrecosHandler, PrecosServer
from db import get_connection, init_db, save_artigo


class TestAppSecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_app.db"
        init_db(self.db_path)
        with get_connection(self.db_path) as conn:
            save_artigo(
                conn,
                {
                    "area": "obra_nova",
                    "codigo": "T001",
                    "titulo": "Artigo <script>alert(1)</script>",
                    "capitulo": "Testes",
                    "unidade": "m²",
                    "preco": 50.0,
                    "descricao": "Descrição teste",
                    "url": "https://example.test/obra_nova/Testes/T001.html",
                },
                [
                    {
                        "unitario_codigo": "mt'\"<xss>",
                        "unidade": "ud",
                        "descricao": "Material teste",
                        "rendimento": 1.0,
                        "preco_unitario": 50.0,
                        "importancia": 50.0,
                    }
                ],
            )
            conn.commit()

        self.server = PrecosServer(("127.0.0.1", 0), PrecosHandler, db_path=self.db_path)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, body: str | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            req_headers = {"Host": f"127.0.0.1:{self.port}"}
            if headers:
                req_headers.update(headers)
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def test_html_security_headers_and_csrf_token_injection(self):
        status, headers, body = self._req("GET", "/")
        self.assertEqual(status, 200)
        lower_h = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lower_h.get("x-content-type-options"), "nosniff")
        self.assertEqual(lower_h.get("x-frame-options"), "DENY")
        self.assertIn("default-src 'self'", lower_h.get("content-security-policy", ""))
        self.assertNotIn("__CSRF_TOKEN__", body)
        m = re.search(r'<meta name="csrf-token" content="([^"]+)"', body)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), self.server.csrf_token)

    def test_no_inline_code_interpolation_in_onclick(self):
        self.assertNotIn("onclick=\"saveLocalPrice(", HTML_PAGE)
        self.assertNotIn("onclick=\"deleteLocalPrice(", HTML_PAGE)
        self.assertNotIn("onclick=\"loadDetail(", HTML_PAGE)
        self.assertNotIn("onclick=\"quickAdd(", HTML_PAGE)

    def test_host_header_rebinding_blocked(self):
        status, _, _ = self._req("GET", "/api/meta", headers={"Host": "evil.attacker.com"})
        self.assertEqual(status, 403)

    def test_csrf_and_origin_enforcement_on_post_and_delete(self):
        payload = json.dumps({"unitario_codigo": "mo001", "preco_local": 15.5, "fornecedor": "F1"})

        # Missing CSRF token -> 403
        st, _, _ = self._req("POST", "/api/precos_locais", body=payload, headers={"Content-Type": "application/json"})
        self.assertEqual(st, 403)

        # Bad Origin even with valid CSRF token -> 403
        st, _, _ = self._req(
            "POST",
            "/api/precos_locais",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": self.server.csrf_token,
                "Origin": "https://evil.site",
            },
        )
        self.assertEqual(st, 403)

        # Valid CSRF token + valid Origin -> 200
        st, _, _ = self._req(
            "POST",
            "/api/precos_locais",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": self.server.csrf_token,
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(st, 200)

        # Verify audit log API returns the INSERT event
        st, _, raw = self._req("GET", "/api/audit_locais?codigo=mo001")
        self.assertEqual(st, 200)
        audit = json.loads(raw)
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["acao"], "INSERT")

        # DELETE without CSRF -> 403
        st, _, _ = self._req("DELETE", "/api/precos_locais?codigo=mo001")
        self.assertEqual(st, 403)

        # DELETE with valid CSRF -> 200
        st, _, _ = self._req(
            "DELETE",
            "/api/precos_locais?codigo=mo001",
            headers={"X-CSRF-Token": self.server.csrf_token},
        )
        self.assertEqual(st, 200)

    def test_input_validation_and_payload_limits(self):
        valid_h = {"Content-Type": "application/json", "X-CSRF-Token": self.server.csrf_token}

        # Invalid limit param -> 400
        st, _, _ = self._req("GET", "/api/search?limit=notanumber")
        self.assertEqual(st, 400)

        # Malformed JSON -> 400
        st, _, _ = self._req("POST", "/api/precos_locais", body="{bad json", headers=valid_h)
        self.assertEqual(st, 400)

        # Negative price -> 400
        st, _, _ = self._req(
            "POST",
            "/api/precos_locais",
            body=json.dumps({"unitario_codigo": "mo001", "preco_local": -5}),
            headers=valid_h,
        )
        self.assertEqual(st, 400)

        # Oversized body -> 413
        big_body = "x" * (MAX_POST_BODY_BYTES + 10)
        st, _, _ = self._req("POST", "/api/precos_locais", body=big_body, headers=valid_h)
        self.assertEqual(st, 413)



if __name__ == "__main__":
    unittest.main()
