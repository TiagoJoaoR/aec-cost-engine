# AEC Cost Engine — Motor de Engenharia de Custos BYOD, FIEBDC-3 (.BC3) & API INE

> **Sistema Interno Completo vs. Edição Pública BYOD:** A versão interna completa utilizada no apoio à gestão de custos *open-book* gere **+9.600 artigos compostos**, históricos de fornecedores e conectores para bases internas da empresa (PHC / gestão de obra). Por estrito cumprimento de **Propriedade Intelectual, confidencialidade comercial e RGPD**, esta edição pública distribui exclusivamente o **motor de software BYOD (*Bring Your Own Data*)**, a suíte de **11 testes automatizados** e uma **demo interativa no browser** com catálogo demonstrativo limpo + índices reais do INE.

**Experimentar Demo Online:** [https://tiagojoaor.github.io/aec-cost-engine/](https://tiagojoaor.github.io/aec-cost-engine/) · **Portfólio:** [tiagojoaor.github.io](https://tiagojoaor.github.io/)

---

## O Problema de Obra que Resolve
Em gestão de obra *open-book* e orçamentação, folhas de cálculo estáticas perdem rapidamente validade: a inflação de **Materiais** e de **Mão de Obra** evolui a ritmos distintos, e as cotações reais de fornecedores locais precisam de sobrepor valores de catálogo sem apagar a rastreabilidade histórica.

O **AEC Cost Engine** aplica uma arquitetura **Separação Software vs. Dados**:
- **Importação FIEBDC-3 (`.bc3`):** carrega bases de preços próprias ou licenciadas pelo utilizador (`~V`, `~C`, `~D`, `~T`).
- **Atualização Diferenciada Oficial (API INE ICCHN):** indexa separadamente recursos de Mão de Obra (`mo`), Materiais (`mt`) e Equipamento (`mq`).
- **Sobreposição de Preços Locais com Audit Log:** alterações manuais de fornecedores ficam gravadas automaticamente via `SQLite triggers` (`precos_locais_audit`).
- **Segurança & Qualidade (AppSec):** servidor local restrito a `127.0.0.1`, validação de `Host`/`Origin`, tokens `CSRF`, cabeçalhos `CSP` e neutralização anti-*CSV Formula Injection*.

## Validação & Limitações Conhecidas
- **Testes automatizados (`11/11 OK`):** executáveis sem dependências externas (`python -m unittest discover -s tests -v`), cobrindo schema `WAL`, triggers de auditoria, motor `recalcular_artigo`, parsing `.bc3`, sanitização CSV e defesas HTTP/CSRF/Host.
- **Limitações conhecidas:** arquitetura local *single-user* em SQLite (adequada a gabinete de orçamentação/direção de obra, não multi-tenant SaaS); o recálculo estatístico pelo ICCHN é uma estimativa de indexação macro que deve ser validada com cotações de mercado em obras de grande porte.

## Autoria, Contribuições & Uso de Agentes de IA
- **Conceção, Engenharia de Custos AEC, Arquitetura & Auditoria:** [Tiago Rodrigues](https://github.com/TiagoJoaoR) — definição da lógica de decomposição de artigos, regras *open-book*, integração FIEBDC-3 / INE ICCHN, políticas de governança PI/RGPD e validação em casos reais de obra.
- **Contribuidores Técnicos (Agentes de IA):** [Antigravity / Gemini](https://deepmind.google) — apoio à implementação dos módulos Python (`db.py`, `importar_bc3.py`, `app.py`), hardening de segurança, testes unitários e desenvolvimento da sandbox interativa `index.html`.

## Executar Localmente & Testes
```bash
python -m unittest discover -s tests -v
python importar_bc3.py caminho/para/base.bc3 --area obra_nova
python indices_ine.py --atualizar
python app.py
```
