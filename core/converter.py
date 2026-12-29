"""
Converte arquivos PDF em Markdown.
Detecta automaticamente páginas com imagem e aplica OCR.
Feature `--imagens` (PDF-only): extrai imagens embutidas como assets (ADR-0005).
"""
import importlib.util
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import fitz  # PyMuPDF
import pymupdf4llm

from core.glifos_tex import extrair_glifos_tex, reparar_hook_linha
from core.image_assets import AssetImagem, ColetorAssets, ContextoAssets
from core.image_converter import (
    _configurar_tesseract_cmd,
    alt_text_enxuto,
    image_to_md,
    ocr_bytes,
    wikilink_imagem,
)
from core.pdf_images import (
    desenhos,
    extrair_imagens,
    imagens_desenhadas,
    renderizar_figura,
    visivel,
)
from core.quality import reparar_ligaduras
from core.utils import (
    _MAX_BYTES_RENDER_PAGINA,
    ModoImagem,
    _validar_existencia,
)

if TYPE_CHECKING:
    from core.llm_enhancer import ConfigLLM

# Mínimo de caracteres para considerar que uma página tem texto nativo suficiente.
# Abaixo disso, a página só é tratada como scan se _parece_scan confirmar: texto
# curto sem sinal de scan ("Teste de CI.") fica nativo, senão o OCR troca CI por Cl.
_MIN_TEXTO_PAGINA = 50

# Página curta com imagens cobrindo >= esta fração da área é scan (carimbo sobre
# scan). Medido: logo de 40x40 pt numa A4 ~0,3%; scan de página inteira 100%.
# 10% separa logo/ícone de scan sem depender do tamanho exato da imagem.
_FRACAO_IMAGEM_SCAN = 0.10

# Segmentos "c" (curva bézier) em get_drawings() a partir dos quais a página curta
# é texto convertido em curvas. Medido com PyMuPDF: frase de 12 caracteres em
# contornos de glifo (Arial) = 127 curvas; retângulo com cantos arredondados = 4;
# linha + retângulo = 0. Com 60, ~6 glifos em curva já marcam scan e uma página
# comum com alguns botões arredondados continua nativa.
_CURVAS_SCAN = 60

# DPI para renderização de páginas sem texto nativo (para OCR).
_OCR_DPI = 300

# Início do placeholder que o pymupdf4llm deixa no lugar de uma figura
# (imagem, gráfico vetorial, fórmula ou tabela sem estrutura reconhecível).
_MARCA_FIGURA = "**==> picture ["

# Pedaços de um mesmo desenho vetorial ficam a poucos pontos um do outro.
_DISTANCIA_PEDACOS = 50.0
# Eixos e traços soltos ao redor de um gráfico entram no recorte até esta folga.
_FOLGA_TRACOS = 40.0

# Figura que cobre quase a página toda é scan, não figura dentro de texto.
_FRACAO_PAGINA_SCAN = 0.8
# Soma de imagens raster a partir da qual texto curto sobre elas é scan.
# WHY 0,2: scan pequeno com carimbo (A5 numa A4 = 0,4988; cupom = 0,263) ia
# como figura e o texto dele sumia do .md; figura com legenda medida no teste
# cobre ~0,16. Errar para OCR custa pouco (o render da página é anexado).
_FRACAO_SOMA_SCAN = 0.2

# Margem vertical padrão (em % da altura da página) ignorada quando
# --ignorar-margens está ativo. Cobre cabeçalhos e rodapés comuns.
_MARGEM_PADRAO_PCT = 5.0

# pymupdf4llm >= 1.27 roda Tesseract por conta própria nas imagens embutidas
# (use_ocr=True é o default do caminho de layout). O projeto já tem OCR próprio
# controlado por ModoImagem — o do pymupdf4llm só duplica trabalho (~40% do
# tempo de extração) e produz texto pior que o embutido.
#
# `_use_layout` é privado: se o upstream renomear, caímos na detecção pública
# do módulo de layout em vez de desligar o fix em silêncio.
_LAYOUT_ATIVO: bool = getattr(
    pymupdf4llm,
    "_use_layout",
    importlib.util.find_spec("pymupdf.layout") is not None,
)
_KWARGS_EXTRACAO: dict[str, Any] = {"use_ocr": False} if _LAYOUT_ATIVO else {}


