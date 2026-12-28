# AEC Cost Engine — Motor de Orçamentação BYOD, FIEBDC-3 (.BC3) & API Oficial INE

**Ferramenta Interativa Online:** [https://tiagojoaor.github.io/aec-cost-engine/](https://tiagojoaor.github.io/aec-cost-engine/)

Motor de engenharia de custos e orçamentação de obra em arquitetura **BYOD (*Bring Your Own Data*)**: combina bases próprias importadas no standard **FIEBDC-3 (`.bc3`)**, cotações reais de fornecedores com **trilho de auditoria (`SQLite triggers`)** e atualização inflacionária automática diferenciada (Materiais vs. Mão de Obra) através da **API oficial do INE (ICCHN)**.

## Experimentar no Browser (`index.html`)
- **01 · Catálogo & Recálculo Híbrido (INE ICCHN 2018–2026):** simulação imediata do impacto diferenciado da inflação de Materiais vs. Mão de Obra e edição de preços locais de fornecedor.
- **02 · Mapa de Quantidades (MQT):** orçamento comparativo Base vs. Recalculado e exportação CSV protegida contra *CSV Formula Injection*.
- **03 · Importador FIEBDC-3 (`.BC3`):** parser client-side para carregar e decompor qualquer ficheiro `.bc3` (`~V`, `~C`, `~D`, `~T`).
- **04 · Audit Log:** registo temporal de todas as sobreposições manuais de preços unitários.

## Arquitetura Python & Hardening (`SQLite WAL` + `AppSec`)
- `db.py` — SQLite em modo `WAL`, `PRAGMA foreign_keys = ON`, pesquisa `FTS5/BM25` e motor `recalcular_artigo`.
- `importar_bc3.py` — Parser nativo do formato standard ibérico FIEBDC-3 (`.bc3`).
- `indices_ine.py` — Conector direto à API JSON oficial do Instituto Nacional de Estatística (ICCHN).
- `precos_locais.py` — Gestão de preços locais com importação/exportação CSV segura e auditoria automática.
- `app.py` — Interface local `127.0.0.1` com proteção `CSP`, `CSRF` (`X-CSRF-Token`), validação `Host`/`Origin` e `XSS` escaping.

## Executar Localmente & Testes
```bash
# Executar a suíte de testes automatizados (DB, recálculo, FIEBDC .bc3, CSV e segurança HTTP)
python -m unittest discover -s tests -v

# Importar uma base FIEBDC-3 (.bc3) própria e atualizar índices do INE
python importar_bc3.py caminho/para/base.bc3 --area obra_nova
python indices_ine.py --atualizar
python app.py
```

---
*Desenvolvido por [Tiago Rodrigues](https://tiagojoaor.github.io) · Engenharia Civil, Dados & IA para AEC*
