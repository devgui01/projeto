# -*- coding: utf-8 -*-
"""Relatório Apontamento de Produção — OPs de clientes selecionados.

Duas saídas com o MESMO padrão visual dos relatórios Casanova (cabeçalho com
logo, título azul, régua, rodapé com página):
- tela HTML com filtro de clientes;
- PDF (reportlab) para imprimir/arquivar, gerado igual ao relatório mensal.

A fonte é a ObraOP (cadastro/importação), não o rastreio: OP que ainda não
começou também aparece (como "Não iniciada"), porque o apontamento precisa
mostrar o que está por vir.
"""
import io
import os
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Value
from django.db.models.functions import Coalesce, NullIf
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.http import urlencode

from core.models import ObraOP, RastreioOP
from core.views.permissao import requer_rotina

AZUL = '#0b3882'
CINZA_TXT = '#475569'


def _br(valor, casas=2):
    try:
        texto = f'{float(valor):,.{casas}f}'
    except (TypeError, ValueError):
        return '0,00'
    return texto.replace(',', '_').replace('.', ',').replace('_', '.')


def _ops_anotadas():
    """ObraOP com o cliente resolvido (OP -> obra -> nome da obra)."""
    return ObraOP.objects.annotate(
        cliente_rel=Coalesce(
            NullIf('cliente', Value('')),
            'obra__cliente',
            'obra__nome',
        )
    )


def _lista_clientes():
    nomes = (
        _ops_anotadas()
        .exclude(cliente_rel__isnull=True)
        .exclude(cliente_rel='')
        .values_list('cliente_rel', flat=True)
        .distinct()
    )
    return sorted({(n or '').strip() for n in nomes if (n or '').strip()}, key=str.lower)


def _vidro_da_op(op, rastreio):
    """(tipo, texto) da coluna VIDRO: a decisao do rastreio manda."""
    descricao = (op.vidro_descricao or '').strip()
    if not descricao and op.vidros.exists():
        descricao = (op.vidros.first().descricao or '').strip()
    if rastreio and rastreio.tem_vidro is True:
        return 'sim', (f'Sim \u00b7 {descricao}' if descricao else 'Sim')
    if rastreio and rastreio.tem_vidro is False:
        return 'nao', 'N\u00e3o'
    if descricao:
        return 'definir', f'A definir \u00b7 {descricao}'
    return 'definir', 'A definir'


def _selecionados_do_request(request, clientes):
    selecionados = [c.strip() for c in request.GET.getlist('clientes') if c.strip()]
    cliente_unico = (request.GET.get('cliente') or '').strip()
    if cliente_unico and cliente_unico not in selecionados:
        selecionados.append(cliente_unico)
    return [c for c in clientes if c in selecionados]


def _dados(selecionados):
    """Monta linhas e totais para os clientes escolhidos."""
    linhas = []
    valor_total = Decimal('0')
    pecas_total = 0
    por_status = {}

    if not selecionados:
        return linhas, {'ops': 0, 'pecas': 0, 'peso': Decimal('0'), 'por_status': []}

    ops = (
        _ops_anotadas()
        .filter(cliente_rel__in=selecionados)
        .select_related('obra')
        .annotate(n_vidros=Count('vidros'))
        .order_by('cliente_rel', 'obra__codigo', 'codigo_esquadria')
    )
    ids = [op.pk for op in ops]
    rastreios = {r.op_id: r for r in RastreioOP.objects.filter(op_id__in=ids)}

    for op in ops:
        r = rastreios.get(op.pk)
        if r is None:
            setor, status, classe = 'Aguardando início', 'Não iniciada', 'status-sem'
        elif r.status == 'CONCLUIDA':
            setor, status, classe = r.setor_atual_nome, 'Concluída', 'status-concluida'
        elif r.aguardando_saida:
            setor, status, classe = r.setor_atual_nome, 'Liberada', 'status-liberada'
        else:
            setor, status, classe = r.setor_atual_nome, 'Em produção', 'status-producao'

        vidro_tipo, vidro_texto = _vidro_da_op(op, r)
        peso = op.peso or Decimal('0')
        valor_total += peso
        pecas_total += int(op.quantidade or 0)
        por_status[status] = por_status.get(status, 0) + 1

        linhas.append({
            'cliente': op.cliente_rel,
            'obra': op.obra.codigo if op.obra_id else '',
            'obra_nome': op.obra.nome if op.obra_id else '',
            'op': op.codigo_formatado,
            'op_id': op.pk,
            'produto': (op.tipologia or '').strip() or (op.descricao or '').strip(),
            'esquadria': op.codigo_esquadria,
            'vidro': vidro_texto,
            'vidro_tipo': vidro_tipo,
            'setor': setor,
            'status': status,
            'classe': classe,
            'quantidade': op.quantidade or 0,
            'peso': peso,
        })

    totais = {
        'ops': len(linhas),
        'pecas': pecas_total,
        'peso': valor_total,
        'por_status': sorted(por_status.items(), key=lambda x: x[0]),
    }
    return linhas, totais


