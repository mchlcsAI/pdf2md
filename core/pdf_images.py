"""
Extração de imagens embutidas de PDFs (feature `--imagens`).

A maquinaria genérica de assets (dedup D4, nomenclatura D5, limites e
segurança) vive em `core/image_assets.py` — compartilhada com o DOCX
(T19). Aqui ficam só as partes específicas de PDF: leitura de xrefs via
PyMuPDF e normalização de formatos exóticos para PNG.

Segurança (gate Sentinel):
- Path traversal (CWE-22): nomes sempre gerados — metadado do documento
  nunca vira path; extensão passa por allowlist + revalidação na fronteira.
- Resource bomb: limites por documento (chamador) e por imagem (registrar_asset).
- Symlink: diretório de assets que é symlink é recusado.
"""
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF

from core.image_assets import (
    _EXTENSOES_SEGURAS,
    AssetImagem,
    ColetorAssets,
    caminho_seguro,
    preparar_assets_dir,
    registrar_asset,
)

# Resolução do recorte de figura: nítido na tela sem inflar o arquivo.
_DPI_FIGURA = 200

__all__ = [
    "AssetImagem",
    "ColetorAssets",
    "extrair_imagens",
    "imagens_desenhadas",
    "desenhos",
    "visivel",
    "renderizar_figura",
    "preparar_assets_dir",
    "caminho_seguro",
]


def imagens_desenhadas(pagina: fitz.Page, xrefs: bool = False) -> list[dict[str, Any]]:
    """get_image_info que não derruba o arquivo: imagem corrompida (JPX) faz o
    MuPDF lançar para a página inteira; sem a lista, a página segue sem filtro."""
    try:
        return list(pagina.get_image_info(xrefs=xrefs))
    except Exception:
        return []


def desenhos(pagina: fitz.Page) -> list[dict[str, Any]]:
    """get_drawings com a mesma proteção de `imagens_desenhadas`."""
    try:
        return list(pagina.get_drawings())
    except Exception:
        return []


def visivel(pagina: fitz.Page, retangulo: Any) -> fitz.Rect:
    """
    Leva um retângulo de get_text/get_image_info/get_drawings (página sem
    rotação) para as coordenadas visíveis, as mesmas do layout e de get_pixmap.

    WHY: girar a página com remove_rotation lança com widget de Rect vazio e
    perde conteúdo com CropBox; converter as caixas não mexe no documento.
    """
    return fitz.Rect(retangulo) * pagina.rotation_matrix


def _xrefs_desenhados(pagina: fitz.Page) -> set[int]:
    """xrefs das imagens desenhadas na página; 0 = alguma sem identificação."""
    try:
        infos = pagina.get_image_info(xrefs=True)
        pintadas = sum(1 for tipo, _ in pagina.get_bboxlog() if tipo == "fill-image")
    except Exception:
        return {0}  # sem a lista não dá para filtrar: anexa tudo, não perde nada
    xrefs = {info["xref"] for info in infos}
    # get_image_info omite imagem com opacidade < 50%; o bboxlog ainda a conta.
    if pintadas > len(infos):
        xrefs.add(0)
    return xrefs


def _converter_png(doc: fitz.Document, xref: int) -> tuple[bytes, str] | None:
    """
    Normaliza imagem de formato exótico para PNG via Pixmap.

    CMYK/alpha são convertidos para RGB antes da serialização — o PNG
    resultante é sempre legível por qualquer visualizador.
    """
    try:
        pix = fitz.Pixmap(doc, xref)
        if pix.n - pix.alpha > 3:  # CMYK ou paleta estranha → RGB
            pix = fitz.Pixmap(fitz.csRGB, pix)
        dados = pix.tobytes("png")
    except Exception:
        return None
    return dados, ".png"


def _extrair_bruto(doc: fitz.Document, xref: int) -> tuple[bytes, str] | None:
    """
    Extrai (bytes, extensão) da imagem embutida.

    Extensão fora da allowlist → converte para PNG (a extensão e o conteúdo
    são controlados pelo documento — nada disso vira path).
    """
    try:
        extraido = doc.extract_image(xref)
    except Exception:
        return None
    dados = extraido.get("image") or b""
    if not dados:
        return None
    ext = f".{extraido.get('ext')}" if extraido.get("ext") else ".png"
    if ext not in _EXTENSOES_SEGURAS:
        return _converter_png(doc, xref)
    return dados, ext


def _original_fiel(pagina: fitz.Page, recorte: fitz.Rect) -> tuple[int, int] | None:
    """
    (índice, xref) da imagem embutida quando ela é a figura inteira, exatamente
    como aparece na página — aí o arquivo original (resolução cheia) serve.

    Qualquer diferença visível (máscara, rotação, CMYK, texto ou desenho por
    cima, mais de uma imagem) devolve None e a figura é recortada da página.
    """
    # Página girada: o arquivo original apareceria sem a rotação da página.
    if pagina.rotation:
        return None
    infos = [
        i for i in imagens_desenhadas(pagina, xrefs=True)
        if not (fitz.Rect(i["bbox"]) & recorte).is_empty
    ]
    if len(infos) != 1 or not infos[0]["xref"]:
        return None
    info = infos[0]
    if any(abs(a - b) > 3 for a, b in zip(info["bbox"], recorte, strict=True)):
        return None
    a, b, c, d = info["transform"][:4]
    if a <= 0 or d <= 0 or abs(b) > 1e-3 or abs(c) > 1e-3 or info["colorspace"] > 3:
        return None
    embutidas = [(i[0], i[1]) for i in pagina.get_images(full=True)]
    indice, mascara = next(
        ((n, m) for n, (xref, m) in enumerate(embutidas) if xref == info["xref"]),
        (None, None),
    )
    if indice is None or mascara or pagina.get_text(clip=recorte).strip():
        return None
    if any(desenho["rect"].intersects(recorte) for desenho in desenhos(pagina)):
        return None
    return indice, info["xref"]