def pdf_to_md(
    path: Path,
    ignorar_margens: float = 0.0,
    modo_imagem: ModoImagem = ModoImagem.transcrever,
    assets_dir: Path | None = None,
    md_dir: Path | None = None,
    wikilinks: bool = False,
    prefixo_nome: str = "",
    avisos: list[str] | None = None,
    visao: "ConfigLLM | None" = None,
) -> str:
    """
    Converte um arquivo PDF em string Markdown.

    Estratégia:
    1. Tenta extrair texto via pymupdf4llm.to_markdown()
    2. Para cada página sem texto, ou com texto curto que parece scan
       (`_parece_scan`), aplica OCR via image_converter. Texto curto sem
       sinal de scan segue o caminho nativo das páginas longas
    3. Retorna MD concatenado de todas as páginas

    Args:
        path: Caminho absoluto para o arquivo PDF. Deve existir.
        ignorar_margens: Percentual (0-100) das margens superior e inferior
            a ignorar. 0 = desativado (padrão). Ex: 5.0 ignora 5% do topo
            e 5% do rodapé de cada página (cabeçalhos e rodapés).
        modo_imagem: Política de imagens embutidas (ModoImagem).
            transcrever (default) é byte-idêntico ao comportamento atual.
        assets_dir: Diretório dos assets extraídos (D1). Default: `md_dir/<stem>_assets`.
        md_dir: Diretório do .md de saída — base dos links relativos.
            Default: pai de assets_dir.
        wikilinks: True em modo Obsidian → `![[nome]]` (D1). Assets em
            `assets_dir` (o batch resolve para vault/attachments).
        prefixo_nome: Prefixo dos nomes de asset — usado quando o diretório
            de assets é COMPARTILHADO entre documentos (--assets-dir ou
            Obsidian), evitando colisão de `img_p001_0.png` sob ThreadPool.
        avisos: Lista opcional onde avisos de extração são anexados
            (limites excedidos, imagens ilegíveis).
        visao: Config do LLM com visão para o OCR de páginas-scan. None (padrão)
            = nunca chama o LLM. Só é passado com opt-in (`--llm`/`--llm-fallback`).

    Returns:
        String Markdown com conteúdo extraído.

    Raises:
        FileNotFoundError: Se path não existe.
        ValueError: Se path não é arquivo PDF válido.
        RuntimeError: Se pymupdf falha ao abrir o arquivo.
    """
    _validar_existencia(path)
    _configurar_tesseract_cmd()

    if path.suffix.lower() != ".pdf":
        raise ValueError("Arquivo não é PDF válido")

    contexto = None
    if modo_imagem != ModoImagem.transcrever:
        dir_assets = assets_dir or (path.parent / f"{path.stem}_assets")
        contexto = ContextoAssets(
            modo=modo_imagem,
            coletor=ColetorAssets(prefixo=prefixo_nome),
            assets_dir=dir_assets,
            md_dir=md_dir or dir_assets.parent,
            wikilinks=wikilinks,
            avisos=avisos if avisos is not None else [],
        )

    try:
        doc = fitz.open(str(path))
    except Exception as exc:
        raise RuntimeError("Falha ao abrir PDF — arquivo corrompido ou formato inválido") from exc

    # FIX 3: o fallback silencioso do pymupdf4llm perde headings/tabelas —
    # anexa aviso no mesmo canal que doc_converter usa (contexto.avisos).
    avisos_efetivos = contexto.avisos if contexto is not None else avisos
    chunks = _extrair_chunks_markdown(path, avisos_efetivos)

    try:
        bruto: list[str] = []
        partes = [
            _marcar_pagina(
                num,
                _processar_pagina(doc, num, chunks, ignorar_margens, contexto, bruto, visao),
            )
            for num in range(len(doc))
        ]
        # Glifos TeX (ex.: gancho de quebra de linha) só são lidos se há U+FFFD.
        glifos = extrair_glifos_tex(doc) if any("�" in p for p in partes) else []
    finally:
        doc.close()

    md = "\n\n".join(partes)
    md, n_hook = reparar_hook_linha(md, glifos)
    if n_hook and avisos_efetivos is not None:
        avisos_efetivos.append(
            f"{n_hook} gancho(s) de quebra de linha TeX reparado(s) como ↪ "
            f"(glifo sem ToUnicode no PDF de origem)"
        )
    md, n_reparos = reparar_ligaduras(md, "\n".join(bruto))
    if n_reparos and avisos_efetivos is not None:
        avisos_efetivos.append(
            f"{n_reparos} ligadura(s) tipográfica(s) reparada(s) "
            f"(glifo sem ToUnicode no PDF de origem)"
        )
    return md


