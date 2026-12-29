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


def _assinatura_invisivel(doc, pagina):
    """Widget de assinatura com /Rect [0 0 0 0], como o de PDF assinado sem carimbo."""
    widget = doc.get_new_xref()
    doc.update_object(
        widget, f"<</Type/Annot/Subtype/Widget/FT/Sig/T(ass)/Rect[0 0 0 0]/P {pagina.xref} 0 R>>"
    )
    doc.xref_set_key(pagina.xref, "Annots", f"[{widget} 0 R]")
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm", f"<</Fields[{widget} 0 R]>>")


def test_pagina_girada_com_assinatura_invisivel_nao_derruba(tmp_path):
    doc = fitz.open()
    pagina = doc.new_page()
    _paragrafo(pagina, 90, "Primeiro paragrafo, antes da figura um. Segue como texto no resultado.")
    pagina.insert_image(fitz.Rect(100, 150, 400, 300), stream=_png())
    _assinatura_invisivel(doc, pagina)
    pagina.set_rotation(90)
    caminho = _salvar(doc, tmp_path / "assinado.pdf")

    md = pdf_to_md(caminho, modo_imagem=ModoImagem.extrair)

    assert "Primeiro" in md
    assert len(_LINK.findall(md)) == 1


def _girada_com_cropbox(rotacao):
    doc = fitz.open()
    pagina = doc.new_page()
    return doc, pagina, lambda: (
        pagina.set_cropbox(fitz.Rect(20, 30, 580, 800)), pagina.set_rotation(rotacao)
    )


@pytest.mark.parametrize("rotacao", [180, 270])
def test_cropbox_girada_nao_perde_texto_com_margens(tmp_path, rotacao):
    doc, pagina, girar = _girada_com_cropbox(rotacao)
    # Posições medidas: com remove_rotation, 180 perde a primeira e 270 a segunda.
    pagina.insert_text((60, 100), "Primeiro paragrafo, perto da borda esquerda.", fontsize=9)
    pagina.insert_image(fitz.Rect(100, 200, 400, 350), stream=_png())
    pagina.insert_text((400, 700), "Segundo paragrafo, a direita.", fontsize=9)
    girar()
    caminho = _salvar(doc, tmp_path / "crop.pdf")

    md = pdf_to_md(caminho, ignorar_margens=5.0, modo_imagem=ModoImagem.extrair)

    assert "Primeiro" in md and "Segundo" in md


@pytest.mark.parametrize("rotacao", [180, 270])
def test_cropbox_girada_ocr_ve_a_pagina_inteira(tmp_path, monkeypatch, rotacao):
    doc, pagina, girar = _girada_com_cropbox(rotacao)
    pagina.insert_image(pagina.rect, stream=_png(), keep_proportion=False)
    girar()
    caminho = _salvar(doc, tmp_path / "scan.pdf")
    esperado = fitz.open(caminho)[0].get_pixmap(dpi=300).samples
    vistos = []
    monkeypatch.setattr(
        "core.converter.image_to_md",
        lambda png, **k: vistos.append(fitz.Pixmap(str(png)).samples) or "OCR",
    )

    pdf_to_md(caminho, modo_imagem=ModoImagem.extrair, assets_dir=tmp_path / "a")

    assert vistos == [esperado]


@pytest.mark.parametrize("metodo", ["get_image_info", "get_drawings"])
def test_falha_ao_ler_imagens_da_pagina_nao_derruba(tmp_path, monkeypatch, metodo):
    """MuPDF lança ao decodificar JPX corrompido; antes a falha era só daquela imagem."""
    doc = fitz.open()
    pagina = doc.new_page()
    _paragrafo(pagina, 90, "Primeiro paragrafo, antes da figura um. Segue como texto no resultado.")
    pagina.insert_image(fitz.Rect(100, 150, 400, 300), stream=_png())
    caminho = _salvar(doc, tmp_path / "jpx.pdf")

    def _falha(*a, **k):
        raise RuntimeError("code=2: jpx decode failed")

    monkeypatch.setattr(fitz.Page, metodo, _falha)

    md = pdf_to_md(caminho, modo_imagem=ModoImagem.extrair)

    assert "Primeiro" in md
    assert _LINK.findall(md)


def _carimbo(pagina):
    # No rodapé, fora da imagem: carimbo por cima dela faz o layout não ver figura.
    pagina.insert_text((72, 820), "Protocolo 123", fontsize=9)


