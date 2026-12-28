---
name: run-pdf2md
description: Use quando precisar rodar o pdf2md de verdade (CLI `python -m core`) sobre um PDF, conferir se a conversão deu certo ou reproduzir um caso de falha. Cobre setup em worktree, comando, saída esperada e erros observados. Não cobre GUI SwiftUI, OCR nem LLM.
---

# run-pdf2md

Roda a CLI do pdf2md como o usuário faria e diz o que conferir na saída.

## Requisitos

- macOS com Python 3.12 e `uv` no PATH.
- Sem rede, `uv sync` falha ao buscar o `hatchling` (build do próprio projeto). Use a alternativa `--no-install-project` abaixo: as dependências entram e `python -m core` funciona a partir da raiz do repo.

## Setup

Padrão (com rede):

```bash
uv sync --extra dev --frozen
```

Alternativa sem rede para o build do projeto:

```bash
uv sync --extra dev --frozen --no-install-project
```

Verificado: o comando padrão instala as dependências no `.venv` do worktree sem erro.

## Gerar PDF de teste

Texto com mais de 50 caracteres: página abaixo disso vai para OCR (ver bugs abaixo).

Da raiz do repo, gravando num caminho fora dele:

```bash
uv run python -c "import fitz; d=fitz.open(); p=d.new_page(width=595,height=842); p.insert_text((50,50),'Documento de teste para smoke, com texto nativo acima de 50 caracteres.'); d.save('/caminho/smoke.pdf')"
```

## Rodar

Sempre da raiz do repo (`python -m core` precisa do pacote `core` no cwd), com caminhos de entrada e saída passados por argumento:

```bash
uv run python -m core /caminho/smoke.pdf /caminho/saida --json
```

Saída esperada (stdout, uma linha JSON por evento; exit 0):

```
{"id": "/caminho/smoke.pdf", "status": "processando", "erro": null, "avisos": []}
{"id": "/caminho/smoke.pdf", "status": "concluido", "erro": null, "avisos": []}
```

Depois confira `saida/smoke.md`: deve conter `<!-- page: 1 -->` e o texto do PDF.

Segunda execução sem `--sobrescrever`: o último evento é `"status": "ignorado"` e o `.md` existente não muda. `--sobrescrever` força a reconversão.

## Casos de falha observados

| Entrada | Exit | Saída real |
|---|---|---|
| Origem inexistente (`nao_existe.pdf`) | 1 | Sem JSON, mesmo com `--json`. stderr: `Erro: Origem não encontrada: nao_existe.pdf`. Não cria a pasta de saída. |
| PDF corrompido (texto puro com extensão .pdf) | 0 | Evento final `"status": "erro"`, `"erro": "Falha ao abrir PDF — arquivo corrompido ou formato inválido"`. Pasta de saída criada vazia. |

Exit 0 não prova sucesso: num PDF corrompido o exit é 0. Leia o último evento do JSON.

## Bugs conhecidos (não corrigidos)

- Texto alterado em página curta: `core/converter.py` (`_MIN_TEXTO_PAGINA = 50`) manda para OCR toda página com menos de 50 caracteres, mesmo com texto nativo. Por isso `Teste de CI.` sai `Teste de Cl.` e `Item II e CIA.` sai `Item Ile CIA.`. O `pymupdf4llm` sozinho devolve o texto certo. Página curta passa por OCR, precisa de tesseract instalado.
- Workaround: PDF de teste com mais de 50 caracteres por página não cai no OCR.

## Não cobre

- GUI SwiftUI (`gui/`) e o bridge Swift.
- OCR (Tesseract): só o caso de página curta (abaixo de 50 caracteres) foi observado; OCR de página escaneada não foi testado nesta skill.
- Subcomando `llm` e qualquer chamada a servidor LLM.
- Build do binário (PyInstaller, `scripts/build_app.sh`): lento, fica para o CI.