def _marcar_pagina(num_pagina: int, texto: str) -> str:
    """Prefixa o texto da página com `<!-- page: N -->` (N 1-based).

    Comentário HTML porque o Obsidian e o Markdown renderizam o marcador como
    invisível: o leitor não vê a linha, mas o número de página fica no arquivo.
    Índice 1-based porque é o número que o usuário vê no leitor de PDF; o
    `num_pagina` do PyMuPDF é 0-based e mostraria "página 0" para a capa.
    Vale também para página vazia: o marcador continua marcando a página.
    """
    return f"<!-- page: {num_pagina + 1} -->\n{texto}"


def _extrair_chunks_markdown(path: Path, avisos: list[str] | None = None) -> list[dict[str, Any]]:
    """
    Extrai Markdown de todas as páginas em uma única passada do pymupdf4llm.

    Antes: to_markdown(str(path), pages=[n]) dentro do loop reabria e
    reparseava o PDF inteiro por página — O(n) parses do documento.

    Fallback graceful: se pymupdf4llm falhar (PDF corrompido, formato exótico),
    retorna lista vazia — o texto bruto do fitz ainda é usado por _processar_pagina.
    FIX 3: o fallback NÃO é mais silencioso — anexa aviso (headings/tabelas
    podem ser perdidos) para o usuário saber que a saída é degradada.
    """
    try:
        chunks = pymupdf4llm.to_markdown(str(path), page_chunks=True, **_KWARGS_EXTRACAO)
        if isinstance(chunks, list):
            return chunks
        _aviso_fallback_pymupdf(avisos)
        return []
    except Exception:
        _aviso_fallback_pymupdf(avisos)
        return []


def _aviso_fallback_pymupdf(avisos: list[str] | None) -> None:
    """Registra o aviso de fallback (FIX 3) — sem lista de avisos, silencioso."""
    if avisos is not None:
        avisos.append(
            "pymupdf4llm falhou ao extrair markdown estruturado — usando texto "
            "bruto do PyMuPDF (headings/tabelas podem ser perdidos)"
        )