def _texto_em_curvas(pagina):
    """Bézier em quantidade de uma frase em contorno de glifo (> _CURVAS_SCAN)."""
    forma = pagina.new_shape()
    for i in range(80):
        x, y = 72 + (i % 20) * 22, 300 + (i // 20) * 30
        forma.draw_bezier((x, y), (x + 5, y - 15), (x + 15, y - 15), (x + 20, y))
        forma.finish(fill=(0, 0, 0), closePath=True)
    forma.commit()


@pytest.mark.parametrize(
    "montar",
    [
        _texto_em_curvas,
        # A5 numa A4 (49,88% da área) e cupom fiscal (26,3%).
        lambda p: p.insert_image(fitz.Rect(0, 0, 595, 420.9), stream=_png(), keep_proportion=False),
        lambda p: p.insert_image(fitz.Rect(150, 100, 380, 674), stream=_png(), keep_proportion=False),
    ],
    ids=["curvas", "a5", "cupom"],
)
def test_scan_pequeno_ou_em_curvas_com_carimbo_vai_ao_ocr(tmp_path, monkeypatch, montar):
    doc = fitz.open()
    pagina = doc.new_page()
    montar(pagina)
    _carimbo(pagina)
    caminho = _salvar(doc, tmp_path / "scan.pdf")
    monkeypatch.setattr("core.converter._ocr_pagina", lambda *a, **k: "TEXTO DO OCR")

    md = pdf_to_md(caminho, modo_imagem=ModoImagem.extrair)

    assert "TEXTO DO OCR" in md


def test_render_de_scan_em_pasta_compartilhada_nao_sobrescreve(tmp_path, monkeypatch):
    monkeypatch.setattr("core.converter.image_to_md", lambda *a, **k: "OCR")
    pasta = tmp_path / "attachments"
    arquivos = []
    for nome, cor in (("a b", "red"), ("a_b", "blue")):
        doc = fitz.open()
        pagina = doc.new_page()
        pagina.draw_rect(pagina.rect, fill=fitz.utils.getColor(cor))
        caminho = _salvar(doc, tmp_path / f"{nome}.pdf")
        md = pdf_to_md(
            caminho, modo_imagem=ModoImagem.extrair, assets_dir=pasta, md_dir=tmp_path,
            prefixo_nome="a_b__",
        )
        arquivo = tmp_path / _LINK.findall(md)[0]
        arquivos.append((arquivo, arquivo.read_bytes()))

    (primeiro, bytes_primeiro), (segundo, _) = arquivos
    assert primeiro != segundo
    assert primeiro.read_bytes() == bytes_primeiro


def _com_opacidade(doc, pagina, opacidade):
    pagina.clean_contents()
    conteudo = pagina.read_contents()
    estado = doc.get_new_xref()
    doc.update_object(estado, f"<</Type/ExtGState/ca {opacidade}/CA {opacidade}>>")
    doc.xref_set_key(pagina.xref, "Resources/ExtGState", f"<</G1 {estado} 0 R>>")
    doc.update_stream(pagina.get_contents()[0], b"/G1 gs\n" + conteudo)


def test_imagem_translucida_continua_anexada(tmp_path):
    doc = fitz.open()
    pagina = doc.new_page()
    pagina.insert_image(fitz.Rect(100, 100, 400, 250), stream=_png())
    _com_opacidade(doc, pagina, 0.4)
    doc = fitz.open(stream=doc.tobytes(), filetype="pdf")

    assets, _ = extrair_imagens(doc, 0, tmp_path / "assets")

    assert len(assets) == 1


@pytest.mark.parametrize("rotacao", [90, 180])
def test_cropbox_girada_nao_duplica_figura(tmp_path, rotacao):
    """O layout gira a página com CropBox para um lugar deslocado da área visível."""
    origem = fitz.open()
    pagina = origem.new_page()
    _paragrafo(pagina, 90, "Primeiro paragrafo, antes da figura um. Segue como texto no resultado.")
    pagina.insert_image(fitz.Rect(100, 150, 400, 300), stream=_png())
    _paragrafo(pagina, 600, "Segundo paragrafo, perto do fim da pagina. Segue como texto tambem.")
    doc = fitz.open()
    deitada = rotacao == 90
    girada = doc.new_page(width=842 if deitada else 595, height=595 if deitada else 842)
    girada.show_pdf_page(girada.rect, origem, 0, rotate=rotacao)
    girada.set_cropbox(fitz.Rect(10, 10, girada.rect.x1 - 5, girada.rect.y1 - 15))
    girada.set_rotation(rotacao)
    caminho = _salvar(doc, tmp_path / "girado.pdf")

    md = pdf_to_md(caminho, modo_imagem=ModoImagem.extrair)

    assert len(_LINK.findall(md)) == 1
    assert md.index("Primeiro") < md.index("![") < md.index("Segundo")