@login_required(login_url='login')
@requer_rotina('apontamento_producao')
def apontamento_producao(request):
    clientes = _lista_clientes()
    selecionados = _selecionados_do_request(request, clientes)
    linhas, totais = _dados(selecionados)

    contexto = {
        'clientes': clientes,
        'selecionados': selecionados,
        'linhas': linhas,
        'total_ops': totais['ops'],
        'total_pecas': totais['pecas'],
        'total_peso': totais['peso'],
        'por_status': totais['por_status'],
        'querystring': urlencode({'clientes': selecionados}, doseq=True),
    }
    return render(request, 'core/industria/apontamento_producao.html', contexto)


# ---------------------------------------------------------------------------
# PDF — mesmo padrão do relatório mensal (cabeçalho com logo, azul #0b3882)
# ---------------------------------------------------------------------------
def gerar_pdf_apontamento(selecionados, usuario=None):
    """Gera o PDF do apontamento. Retorna (bytes, nome_arquivo)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (BaseDocTemplate, Frame, Image, PageTemplate,
                                    Paragraph, Spacer, Table, TableStyle)

    linhas, totais = _dados(selecionados)
    hoje = date.today()
    nome_arquivo = f'APONTAMENTO_PRODUCAO_{hoje:%Y-%m-%d}.pdf'

    AZUL_C = colors.HexColor(AZUL)
    LINHA = colors.HexColor('#d7dee8')
    ZEBRA = colors.HexColor('#f7f9fc')
    CLARO = colors.HexColor('#eef3fb')

    ss = getSampleStyleSheet()
    st_titulo = ParagraphStyle('t', parent=ss['Title'], fontSize=17, textColor=AZUL_C,
                               alignment=0, spaceAfter=2)
    st_sub = ParagraphStyle('s', parent=ss['Normal'], fontSize=8,
                            textColor=colors.HexColor(CINZA_TXT), leading=10.5)
    st_h = ParagraphStyle('h', parent=ss['Heading2'], fontSize=10.5, textColor=AZUL_C,
                          spaceBefore=8, spaceAfter=3)
    st_cel = ParagraphStyle('c', parent=ss['Normal'], fontSize=6.8, leading=8.2)
    st_cel_b = ParagraphStyle('cb', parent=st_cel, fontName='Helvetica-Bold')
    st_num = ParagraphStyle('n', parent=ss['Normal'], fontSize=15, leading=16, alignment=1,
                            fontName='Helvetica-Bold')
    st_lbl = ParagraphStyle('l', parent=ss['Normal'], fontSize=6.2, leading=7.2, alignment=1,
                            textColor=colors.HexColor('#64748b'))

    # o logo vive em core/static/img (app dir), nao em BASE_DIR/static:
    # resolve pelo finders para funcionar em qualquer layout de deploy.
    from django.contrib.staticfiles import finders
    LOGO = (getattr(settings, 'LOGO_RELATORIO', None)
            or finders.find('img/logo_semfundo.png')
            or os.path.join(str(settings.BASE_DIR), 'core', 'static', 'img', 'logo_semfundo.png'))

    clientes_txt = ', '.join(selecionados) if selecionados else 'nenhum cliente selecionado'
    if len(clientes_txt) > 120:
        clientes_txt = clientes_txt[:117] + '...'

    def pagina(canvas, doc):
        canvas.saveState()
        # faixa branca com a logo
        canvas.setFillColor(colors.white)
        canvas.rect(0, A4[1] - 22 * mm, A4[0], 22 * mm, fill=1, stroke=0)
        if os.path.exists(LOGO):
            try:
                canvas.drawImage(LOGO, 13 * mm, A4[1] - 20 * mm, width=17 * mm,
                                 height=17 * mm, mask='auto', preserveAspectRatio=True,
                                 anchor='sw')
            except Exception:
                pass
        canvas.setFillColor(AZUL_C)
        canvas.setFont('Helvetica-Bold', 13)
        canvas.drawString(34 * mm, A4[1] - 11 * mm, 'APONTAMENTO DE PRODUÇÃO')
        canvas.setFont('Helvetica', 9)
        canvas.setFillColor(colors.HexColor(CINZA_TXT))
        canvas.drawString(34 * mm, A4[1] - 15.5 * mm, clientes_txt)
        canvas.setFont('Helvetica-Bold', 9)
        canvas.setFillColor(AZUL_C)
        canvas.drawRightString(A4[0] - 13 * mm, A4[1] - 11 * mm, f'{hoje:%d/%m/%Y}')
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(colors.HexColor(CINZA_TXT))
        canvas.drawRightString(A4[0] - 13 * mm, A4[1] - 15.5 * mm,
                               'Apontamento de produção · Casanova Esquadrias Prime')
        canvas.setStrokeColor(AZUL_C)
        canvas.setLineWidth(1.2)
        canvas.line(13 * mm, A4[1] - 21 * mm, A4[0] - 13 * mm, A4[1] - 21 * mm)
        # rodapé
        canvas.setStrokeColor(colors.HexColor('#d7dee8'))
        canvas.setLineWidth(0.5)
        canvas.line(13 * mm, 12 * mm, A4[0] - 13 * mm, 12 * mm)
        canvas.setFillColor(colors.HexColor('#64748b'))
        canvas.setFont('Helvetica', 6.8)
        canvas.drawString(13 * mm, 8 * mm,
                          'Casanova Esquadrias Prime'
                          + (f'  ·  emitido por {usuario}' if usuario else '')
                          + f'  ·  {hoje:%d/%m/%Y}')
        canvas.drawRightString(A4[0] - 13 * mm, 8 * mm, f'Página {doc.page}')
        canvas.restoreState()

    buffer = io.BytesIO()
    doc = BaseDocTemplate(buffer, pagesize=A4, leftMargin=13 * mm, rightMargin=13 * mm,
                          topMargin=20 * mm, bottomMargin=15 * mm,
                          title='Apontamento de Produção', author='Casanova Esquadrias')
    doc.addPageTemplates([PageTemplate(id='p', frames=[
        Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id='f')], onPage=pagina)])

    def kpi_box(valor, rotulo, fundo=CLARO):
        p = Table([[Paragraph(f'<font color="{AZUL}"><b>{valor}</b></font>', st_num)],
                   [Paragraph(rotulo, st_lbl)]],
                  colWidths=[doc.width / 4.0 - 3])
        p.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), fundo),
                               ('BOX', (0, 0), (-1, -1), 0.5, LINHA),
                               ('TOPPADDING', (0, 0), (-1, -1), 5),
                               ('BOTTOMPADDING', (0, 0), (-1, -1), 5)]))
        return p

    el = []
    el.append(Paragraph('Apontamento de Produção', st_titulo))
    el.append(Paragraph(
        f'Clientes: {clientes_txt}  ·  emitido em {hoje:%d/%m/%Y}'
        + (f' por {usuario}' if usuario else '')
        + '  ·  base: cadastro de OPs + rastreio', st_sub))
    el.append(Spacer(1, 3 * mm))

    kpis = Table([[kpi_box(str(totais['ops']), 'OPs NO RELATÓRIO'),
                   kpi_box(_br(totais['pecas'], 0), 'PEÇAS'),
                   kpi_box(_br(totais['peso'], 3), 'PESO TOTAL (KG)'),
                   kpi_box(str(len(selecionados)), 'CLIENTES')]],
                 colWidths=[doc.width / 4.0] * 4)
    kpis.setStyle(TableStyle([('LEFTPADDING', (0, 0), (-1, -1), 0),
                              ('RIGHTPADDING', (0, 0), (-1, -1), 3),
                              ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    el.append(kpis)
    el.append(Spacer(1, 3 * mm))

    if totais['por_status']:
        el.append(Paragraph(
            '  ·  '.join(f'{nome}: <b>{qtd}</b>' for nome, qtd in totais['por_status']), st_sub))
        el.append(Spacer(1, 2 * mm))

    cabecalho = ['OBRA', 'OP', 'PRODUTO', 'VIDRO', 'SETOR ATUAL', 'STATUS', 'PESO (KG)']
    dados = [[Paragraph(c, st_cel_b) for c in cabecalho]]
    bandas = []          # faixas de secao por cliente, como no relatorio do fechamento

    atual = None
    for ln in linhas:
        if ln['cliente'] != atual:
            atual = ln['cliente']
            bandas.append(len(dados))
            dados.append([Paragraph(atual, st_cel_b)] + [''] * 6)
        dados.append([
            Paragraph(ln['obra'], st_cel),
            Paragraph(str(ln['op']), st_cel),
            Paragraph(f"{ln['produto']}<br/><font size=6 color=\"#64748b\">{ln['esquadria']}</font>",
                      st_cel),
            Paragraph((ln['vidro'][:38] + '…') if len(ln['vidro']) > 38 else ln['vidro'], st_cel),
            Paragraph(ln['setor'], st_cel),
            Paragraph(ln['status'], st_cel),
            Paragraph(_br(ln['peso'], 3), st_cel),
        ])
    if linhas:
        dados.append([
            Paragraph(f"TOTAL ({totais['ops']} OPs · {_br(totais['pecas'], 0)} peças)", st_cel_b),
            Paragraph('', st_cel), Paragraph('', st_cel), Paragraph('', st_cel),
            Paragraph('', st_cel), Paragraph('', st_cel),
            Paragraph(f"<b>{_br(totais['peso'], 3)}</b>", st_cel_b),
        ])

    larguras = [34 * mm, 22 * mm, 58 * mm, 20 * mm, 18 * mm, 16 * mm, 16 * mm]
    tabela = Table(dados, colWidths=larguras, repeatRows=1)
    estilo = [
        ('BACKGROUND', (0, 0), (-1, 0), AZUL_C),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 6.8),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.25, LINHA),
        ('TOPPADDING', (0, 0), (-1, -1), 2.2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2.2),
        ('ALIGN', (-1, 0), (-1, -1), 'RIGHT'),
    ]
    # zebra apenas nas linhas de OP (nao nas faixas de cliente)
    i = 0
    for idx in range(1, len(dados)):
        if idx in bandas:
            continue
        if i % 2 == 1:
            estilo.append(('BACKGROUND', (0, idx), (-1, idx), ZEBRA))
        i += 1
    for idx in bandas:
        estilo += [
            ('SPAN', (0, idx), (-1, idx)),
            ('BACKGROUND', (0, idx), (-1, idx), CLARO),
            ('TEXTCOLOR', (0, idx), (-1, idx), AZUL_C),
            ('TOPPADDING', (0, idx), (-1, idx), 5),
            ('BOTTOMPADDING', (0, idx), (-1, idx), 2),
        ]
    if linhas:
        estilo += [
            ('SPAN', (0, -1), (-2, -1)),
            ('BACKGROUND', (0, -1), (-1, -1), CLARO),
            ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
            ('LINEABOVE', (0, -1), (-1, -1), 0.8, AZUL_C),
        ]
    tabela.setStyle(TableStyle(estilo))
    el.append(Paragraph('Apontamento por cliente', st_h))
    el.append(tabela)

    if not linhas:
        el.append(Spacer(1, 4 * mm))
        el.append(Paragraph('Nenhuma OP encontrada para os clientes selecionados.', st_sub))

    doc.build(el)
    return buffer.getvalue(), nome_arquivo


@login_required(login_url='login')
@requer_rotina('apontamento_producao')
def apontamento_producao_pdf(request):
    clientes = _lista_clientes()
    selecionados = _selecionados_do_request(request, clientes)
    usuario = request.user.get_full_name() or request.user.username
    conteudo, nome = gerar_pdf_apontamento(selecionados, usuario)
    inline = request.GET.get('inline') == '1'
    resposta = HttpResponse(conteudo, content_type='application/pdf')
    resposta['Content-Disposition'] = (
        ('inline' if inline else 'attachment') + f'; filename="{nome}"'
    )
    return resposta