def _processar_pagina(
    doc: fitz.Document,
    num_pagina: int,
    chunks: list[dict[str, Any]],
    ignorar_margens: float,
    contexto: ContextoAssets | None = None,
    bruto: list[str] | None = None,
    visao: "ConfigLLM | None" = None,
) -> str:
    """Extrai conteúdo de uma página: texto nativo (filtrado ou não) ou OCR."""
    pagina = doc.load_page(num_pagina)
    texto_pagina = pagina.get_text()

    if bruto is not None:
        bruto.append(texto_pagina)

    chunk = chunks[num_pagina] if num_pagina < len(chunks) else {}
    # Contexto de assets só quando o modo pede as imagens no .md.
    extracao = (
        contexto
        if contexto is not None and contexto.modo in (ModoImagem.extrair, ModoImagem.ambos)
        else None
    )
    if extracao:
        chunk = _caixas_visiveis(doc, num_pagina, pagina, chunk)

    tamanho = len(texto_pagina.strip())
    # Texto curto só vai ao OCR se parecer scan: página sem texto é scan por
    # definição, e _parece_scan só é consultado quando há texto curto. Com as
    # imagens pedidas, figura com legenda também segue nativa (senão viraria
    # texto de OCR), salvo se a fonte estiver quebrada (U+FFFD).
    if (
        tamanho >= _MIN_TEXTO_PAGINA
        or (tamanho > 0 and not _parece_scan(pagina, texto_pagina))
        or (
            extracao
            and "\ufffd" not in texto_pagina
            and _pagina_de_figura(pagina, texto_pagina, chunk)
        )
    ):
        figuras: list[tuple[fitz.Rect, tuple[int, int], str]] = []
        cobertos: set[int] = set()
        if extracao:
            figuras, cobertos = _renderizar_figuras(pagina, num_pagina, chunk, extracao)
        if ignorar_margens > 0:
            texto = _texto_filtrado_margens(pagina, ignorar_margens, figuras)
        else:
            if figuras:
                chunk_com_links = {**chunk, "text": _inserir_figuras(chunk["text"], figuras)}
                chunks = [*chunks[:num_pagina], chunk_com_links, *chunks[num_pagina + 1:]]
            texto = _texto_nativo_pagina(num_pagina, chunks, texto_pagina)
        if extracao:
            texto = _anexar_imagens_embutidas(doc, num_pagina, texto, extracao, cobertos)
        return texto

    # Página-scan (sem texto nativo): OCR do render.
    if contexto is not None and contexto.modo == ModoImagem.ignorar:
        return ""  # modo ignorar: descarta sem OCR (e sem render persistido)
    return _ocr_pagina(pagina, num_pagina, contexto, visao)


def _parece_scan(pagina: fitz.Page, texto: str) -> bool:
    """Diz se uma página com texto curto é scan (carimbo/número sobre imagem).

    Verdadeiro se QUALQUER sinal aparecer:
    - U+FFFD no texto: fonte quebrada, o texto nativo não é confiável;
    - imagens (inline inclusas) cobrindo >= _FRACAO_IMAGEM_SCAN da página;
    - >= _CURVAS_SCAN segmentos de curva: texto convertido em vetor.

    WHY: sem este teste, todo texto curto ia ao OCR, e o OCR troca CI por Cl.
    em texto legível. Imagem somada sem deduplicar sobreposição pode passar
    do limite; isso só torna a página mais propensa a OCR, nunca a perder texto.
    """
    if "\ufffd" in texto:
        return True

    area_pagina = pagina.rect.get_area()
    area_imagens = sum(
        (visivel(pagina, info["bbox"]) & pagina.rect).get_area()
        for info in imagens_desenhadas(pagina)
    )
    if area_imagens >= _FRACAO_IMAGEM_SCAN * area_pagina:
        return True

    return _em_curvas(pagina)


def _em_curvas(pagina: fitz.Page) -> bool:
    """True quando a página tem segmentos de curva de texto convertido em vetor."""
    curvas = sum(
        1 for desenho in desenhos(pagina) for item in desenho["items"] if item[0] == "c"
    )
    return curvas >= _CURVAS_SCAN


def _texto_nativo_pagina(num_pagina: int, chunks: list[dict[str, Any]], texto_bruto: str) -> str:
    """Retorna o Markdown do chunk correspondente, com fallback para texto bruto."""
    if num_pagina < len(chunks):
        md = (chunks[num_pagina].get("text") or "").strip()
        if md:
            return md
    return texto_bruto.strip()


