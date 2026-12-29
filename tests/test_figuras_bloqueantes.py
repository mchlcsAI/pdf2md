"""Regressões achadas no review da PR #60: cada teste reproduz um caso."""
from unittest.mock import patch

import fitz
import pytest

from core.converter import pdf_to_md
from core.image_assets import ColetorAssets, preparar_assets_dir, registrar_asset
from core.pdf_images import extrair_imagens
from core.utils import ModoImagem
from tests.test_figuras_no_lugar import _LINK, _paragrafo, _png


def _salvar(doc, caminho):
    doc.save(caminho)
    doc.close()
    return caminho


@pytest.mark.parametrize("rotacao", [90, 180])
@pytest.mark.parametrize("margens", [0.0, 5.0])
def test_pagina_rotacionada_nao_duplica_figura_nem_perde_texto(tmp_path, rotacao, margens):
    origem = fitz.open()
    pagina = origem.new_page()
    _paragrafo(pagina, 90, "Primeiro paragrafo, antes da figura um. Segue como texto no resultado.")
    pagina.insert_image(fitz.Rect(100, 150, 400, 300), stream=_png())
    _paragrafo(pagina, 700, "Segundo paragrafo, bem no pe da pagina. Segue como texto tambem.")
    doc = fitz.open()
    deitada = rotacao == 90
    girada = doc.new_page(width=842 if deitada else 595, height=595 if deitada else 842)
    girada.show_pdf_page(girada.rect, origem, 0, rotate=rotacao)
    girada.set_rotation(rotacao)
    caminho = _salvar(doc, tmp_path / "girado.pdf")

    md = pdf_to_md(caminho, ignorar_margens=margens, modo_imagem=ModoImagem.extrair)

    assert len(_LINK.findall(md)) == 1
    assert "Primeiro" in md and "Segundo" in md


@pytest.mark.parametrize(
    "faixas",
    [
        [fitz.Rect(60, 84, 535, 758)],  # margens brancas: 64% da área
        [fitz.Rect(0, y, 595, y + 210) for y in (0, 210, 420, 630)],  # em faixas
    ],
)
def test_scan_com_carimbo_continua_indo_ao_ocr(tmp_path, monkeypatch, faixas):
    doc = fitz.open()
    pagina = doc.new_page()
    for faixa in faixas:
        pagina.insert_image(faixa, stream=_png(), keep_proportion=False)
    pagina.insert_text((72, 40), "Protocolo 123", fontsize=9)
    caminho = _salvar(doc, tmp_path / "scan.pdf")
    monkeypatch.setattr("core.converter._ocr_pagina", lambda *a, **k: "TEXTO DO OCR")

    md = pdf_to_md(caminho, modo_imagem=ModoImagem.extrair)

    assert "TEXTO DO OCR" in md


def test_tabela_sem_estrutura_mantem_o_texto(tmp_path):
    doc = fitz.open()
    pagina = doc.new_page()
    pagina.insert_text((72, 90), "Item Valor Alfa 10 Beta 20 Gama 30 Delta 40 Epsilon 50 Zeta 60")
    caminho = _salvar(doc, tmp_path / "tabela.pdf")
    texto = "**==> picture [400 x 100] intentionally omitted <==**\n\nAlfa 10<br>Beta 20\n\n"
    chunk = {
        "text": texto,
        "page_boxes": [{"class": "table", "bbox": (72, 75, 472, 175), "pos": (0, len(texto))}],
    }

    with patch("core.converter._extrair_chunks_markdown", return_value=[chunk]):
        md = pdf_to_md(caminho, modo_imagem=ModoImagem.extrair)

    assert "Alfa 10" in md
    assert len(_LINK.findall(md)) == 1


def test_resources_compartilhado_nao_anexa_imagem_de_outra_pagina(tmp_path):
    doc = fitz.open()
    doc.new_page().insert_image(fitz.Rect(100, 100, 400, 250), stream=_png())
    doc.new_page()
    doc.xref_set_key(doc[1].xref, "Resources", doc.xref_get_key(doc[0].xref, "Resources")[1])
    doc = fitz.open(stream=doc.tobytes(), filetype="pdf")
    assert doc[1].get_images(full=True)  # listada, mas não desenhada

    assets, _ = extrair_imagens(doc, 1, tmp_path / "assets")

    assert assets == []


def test_attachments_symlink_nao_derruba_pdf_sem_imagem(tmp_path):
    doc = fitz.open()
    pagina = doc.new_page()
    _paragrafo(pagina, 90, "Pagina so com texto, sem nenhuma imagem para gravar em lugar algum.")
    caminho = _salvar(doc, tmp_path / "texto.pdf")
    (tmp_path / "real").mkdir()
    link = tmp_path / "attachments"
    link.symlink_to(tmp_path / "real")

    md = pdf_to_md(
        caminho, modo_imagem=ModoImagem.extrair, assets_dir=link, md_dir=tmp_path
    )

    assert "Pagina so com texto" in md


def test_prefixo_igual_em_pasta_compartilhada_nao_sobrescreve(tmp_path):
    pasta = preparar_assets_dir(tmp_path / "attachments")

    primeiro, _ = registrar_asset(
        pasta, ColetorAssets(prefixo="a_b__"), "img_p001_0", ".png", b"um", "1"
    )
    segundo, _ = registrar_asset(
        pasta, ColetorAssets(prefixo="a_b__"), "img_p001_0", ".png", b"dois", "1"
    )
    repetido, _ = registrar_asset(
        pasta, ColetorAssets(prefixo="a_b__"), "img_p001_0", ".png", b"um", "1"
    )

    assert primeiro.caminho_disco.read_bytes() == b"um"
    assert segundo.caminho_disco.read_bytes() == b"dois"
    assert repetido.nome == primeiro.nome
