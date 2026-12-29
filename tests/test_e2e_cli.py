"""
Testes e2e da CLI: rodam `python -m core` por subprocess, como o usuário faria.

Diferente de test_cli.py (CliRunner, in-process), aqui o caminho é o real:
interpretador, entrada de linha de comando, stdout JSON e arquivo .md gravado.
"""

import json
import subprocess
import sys
from pathlib import Path

import fitz  # PyMuPDF

RAIZ = Path(__file__).resolve().parent.parent
# Mais de 50 caracteres (_MIN_TEXTO_PAGINA em core/converter.py): caminho nativo direto.
# Página curta sem sinal de scan também fica nativa (teste abaixo); antes ia ao OCR,
# que troca "CI" por "Cl" e "II" por "Il".
TEXTO_PDF = "Documento end to end da CLI: Teste de CI e Item II, texto nativo sem OCR."


def _gerar_pdf(destino: Path) -> Path:
    """Cria PDF de 1 página com texto nativo (sem OCR)."""
    doc = fitz.open()
    pagina = doc.new_page(width=595, height=842)
    pagina.insert_text((50, 50), TEXTO_PDF)
    doc.save(str(destino))
    doc.close()
    return destino


def _rodar_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Executa `python -m core` com a raiz do repo como cwd (o pacote core precisa estar visível)."""
    return subprocess.run(
        [sys.executable, "-m", "core", *args],
        cwd=RAIZ,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _linhas_json(stdout: str) -> list[dict[str, object]]:
    """Cada linha do stdout em --json é um objeto JSON (processando, concluido, ignorado...)."""
    return [json.loads(linha) for linha in stdout.splitlines() if linha.strip()]


def test_e2e_converte_pdf_e_grava_markdown(tmp_path):
    """Usuário roda a CLI em PDF real: JSON termina em 'concluido' e o .md traz o texto."""
    pdf = _gerar_pdf(tmp_path / "entrada.pdf")
    saida = tmp_path / "saida"

    resultado = _rodar_cli(str(pdf), str(saida), "--json")

    assert resultado.returncode == 0, resultado.stderr
    eventos = _linhas_json(resultado.stdout)
    assert eventos[-1]["status"] == "concluido"
    assert eventos[-1]["erro"] is None

    markdown = (saida / "entrada.md").read_text(encoding="utf-8")
    assert TEXTO_PDF in markdown


def test_e2e_segunda_execucao_sem_sobrescrever_preserva_edicao(tmp_path):
    """Sem --sobrescrever, a segunda rodada marca 'ignorado' e não toca no .md editado à mão."""
    pdf = _gerar_pdf(tmp_path / "entrada.pdf")
    saida = tmp_path / "saida"
    primeira = _rodar_cli(str(pdf), str(saida), "--json")
    assert primeira.returncode == 0, primeira.stderr

    destino = saida / "entrada.md"
    edicao_manual = "# Anotacao manual do usuario\n"
    destino.write_text(edicao_manual, encoding="utf-8")

    segunda = _rodar_cli(str(pdf), str(saida), "--json")

    assert segunda.returncode == 0, segunda.stderr
    assert _linhas_json(segunda.stdout)[-1]["status"] == "ignorado"
    assert destino.read_text(encoding="utf-8") == edicao_manual


def test_e2e_pagina_curta_nativa_sai_intacta(tmp_path):
    """PDF de página curta com texto nativo: o .md traz o texto exato, sem OCR (sem tesseract)."""
    pdf = tmp_path / "curta.pdf"
    doc = fitz.open()
    pagina = doc.new_page(width=595, height=842)
    pagina.insert_text((50, 50), "Teste de CI.")
    doc.save(str(pdf))
    doc.close()
    saida = tmp_path / "saida"

    resultado = _rodar_cli(str(pdf), str(saida), "--json")

    assert resultado.returncode == 0, resultado.stderr
    assert _linhas_json(resultado.stdout)[-1]["status"] == "concluido"
    markdown = (saida / "curta.md").read_text(encoding="utf-8")
    assert "Teste de CI." in markdown