def _caixas_visiveis(
    doc: fitz.Document, num_pagina: int, pagina: fitz.Page, chunk: dict[str, Any]
) -> dict[str, Any]:
    """
    Chunk com as caixas do layout nas coordenadas visíveis da página, as de
    `visivel` e de get_pixmap. Página sem rotação: o layout já está nelas.

    WHY: o pymupdf4llm abre o PDF por conta própria e gira a página com
    remove_rotation; com CropBox o resultado fica deslocado da área visível.
    Girar a página daqui para igualar lança com widget de Rect vazio e corta
    o OCR; converter as caixas não mexe no documento.
    """
    if not pagina.rotation or not chunk.get("page_boxes"):
        return chunk
    matriz = _matriz_layout(doc, num_pagina, pagina) * pagina.rotation_matrix
    caixas = [
        {**caixa, "bbox": tuple(fitz.Rect(caixa["bbox"]) * matriz)}
        for caixa in chunk["page_boxes"]
    ]
    return {**chunk, "page_boxes": caixas}


def _matriz_layout(doc: fitz.Document, num_pagina: int, pagina: fitz.Page) -> fitz.Matrix:
    """Matriz das coordenadas do layout para as da página sem rotação.

    Mede o que o remove_rotation faz numa cópia descartável da página (sem
    anotações, que é onde ele lança), em vez de reproduzir a conta dele.
    """
    def _para_pdf(pag: fitz.Page) -> fitz.Matrix:
        return fitz.Matrix(1, 0, 0, -1, pag.cropbox.x0, pag.mediabox.y1 - pag.cropbox.y0)

    copia = fitz.open()
    try:
        copia.insert_pdf(doc, from_page=num_pagina, to_page=num_pagina, annots=False)
        girada = copia[0]
        antes = _para_pdf(girada)
        inversa = girada.remove_rotation()
        return ~(antes * ~inversa * ~_para_pdf(girada))
    except Exception:
        # Sem a cópia, vale o caso comum (sem CropBox): layout = área visível.
        return pagina.derotation_matrix
    finally:
        copia.close()


def _caixas_de_figura(chunk: dict[str, Any]) -> list[tuple[fitz.Rect, tuple[int, int]]]:
    """(retângulo, trecho do chunk) de cada figura que o layout deixou de fora do texto."""
    texto = chunk.get("text") or ""
    return [
        (fitz.Rect(caixa["bbox"]), caixa["pos"])
        for caixa in chunk.get("page_boxes") or []
        if texto[caixa["pos"][0]:caixa["pos"][1]].startswith(_MARCA_FIGURA)
    ]


def _agrupar_figuras(
    pagina: fitz.Page, chunk: dict[str, Any]
) -> list[tuple[fitz.Rect, tuple[int, int]]]:
    """
    Junta pedaços vizinhos de um desenho vetorial (o layout separa um gráfico em
    uma caixa por barra) e inclui os traços soltos em volta, como os eixos.
    Imagens raster distintas continuam separadas.
    """
    # As caixas do layout estão em coordenadas visíveis; as da página, não.
    rasters = [visivel(pagina, i["bbox"]) for i in imagens_desenhadas(pagina)]

    def _tem_raster(ret: fitz.Rect) -> bool:
        return any(not (ret & r).is_empty for r in rasters)

    grupos: list[tuple[fitz.Rect, tuple[int, int]]] = []
    for ret, (inicio, fim) in _caixas_de_figura(chunk):
        if grupos:
            anterior, (ini_ant, fim_ant) = grupos[-1]
            folga = anterior + (-_DISTANCIA_PEDACOS, -_DISTANCIA_PEDACOS,
                                _DISTANCIA_PEDACOS, _DISTANCIA_PEDACOS)
            # fim_ant == inicio: nenhum texto entre as duas caixas.
            if fim_ant == inicio and not (folga & ret).is_empty and not (
                _tem_raster(anterior) or _tem_raster(ret)
            ):
                grupos[-1] = (anterior | ret, (ini_ant, fim))
                continue
        grupos.append((ret, (inicio, fim)))

    figuras_pos = {pos[0] for _, pos in _caixas_de_figura(chunk)}
    textos = [
        fitz.Rect(c["bbox"]) for c in chunk.get("page_boxes") or []
        if c["pos"][0] not in figuras_pos
    ]
    tracos = [visivel(pagina, d["rect"]) for d in desenhos(pagina)] if grupos else []
    resultado = []
    for ret, pos in grupos:
        if not _tem_raster(ret):
            ret = _incluir_tracos(ret, tracos, textos)
        resultado.append((ret, pos))
    return resultado