def renderizar_figura(
    pagina: fitz.Page,
    num_pagina: int,
    indice: int,
    retangulo: fitz.Rect,
    assets_dir: Path,
    coletor: ColetorAssets,
) -> tuple[AssetImagem | None, str | None]:
    """
    Grava uma figura da página: o arquivo embutido original quando ele é a
    figura inteira, senão o recorte em PNG (raster composto ou gráfico vetorial).

    Mesmos limites e nomenclatura gerada dos assets embutidos (D4/D5).

    Returns:
        (asset, aviso) — asset None quando a figura não pôde ser gravada.
    """
    descricao = f"{indice + 1} da página {num_pagina + 1}"
    if coletor.atingiu_limite():
        return None, "limite de imagens por documento excedido — extração interrompida"
    recorte = retangulo & pagina.rect
    if recorte.is_empty:
        return None, None
    try:
        original = _original_fiel(pagina, recorte)
        extraido = _extrair_bruto(pagina.parent, original[1]) if original else None
        if original and extraido:
            nome = f"img_p{num_pagina + 1:03d}_{original[0]}"
            dados, ext = extraido
        else:
            nome = f"fig_p{num_pagina + 1:03d}_{indice}"
            dados = pagina.get_pixmap(clip=recorte, dpi=_DPI_FIGURA).tobytes("png")
            ext = ".png"
    except Exception:
        return None, _aviso_nao_extraida(indice, num_pagina)
    return registrar_asset(
        preparar_assets_dir(assets_dir), coletor, nome, ext, dados, descricao,
    )


def extrair_imagens(
    doc: fitz.Document,
    num_pagina: int,
    assets_dir: Path,
    coletor: ColetorAssets | None = None,
    pular_xrefs: set[int] | None = None,
) -> tuple[list[AssetImagem], list[str]]:
    """
    Extrai as imagens embutidas de uma página para assets_dir.

    Dedup por SHA-256 (D4): o primeiro conteúdo grava o arquivo; usos
    seguintes devolvem o mesmo AssetImagem (sem regravar) — logo de
    rodapé em 200 páginas vira 1 arquivo, 200 links.

    Limites (gate Sentinel): total por documento e bytes por imagem.
    Excedeu → skip + aviso, nunca exceção.

    Args:
        doc: Documento PyMuPDF aberto.
        num_pagina: Índice zero-based da página.
        assets_dir: Diretório de destino (criado se necessário).
        coletor: Estado compartilhado entre páginas do mesmo documento.

    Returns:
        (assets, avisos) — assets com arquivo já gravado em disco.
    """
    coletor = coletor or ColetorAssets()
    pagina = doc.load_page(num_pagina)
    assets: list[AssetImagem] = []
    avisos: list[str] = []

    informacoes = pagina.get_images(full=True)
    # WHY: get_images lista o que está em /Resources, que pode ser do documento
    # inteiro. xref 0 = desenho não identificado; aí não filtra, para não perder.
    desenhadas = _xrefs_desenhados(pagina) if informacoes else set()
    for idx, info in enumerate(informacoes):
        if 0 not in desenhadas and info[0] not in desenhadas:
            continue
        if pular_xrefs and info[0] in pular_xrefs:
            continue
        if coletor.atingiu_limite():
            avisos.append(
                "limite de imagens por documento excedido — extração interrompida"
            )
            break

        extraido = _extrair_bruto(doc, info[0])
        if extraido is None:
            avisos.append(_aviso_nao_extraida(idx, num_pagina))
            continue
        dados, ext = extraido

        # Defesa em profundidade: a extensão vem do documento e a camada de
        # extração não é fronteira confiável — revalida aqui e normaliza PNG.
        if ext not in _EXTENSOES_SEGURAS:
            convertido = _converter_png(doc, info[0])
            if convertido is None:
                avisos.append(_aviso_nao_extraida(idx, num_pagina))
                continue
            dados, ext = convertido

        origem_descricao = f"{idx + 1} da página {num_pagina + 1}"
        asset, aviso = registrar_asset(
            # Só cria a pasta quando há o que gravar.
            preparar_assets_dir(assets_dir), coletor,
            f"img_p{num_pagina + 1:03d}_{idx}", ext, dados, origem_descricao,
        )
        if aviso:
            avisos.append(aviso)
        if asset:
            assets.append(asset)

    return assets, avisos


def _aviso_nao_extraida(idx: int, num_pagina: int) -> str:
    """Aviso único de falha de extração (CWE-209: sem paths do documento)."""
    return f"imagem {idx + 1} da página {num_pagina + 1} não pôde ser extraída"
