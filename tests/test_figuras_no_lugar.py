"""Figuras do PDF continuam imagem no Markdown, na posição em que aparecem."""
import io
import re
from unittest.mock import patch

import fitz
import pytest
from PIL import Image, ImageDraw

from core.batch import batch_convert
from core.converter import pdf_to_md
from core.utils import ModoImagem

_LINK = re.compile(r"!\[[^\]]*\]\(([^)]*)\)")


def _png() -> bytes:
    imagem = Image.new("RGB", (600, 300), "lightblue")
    ImageDraw.Draw(imagem).ellipse((30, 30, 570, 270), outline="black", width=6)
    saida = io.BytesIO()
    imagem.save(saida, "PNG")
    return saida.getvalue()


def _paragrafo(pagina, y, texto):
    pagina.insert_textbox(fitz.Rect(72, y, 523, y + 50), texto, fontsize=11)


@pytest.fixture
def pdf_figuras(tmp_path):
    """Texto, imagem raster, texto, gráfico vetorial com rótulos, texto."""
    doc = fitz.open()
    pagina = doc.new_page()
    pagina.insert_text((72, 72), "Relatorio de Teste", fontsize=20)
    _paragrafo(pagina, 90, "Primeiro paragrafo, antes da figura um. Segue como texto no resultado.")
    pagina.insert_image(fitz.Rect(150, 150, 450, 300), stream=_png())
    _paragrafo(pagina, 320, "Segundo paragrafo, entre a figura um e o grafico. Segue como texto.")
    pagina.draw_line((150, 380), (150, 540))
    pagina.draw_line((150, 540), (450, 540))
    for i, altura in enumerate([60, 110, 80, 140]):
        barra = fitz.Rect(175 + i * 68, 540 - altura, 220 + i * 68, 540)
        pagina.draw_rect(barra, color=(0, 0, 0), fill=(0.2, 0.4, 0.8))
        pagina.insert_text((180 + i * 68, 555), f"Tri {i + 1}", fontsize=9)
    _paragrafo(pagina, 580, "Terceiro paragrafo, depois do grafico. Fim do documento de teste.")
    caminho = tmp_path / "Meu Relatorio (v2).pdf"
    doc.save(caminho)
    doc.close()
    return caminho


@pytest.mark.parametrize("margens", [0.0, 5.0])
def test_figuras_na_posicao_original(pdf_figuras, margens):
    md = pdf_to_md(pdf_figuras, ignorar_margens=margens, modo_imagem=ModoImagem.extrair)
    links = list(_LINK.finditer(md))

    assert len(links) == 2
    assert md.index("Primeiro") < links[0].start() < md.index("Segundo")
    assert md.index("Segundo") < links[1].start() < md.index("Terceiro")
    assert "omitted" not in md and "Tri 1" not in md


def test_batch_sem_modo_mantem_imagens(pdf_figuras, tmp_path):
    saida = tmp_path / "saida"
    (resultado,) = batch_convert(pdf_figuras, saida)
    md = resultado.destino.read_text(encoding="utf-8")
    caminhos = _LINK.findall(md)

    assert len(caminhos) == 2
    assert all(" " not in c and "(" not in c for c in caminhos)
    assert len(list((saida / "Meu Relatorio (v2)_assets").iterdir())) == 2


def test_pagina_so_com_legenda_nao_vira_ocr(tmp_path, monkeypatch):
    doc = fitz.open()
    pagina = doc.new_page()
    pagina.insert_image(fitz.Rect(100, 100, 500, 300), stream=_png())
    pagina.insert_text((100, 320), "Figura 3: mapa", fontsize=11)
    caminho = tmp_path / "legenda.pdf"
    doc.save(caminho)
    doc.close()
    monkeypatch.setattr(
        "core.converter._ocr_pagina", lambda *a, **k: pytest.fail("foi para o OCR")
    )

    md = pdf_to_md(caminho, modo_imagem=ModoImagem.extrair)

    assert "Figura 3: mapa" in md
    assert len(_LINK.findall(md)) == 1


def test_figura_do_tamanho_da_pagina_nao_apaga_o_texto(tmp_path):
    """Se o layout marcar a página toda como figura, o texto dela continua no .md."""
    doc = fitz.open()
    pagina = doc.new_page()
    pagina.insert_image(pagina.rect, stream=_png(), keep_proportion=False)
    pagina.insert_text((72, 90), "Texto pesquisavel por cima do scan, com mais de cinquenta letras.")
    caminho = tmp_path / "scan.pdf"
    doc.save(caminho)
    doc.close()
    marcador = "**==> picture [595 x 842] intentionally omitted <==**\n\n"
    texto = marcador + "Texto pesquisavel por cima do scan\n\n"
    chunk = {
        "text": texto,
        "page_boxes": [{"bbox": (0, 0, 595, 842), "pos": (0, len(texto))}],
    }

    with patch("core.converter._extrair_chunks_markdown", return_value=[chunk]):
        md = pdf_to_md(caminho, modo_imagem=ModoImagem.extrair)

    assert "Texto pesquisavel por cima do scan" in md
    assert len(_LINK.findall(md)) == 1