def _incluir_tracos(
    ret: fitz.Rect, tracos: list[fitz.Rect], textos: list[fitz.Rect]
) -> fitz.Rect:
    """Estende o recorte até os traços próximos, sem avançar sobre texto."""
    limite = ret + (-_FOLGA_TRACOS, -_FOLGA_TRACOS, _FOLGA_TRACOS, _FOLGA_TRACOS)
    # Comparação manual: uma linha reta tem retângulo "vazio" para o PyMuPDF.
    perto = [
        t for t in tracos
        if t.x0 >= limite.x0 and t.y0 >= limite.y0 and t.x1 <= limite.x1 and t.y1 <= limite.y1
    ]
    if not perto:
        return ret
    ampliado = fitz.Rect(
        min(ret.x0, *(t.x0 - 1 for t in perto)), min(ret.y0, *(t.y0 - 1 for t in perto)),
        max(ret.x1, *(t.x1 + 1 for t in perto)), max(ret.y1, *(t.y1 + 1 for t in perto)),
    )
    if any(not (ampliado & texto).is_empty for texto in textos):
        return ret
    return ampliado


def _ocupa_pagina(pagina: fitz.Page, ret: fitz.Rect) -> bool:
    """True quando a figura cobre quase a página toda (scan, fundo, pôster)."""
    return bool(abs(ret & pagina.rect) >= abs(pagina.rect) * _FRACAO_PAGINA_SCAN)


def _pagina_de_figura(pagina: fitz.Page, texto_pagina: str, chunk: dict[str, Any]) -> bool:
    """
    True para página com pouco texto nativo (ex.: só a legenda) e figura que
    não ocupa a página toda: sem isto ela iria para o OCR e a figura viraria texto.
    """
    # Texto em curvas é scan: como figura, o texto dele não chegaria ao .md.
    if not texto_pagina.strip() or _em_curvas(pagina):
        return False
    caixas = _caixas_de_figura(chunk)
    # WHY: a soma pega scan com margem branca ou fatiado em faixas, em que
    # nenhuma imagem sozinha ocupa a página. Na dúvida vai ao OCR.
    area_raster = sum(
        abs(visivel(pagina, info["bbox"]) & pagina.rect) for info in imagens_desenhadas(pagina)
    )
    if area_raster >= abs(pagina.rect) * _FRACAO_SOMA_SCAN:
        return False
    return bool(caixas) and not any(_ocupa_pagina(pagina, ret) for ret, _ in caixas)


def _renderizar_figuras(
    pagina: fitz.Page, num_pagina: int, chunk: dict[str, Any], contexto: ContextoAssets
) -> tuple[list[tuple[fitz.Rect, tuple[int, int], str]], set[int]]:
    """
    Recorta cada figura da página como PNG (raster e gráfico vetorial, do jeito
    que aparece no PDF) e monta o link.

    Returns:
        ([(retângulo, trecho no chunk, link)], xrefs das imagens embutidas que já
        saíram nos recortes e não devem ser anexadas de novo ao fim da página).
    """
    figuras: list[tuple[fitz.Rect, tuple[int, int], str]] = []
    for indice, (ret, pos) in enumerate(_agrupar_figuras(pagina, chunk)):
        asset, aviso = renderizar_figura(
            pagina, num_pagina, indice, ret, contexto.assets_dir, contexto.coletor
        )
        if aviso:
            contexto.avisos.append(aviso)
        if asset is None:
            continue
        link = _link_imagem(asset, contexto)
        # O layout usa o mesmo marcador para tabela que não conseguiu montar;
        # ali o trecho são os dados dela.
        tabela = any(
            caixa.get("class") == "table" and pos[0] <= caixa["pos"][0] < pos[1]
            for caixa in chunk.get("page_boxes") or []
        )
        if tabela or _ocupa_pagina(pagina, ret):
            # O texto dentro da figura não pode sumir.
            trecho = chunk["text"][pos[0]:pos[1]].partition("\n\n")[2].strip()
            if trecho:
                link = f"{link}\n\n{trecho}"
        figuras.append((ret, pos, link))

    if not figuras:
        return figuras, set()
    dentro: dict[int, bool] = {}
    for info in imagens_desenhadas(pagina, xrefs=True):
        area = visivel(pagina, info["bbox"]) & pagina.rect
        coberta = any(abs(area & ret) >= abs(area) * 0.9 for ret, _, _ in figuras)
        dentro[info["xref"]] = dentro.get(info["xref"], True) and coberta
    return figuras, {xref for xref, coberta in dentro.items() if coberta and xref}


def _inserir_figuras(texto: str, figuras: list[tuple[fitz.Rect, tuple[int, int], str]]) -> str:
    """Troca o placeholder (e o "picture text") de cada figura pelo link, no mesmo lugar."""
    # De trás para frente para os offsets anteriores continuarem válidos.
    for _, (inicio, fim), link in sorted(figuras, key=lambda f: f[1], reverse=True):
        texto = f"{texto[:inicio]}{link}\n\n{texto[fim:]}"
    return texto


def _texto_filtrado_margens(
    pagina: fitz.Page,
    margem_pct: float,
    figuras: list[tuple[fitz.Rect, tuple[int, int], str]] | None = None,
) -> str:
    """Extrai texto da página ignorando blocos dentro da margem superior e inferior."""
    dados = pagina.get_text("dict")
    altura = pagina.rect.height
    margem_px = altura * (margem_pct / 100.0)
    topo_limite = margem_px
    rodape_limite = altura - margem_px

    partes: list[str] = []
    pendentes = sorted(figuras or [], key=lambda f: f[0].y0)
    for block in dados.get("blocks", []):
        if block.get("type") != 0:  # 0 = texto, 1 = imagem
            continue
        # Margem é topo/rodapé do que se vê, não da página sem rotação.
        area = visivel(pagina, block.get("bbox", (0, 0, 0, 0)))
        y0, y1 = area.y0, area.y1
        # Ignora blocks que estão majoritariamente dentro das margens
        if y0 < topo_limite or y1 > rodape_limite:
            continue
        # Texto de dentro de uma figura já aparece na imagem.
        if any(
            abs(area & ret) > abs(area) * 0.5 and not _ocupa_pagina(pagina, ret)
            for ret, _, _ in figuras or []
        ):
            continue
        while pendentes and pendentes[0][0].y0 <= y0:
            partes.append(f"\n{pendentes.pop(0)[2]}\n")
        for line in block.get("lines", []):
            linha = "".join(span.get("text", "") for span in line.get("spans", []))
            if linha.strip():
                partes.append(linha.strip())

    partes.extend(f"\n{link}" for _, _, link in pendentes)
    return "\n".join(partes)


def _ocr_pagina(
    pagina: fitz.Page,
    num_pagina: int = 0,
    contexto: ContextoAssets | None = None,
    visao: "ConfigLLM | None" = None,
) -> str:
    """Renderiza a página como imagem em alta resolução e aplica OCR.

    Em `extrair`/`ambos` (D3): persiste o render 300 dpi como
    `p{n:03d}_full.png` e anexa o link — `get_images()` num scan devolve
    a página inteira como 1 imagem; persistir o render evita duplicação
    de path e dá ao usuário o original da página.
    """
    pix = pagina.get_pixmap(dpi=_OCR_DPI)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        pix.save(str(tmp_path))

    try:
        texto = image_to_md(tmp_path, visao=visao)
    finally:
        tmp_path.unlink(missing_ok=True)

    if contexto is not None and contexto.modo in (ModoImagem.extrair, ModoImagem.ambos):
        texto = _persistir_render_pagina(pix, num_pagina, contexto, texto)

    return texto


def _persistir_render_pagina(
    pix: fitz.Pixmap, num_pagina: int, contexto: ContextoAssets, texto: str
) -> str:
    """Persiste o render da página-scan (D3) e anexa o link ao MD.

    Renders contam no limite anti resource-bomb do documento (coletor):
    um scan de 10k páginas não pode gravar 10k PNGs sem aviso.
    """
    from core.image_assets import gravar_asset
    from core.pdf_images import preparar_assets_dir

    if contexto.coletor.atingiu_limite():
        # FIX 4: guard anti-duplicação — 10k páginas-scan geravam 9.5k
        # avisos idênticos (mesmo padrão de doc_converter._montar_handler).
        if not contexto.aviso_limite_renders:
            contexto.avisos.append(
                "limite de imagens por documento excedido — renders de páginas-scan interrompidos"
            )
            contexto.aviso_limite_renders = True
        return texto

    dados = pix.tobytes("png")
    if len(dados) > _MAX_BYTES_RENDER_PAGINA:
        contexto.avisos.append(
            f"render da página {num_pagina + 1} excede "
            f"{_MAX_BYTES_RENDER_PAGINA // (1024 * 1024)} MB — não persistido"
        )
        return texto

    # Valida/cria o diretório (mesmas regras dos assets: symlink recusado)
    dir_assets = preparar_assets_dir(contexto.assets_dir)

    # Mesma gravação dos assets: em pasta compartilhada não apaga o de outro PDF.
    nome, caminho = gravar_asset(
        dir_assets, contexto.coletor.prefixo, f"p{num_pagina + 1:03d}_full", ".png", dados
    )
    contexto.coletor.total += 1

    return texto.rstrip() + "\n\n" + _link_arquivo(nome, caminho, contexto, f"página {num_pagina + 1}")


def _link_imagem(asset: AssetImagem, contexto: ContextoAssets) -> str:
    """Link de uma imagem, com OCR no alt-text em `ambos`."""
    alt = "imagem"
    if contexto.modo == ModoImagem.ambos and not asset.duplicado:
        alt = alt_text_enxuto(ocr_bytes(asset.dados, asset.extensao))
    return _link_arquivo(
        asset.nome, asset.caminho_disco, contexto, alt, alias_wikilink=True,
    )


def _anexar_imagens_embutidas(
    doc: fitz.Document,
    num_pagina: int,
    texto: str,
    contexto: ContextoAssets,
    cobertos: set[int] | None = None,
) -> str:
    """Anexa ao fim da página as imagens que o layout não posicionou como figura."""
    assets, avisos = extrair_imagens(
        doc, num_pagina, contexto.assets_dir, contexto.coletor, cobertos
    )
    contexto.avisos.extend(avisos)
    if not assets:
        return texto

    links = [_link_imagem(asset, contexto) for asset in assets]

    return texto.rstrip() + "\n\n" + "\n\n".join(links)


def _link_arquivo(
    nome: str,
    caminho_disco: Path,
    contexto: ContextoAssets,
    alt: str,
    alias_wikilink: bool = False,
) -> str:
    """Monta o link do asset: wikilink Obsidian ou ![]() relativo ao MD (D1).

    `alias_wikilink` (só imagens embutidas): o alt vira alias do wikilink,
    `![[nome|texto]]`. O link de render de página não usa alias.
    """
    if contexto.wikilinks:
        if alias_wikilink:
            return wikilink_imagem(nome, alt)
        return f"![[{nome}]]"
    # md_dir precisa estar resolvido: no macOS /var é symlink de /private/var
    # e os caminhos dos assets já saem resolvidos — mistura viraria relpath gigante.
    rel = os.path.relpath(caminho_disco, contexto.md_dir.resolve())
    # Espaço e parênteses no nome do PDF quebram o link Markdown.
    rel = quote(rel, safe="".join(c for c in set(rel) if c not in " ()%#"))
    return f"![{alt}]({rel})"
