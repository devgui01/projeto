"""Relatório mensal de produção — PDF com gráficos (matplotlib) + tabelas detalhadas.

Fonte de verdade: a ROTINA DE RASTREIO.
- Peso concluído = OPs com status CONCLUIDA (chegaram na Expedição).
- Produção do mês = movimentações com saída no período.
- OPs em produção = rastreio não concluído (com setor atual e tempo no setor).
- OPs lançadas no mês sem rastreio (para fechar a conta).

Usado no botão "Relatório PDF do mês" e no fechamento (vai junto no backup).
"""
import os
import tempfile
from datetime import date, timedelta

from django.conf import settings
from django.db.models import Sum

from core.models import MovimentacaoOP, ObraOP, RastreioOP, SetorProducao

META_MENSAL_KG = 25000
AZUL = '#0b3882'
VERDE = '#15803d'
AMBAR = '#b45309'
CINZA_TXT = '#475569'


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def _br(valor, casas=2):
    try:
        texto = f'{float(valor):,.{casas}f}'
    except (TypeError, ValueError):
        return '0,00'
    return texto.replace(',', '_').replace('.', ',').replace('_', '.')


def _periodo(ref):
    if isinstance(ref, str):
        ano, mes = ref.split('-')[:2]
        ref = date(int(ano), int(mes), 1)
    inicio = ref.replace(day=1)
    seguinte = date(inicio.year + 1, 1, 1) if inicio.month == 12 \
        else date(inicio.year, inicio.month + 1, 1)
    return inicio, seguinte - timedelta(days=1)


# ---------------------------------------------------------------------------
# Dados (rastreio de produção)
# ---------------------------------------------------------------------------
def coletar(ref):
    inicio, fim = _periodo(ref)

    movs = list(
        MovimentacaoOP.objects
        .filter(data_saida__date__gte=inicio, data_saida__date__lte=fim)
        .select_related('rastreio')
        .order_by('data_saida')
    )

    ids_mov = {m.rastreio.op_id for m in movs if m.rastreio}
    ops_mov = {o.pk: o for o in ObraOP.objects.filter(pk__in=ids_mov).select_related('obra')}
    rastreios = {r.op_id: r for r in RastreioOP.objects.filter(op_id__in=ids_mov)}

    # última saída por OP no período
    ultima = {}
    for m in movs:
        if not m.rastreio:
            continue
        op_id = m.rastreio.op_id
        atual = ultima.get(op_id)
        if not atual or (m.data_saida and m.data_saida > atual['data']):
            ultima[op_id] = {'data': m.data_saida, 'setor': m.setor_nome or m.setor, 'mesa': m.mesa}

    # --- OPs concluídas ---
    # MESMA REGRA DAS TELAS DO SISTEMA (Rastreio / Mesas / TV):
    # concluída = RastreioOP.status == 'CONCLUIDA' (chegou na Expedição).
    # Não filtrar por data do movimento, senão o número do relatório diverge
    # do KPI que o sistema mostra na tela.
    concluidas = []
    for op_id, info in ultima.items():
        r = rastreios.get(op_id)
        if not (r and r.status == 'CONCLUIDA'):
            continue
        op = ops_mov.get(op_id)
        concluidas.append({
            'codigo': (op.codigo_formatado if op else op_id),
            'obra': (op.obra.codigo if op and op.obra else '—'),
            'cliente': (op.cliente if op else '—') or '—',
            'esquadria': (op.codigo_esquadria if op else '—') or '—',
            'qtd': int(op.quantidade or 0) if op else 0,
            'peso': float(op.peso or 0) if op else 0.0,
            'data': info['data'],
            'mesa': info['mesa'],
        })
    concluidas.sort(key=lambda d: (d['data'] or date.min, d['codigo']))
    peso_concluido = sum(d['peso'] for d in concluidas)

    # --- OPs em produção (produziram no mês, não concluídas) ---
    em_producao = []
    for op_id, r in rastreios.items():
        if r.status == 'CONCLUIDA':
            continue
        op = ops_mov.get(op_id)
        em_producao.append({
            'codigo': (op.codigo_formatado if op else op_id),
            'obra': (op.obra.codigo if op and op.obra else '—'),
            'cliente': (op.cliente if op else '—') or '—',
            'esquadria': (op.codigo_esquadria if op else '—') or '—',
            'qtd': int(op.quantidade or 0) if op else 0,
            'peso': float(op.peso or 0) if op else 0.0,
            'setor': r.setor_atual_nome,
            'tempo': getattr(r, 'tempo_no_setor_atual_formatado', '—'),
            'vidro': 'Sim' if r.tem_vidro else ('Não' if r.tem_vidro is False else '—'),
        })
    em_producao.sort(key=lambda d: -d['peso'])
    peso_em_producao = sum(d['peso'] for d in em_producao)

    # --- lançadas no mês sem rastreio ---
    lancadas = list(ObraOP.objects.filter(
        data_lancamento__date__gte=inicio, data_lancamento__date__lte=fim
    ).select_related('obra').order_by('pk'))
    com_rastreio = set(RastreioOP.objects.filter(
        op_id__in=[o.pk for o in lancadas]).values_list('op_id', flat=True))
    sem_rastreio = [o for o in lancadas if o.pk not in com_rastreio]

    # --- por setor (fluxo) ---
    setores = {s.codigo: s for s in SetorProducao.objects.all()}
    por_setor = {}
    for m in movs:
        d = por_setor.setdefault(m.setor, {
            'nome': m.setor_nome or (setores[m.setor].nome if m.setor in setores else m.setor),
            'ops': set(), 'pecas': 0, 'tempos': [], 'peso': 0.0,
        })
        if m.rastreio:
            d['ops'].add(m.rastreio.op_id)
        d['pecas'] += m.quantidade_produzida or 0
        if m.data_entrada and m.data_saida:
            d['tempos'].append((m.data_saida - m.data_entrada).total_seconds() / 60)
    lista_setores = []
    for chave, d in por_setor.items():
        pesos_ops = [float((ops_mov.get(o).peso if ops_mov.get(o) else 0) or 0) for o in d['ops']]
        lista_setores.append({
            'codigo': chave, 'nome': d['nome'], 'qtd_ops': len(d['ops']),
            'pecas': d['pecas'], 'peso': sum(pesos_ops),
            'tempo_medio': int(sum(d['tempos']) / len(d['tempos'])) if d['tempos'] else 0,
        })
    lista_setores.sort(key=lambda x: -x['peso'])

    # --- por mesa ---
    por_mesa = {}
    for m in movs:
        if m.setor != 'mesa' or not m.mesa:
            continue
        d = por_mesa.setdefault(m.mesa, {'ops': set(), 'pecas': 0, 'tempos': [], 'peso': 0.0})
        if m.rastreio:
            d['ops'].add(m.rastreio.op_id)
        d['pecas'] += m.quantidade_produzida or 0
        if m.data_entrada and m.data_saida:
            d['tempos'].append((m.data_saida - m.data_entrada).total_seconds() / 60)
    lista_mesas = []
    for n in range(1, 9):
        d = por_mesa.get(n, {'ops': set(), 'pecas': 0, 'tempos': [], 'peso': 0.0})
        pesos_ops = [float((ops_mov.get(o).peso if ops_mov.get(o) else 0) or 0) for o in d['ops']]
        lista_mesas.append({
            'mesa': n, 'nome': 'ACM' if n == 8 else f'Mesa {n}',
            'qtd_ops': len(d['ops']), 'pecas': d['pecas'],
            'peso': sum(pesos_ops),
            'tempo_medio': int(sum(d['tempos']) / len(d['tempos'])) if d['tempos'] else 0,
        })

    # --- OPs por mesa (detalhado) ---
    ops_mesa = {}
    for m in movs:
        if m.setor != 'mesa' or not m.mesa or not m.rastreio:
            continue
        op = ops_mov.get(m.rastreio.op_id)
        if not op:
            continue
        dm = ops_mesa.setdefault(m.mesa, {})
        if op.pk in dm:
            dm[op.pk]['pecas'] += int(m.quantidade_produzida or 0)
            dm[op.pk]['movs'] += 1
            continue
        dm[op.pk] = {
            'codigo': op.codigo_formatado or op.pk,
            'cliente': (op.cliente or '-').strip() or '-',
            'qtd': int(op.quantidade or 0),
            'peso': float(op.peso or 0),
            'pecas': int(m.quantidade_produzida or 0),
            'status': m.rastreio.status,
            'movs': 1,
        }

    # --- todas as OPs lançadas, agrupadas por cliente ---
    rast_todos = {r.op_id: r for r in RastreioOP.objects.filter(
        op_id__in=[o.pk for o in lancadas])}
    por_cliente = {}
    for o in lancadas:
        r = rast_todos.get(o.pk)
        cli = (o.cliente or '-').strip() or '-'
        por_cliente.setdefault(cli, []).append({
            'codigo': o.codigo_formatado or o.pk,
            'qtd': int(o.quantidade or 0),
            'peso': float(o.peso or 0),
            'status': r.status if r else 'SEM RASTREIO',
            'data': (ultima.get(o.pk) or {}).get('data'),
        })

    # --- produção diária (peso concluído por dia) ---
    dias = (fim - inicio).days + 1
    por_dia = [0.0] * dias
    for c in concluidas:
        if c['data']:
            idx = (c['data'].date() - inicio).days
            if 0 <= idx < dias:
                por_dia[idx] += c['peso']

    # --- OPs por setor atual (snapshot do rastreio) ---
    em_andamento = RastreioOP.objects.exclude(status='CONCLUIDA')
    por_setor_atual = {}
    for r in em_andamento:
        nome = r.setor_atual_nome or 'Sem setor'
        por_setor_atual[nome] = por_setor_atual.get(nome, 0) + 1

    # --- clientes/obras ---
    resumo_clientes = {}
    for c in concluidas:
        rc = resumo_clientes.setdefault(c['cliente'], {'ops': 0, 'peso': 0.0})
        rc['ops'] += 1
        rc['peso'] += c['peso']
    clientes = sorted(resumo_clientes.items(), key=lambda kv: -kv[1]['peso'])[:10]

    pecas = sum((m.quantidade_produzida or 0) for m in movs)
    return {
        'inicio': inicio, 'fim': fim, 'dias': dias,
        'concluidas': concluidas, 'em_producao': em_producao, 'sem_rastreio': sem_rastreio,
        'qtd_lancadas': len(lancadas), 'qtd_concluidas': len(concluidas),
        'peso_lancado': float(sum(float(o.peso or 0) for o in lancadas)),
        'qtd_em_producao': len(em_producao), 'qtd_sem_rastreio': len(sem_rastreio),
        'peso_concluido': peso_concluido, 'peso_em_producao': peso_em_producao,
        'pecas': pecas, 'meta': META_MENSAL_KG,
        'perc_meta': (peso_concluido / META_MENSAL_KG * 100) if META_MENSAL_KG else 0,
        'por_setor': lista_setores, 'por_mesa': lista_mesas,
        'ops_mesa': ops_mesa, 'por_cliente': por_cliente,
        'por_dia': por_dia, 'por_setor_atual': por_setor_atual,
        'clientes': clientes, 'movs': len(movs),
    }


# ---------------------------------------------------------------------------
# Gráficos (matplotlib -> PNG)
# ---------------------------------------------------------------------------
def _gerar_graficos(d, pasta):
    os.environ.setdefault('MPLCONFIGDIR', os.path.join(tempfile.gettempdir(), 'mpl-casanova'))
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    plt.rcParams.update({
        'font.family': 'DejaVu Sans', 'font.size': 8,
        'axes.edgecolor': '#cbd5e1', 'axes.labelcolor': CINZA_TXT,
        'xtick.color': CINZA_TXT, 'ytick.color': CINZA_TXT,
        'axes.spines.top': False, 'axes.spines.right': False,
    })
    mil = FuncFormatter(lambda v, p: f'{v:,.0f}'.replace(',', '.'))
    arquivos = {}

    # 1) produção diária
    fig, ax = plt.subplots(figsize=(7.4, 2.1), dpi=200)
    xs = list(range(1, d['dias'] + 1))
    ax.bar(xs, d['por_dia'], color=AZUL, width=0.8)
    ax.set_xticks([x for x in xs if x in (1, 5, 10, 15, 20, 25, d['dias'])])
    ax.set_ylabel('kg concluídos')
    ax.yaxis.set_major_formatter(mil)
    ax.grid(axis='y', color='#e2e8f0', linewidth=.5)
    ax.set_axisbelow(True)
    ax.set_title('Peso concluído por dia (kg)', color=AZUL, fontsize=9, loc='left', fontweight='bold')
    fig.tight_layout()
    f1 = os.path.join(pasta, 'g_dia.png')
    fig.savefig(f1); plt.close(fig)
    arquivos['dia'] = f1

    # 2) peso por mesa
    fig, ax = plt.subplots(figsize=(3.6, 2.1), dpi=200)
    nomes = [m['nome'] for m in d['por_mesa']]
    valores = [m['peso'] for m in d['por_mesa']]
    cores = ['#94a3b8' if v == 0 else AZUL for v in valores]
    barras = ax.barh(nomes[::-1], valores[::-1], color=cores[::-1], height=.62)
    for b, v in zip(barras, valores[::-1]):
        if v:
            ax.text(v, b.get_y() + b.get_height() / 2, f' {v:,.0f}'.replace(',', '.'),
                    va='center', fontsize=6.5, color=CINZA_TXT)
    ax.set_xlim(0, max(valores + [1]) * 1.28)
    ax.xaxis.set_major_formatter(mil)
    ax.grid(axis='x', color='#e2e8f0', linewidth=.5)
    ax.set_axisbelow(True)
    ax.set_title('Peso por mesa (kg)', color=AZUL, fontsize=9, loc='left', fontweight='bold')
    fig.tight_layout()
    f2 = os.path.join(pasta, 'g_mesa.png')
    fig.savefig(f2); plt.close(fig)
    arquivos['mesa'] = f2

    # 3) OPs por setor atual (rastreio)
    if d['por_setor_atual']:
        fig, ax = plt.subplots(figsize=(3.6, 2.1), dpi=200)
        itens = sorted(d['por_setor_atual'].items(), key=lambda kv: -kv[1])
        nomes = [k for k, _ in itens]
        vals = [v for _, v in itens]
        ax.barh(nomes[::-1], vals[::-1], color=VERDE, height=.62)
        for i, v in enumerate(vals[::-1]):
            ax.text(v, i, f' {v}', va='center', fontsize=7, color=CINZA_TXT)
        ax.set_xlim(0, max(vals + [1]) * 1.25)
        ax.grid(axis='x', color='#e2e8f0', linewidth=.5)
        ax.set_axisbelow(True)
        ax.set_title('OPs em produção por setor (agora)', color=AZUL, fontsize=9,
                     loc='left', fontweight='bold')
        fig.tight_layout()
        f3 = os.path.join(pasta, 'g_setor_atual.png')
        fig.savefig(f3); plt.close(fig)
        arquivos['setor_atual'] = f3

    # 4) tempo médio por setor
    if d['por_setor']:
        fig, ax = plt.subplots(figsize=(3.6, 2.1), dpi=200)
        itens = sorted(d['por_setor'], key=lambda s: s['tempo_medio'])
        nomes = [s['nome'] for s in itens]
        vals = [s['tempo_medio'] for s in itens]
        ax.barh(nomes, vals, color=AMBAR, height=.62)
        for i, v in enumerate(vals):
            ax.text(v, i, f' {v}', va='center', fontsize=7, color=CINZA_TXT)
        ax.set_xlim(0, max(vals + [1]) * 1.25)
        ax.grid(axis='x', color='#e2e8f0', linewidth=.5)
        ax.set_axisbelow(True)
        ax.set_title('Tempo médio por setor (min)', color=AZUL, fontsize=9,
                     loc='left', fontweight='bold')
        fig.tight_layout()
        f4 = os.path.join(pasta, 'g_tempo.png')
        fig.savefig(f4); plt.close(fig)
        arquivos['tempo'] = f4

    return arquivos


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
def gerar_pdf_mes(ref, usuario=None, destino=None):
    """Gera o PDF do mês. Retorna (caminho, nome_arquivo)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (BaseDocTemplate, CondPageBreak, Frame, Image,
                                    PageTemplate, Paragraph, Spacer, Table, TableStyle)

    d = coletar(ref)
    inicio, fim = d['inicio'], d['fim']

    pasta = getattr(settings, 'BACKUP_MES_DIR', None) or os.path.join(
        str(settings.BASE_DIR), 'backups_mensais')
    os.makedirs(pasta, exist_ok=True)
    nome_arquivo = f'RELATORIO_PRODUCAO_{inicio:%Y-%m}.pdf'
    caminho = destino or os.path.join(pasta, nome_arquivo)

    tmp = tempfile.mkdtemp(prefix='rel_casanova_')
    graficos = _gerar_graficos(d, tmp)

    AZUL_C = colors.HexColor(AZUL)
    VERDE_C = colors.HexColor(VERDE)
    LINHA = colors.HexColor('#d7dee8')
    ZEBRA = colors.HexColor('#f7f9fc')
    CLARO = colors.HexColor('#eef3fb')

    ss = getSampleStyleSheet()
    st_titulo = ParagraphStyle('t', parent=ss['Title'], fontSize=17, textColor=AZUL_C,
                               alignment=0, spaceAfter=2)
    st_sub = ParagraphStyle('s', parent=ss['Normal'], fontSize=8, textColor=colors.HexColor(CINZA_TXT),
                            leading=10.5)
    st_h = ParagraphStyle('h', parent=ss['Heading2'], fontSize=10.5, textColor=AZUL_C,
                          spaceBefore=8, spaceAfter=3)
    st_cel = ParagraphStyle('c', parent=ss['Normal'], fontSize=6.8, leading=8.2)
    st_cel_b = ParagraphStyle('cb', parent=st_cel, fontName='Helvetica-Bold')
    st_num = ParagraphStyle('n', parent=ss['Normal'], fontSize=15, leading=16, alignment=1,
                            fontName='Helvetica-Bold')
    st_lbl = ParagraphStyle('l', parent=ss['Normal'], fontSize=6.2, leading=7.2, alignment=1,
                            textColor=colors.HexColor('#64748b'))

    LOGO = getattr(settings, 'LOGO_RELATORIO', None) or os.path.join(
        str(settings.BASE_DIR), 'static', 'img', 'logo_casanova.png')

    def pagina(canvas, doc):
        MESES = {1: 'Janeiro', 2: 'Fevereiro', 3: 'Março', 4: 'Abril', 5: 'Maio',
                 6: 'Junho', 7: 'Julho', 8: 'Agosto', 9: 'Setembro', 10: 'Outubro',
                 11: 'Novembro', 12: 'Dezembro'}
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
        canvas.drawString(34 * mm, A4[1] - 11 * mm, 'RELATÓRIO DE PRODUÇÃO')
        canvas.setFont('Helvetica', 9)
        canvas.setFillColor(colors.HexColor(CINZA_TXT))
        canvas.drawString(34 * mm, A4[1] - 15.5 * mm,
                          f'{MESES[inicio.month]} de {inicio.year}')
        canvas.setFont('Helvetica-Bold', 9)
        canvas.setFillColor(AZUL_C)
        canvas.drawRightString(A4[0] - 13 * mm, A4[1] - 11 * mm,
                               f'{inicio:%d/%m/%Y} a {fim:%d/%m/%Y}')
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(colors.HexColor(CINZA_TXT))
        canvas.drawRightString(A4[0] - 13 * mm, A4[1] - 15.5 * mm,
                               'Rastreio de produção · Casanova Esquadrias Prime')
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
                          + f'  ·  {date.today():%d/%m/%Y}')
        canvas.drawRightString(A4[0] - 13 * mm, 8 * mm, f'Página {doc.page}')
        canvas.restoreState()

    doc = BaseDocTemplate(caminho, pagesize=A4, leftMargin=13 * mm, rightMargin=13 * mm,
                          topMargin=20 * mm, bottomMargin=15 * mm,
                          title=f'Relatório de produção {inicio:%m/%Y}',
                          author='Casanova Esquadrias')
    doc.addPageTemplates([PageTemplate(id='p', frames=[
        Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id='f')], onPage=pagina)])

    def tab(linhas, larguras, direita=(), total=False, rodape=None):
        t = Table(linhas, colWidths=larguras, repeatRows=1)
        e = [('BACKGROUND', (0, 0), (-1, 0), AZUL_C),
             ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
             ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
             ('FONTSIZE', (0, 0), (-1, -1), 6.8),
             ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
             ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, ZEBRA]),
             ('GRID', (0, 0), (-1, -1), 0.25, LINHA),
             ('TOPPADDING', (0, 0), (-1, -1), 2.2),
             ('BOTTOMPADDING', (0, 0), (-1, -1), 2.2)]
        for i in direita:
            e.append(('ALIGN', (i, 0), (i, -1), 'RIGHT'))
        if total:
            e += [('BACKGROUND', (0, -1), (-1, -1), CLARO),
                  ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
                  ('LINEABOVE', (0, -1), (-1, -1), 0.8, AZUL_C)]
        if rodape:
            pass
        t.setStyle(TableStyle(e))
        return t

    def kpi_box(valor, rotulo, cor=None, fundo=CLARO):
        c = cor or AZUL
        hexcor = str(c)[1:] if str(c).startswith('#') else '0b3882'
        p = Table([[Paragraph(f'<font color="#{hexcor}"><b>{valor}</b></font>', st_num)],
                   [Paragraph(rotulo, st_lbl)]],
                  colWidths=[doc.width / 4.0 - 3])
        p.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), fundo),
                               ('BOX', (0, 0), (-1, -1), 0.5, LINHA),
                               ('TOPPADDING', (0, 0), (-1, -1), 5),
                               ('BOTTOMPADDING', (0, 0), (-1, -1), 5)]))
        return p

    el = []
    el.append(Paragraph('Relatório de Produção Mensal', st_titulo))
    el.append(Paragraph(
        f'{inicio:%d/%m/%Y} a {fim:%d/%m/%Y} · emitido em {date.today():%d/%m/%Y}'
        + (f' por {usuario}' if usuario else '') + ' · base: rastreio de produção', st_sub))
    el.append(Spacer(1, 3 * mm))

    # ---- destaque: peso concluído ----
    destaque = Table([
        [Paragraph('<font size=7.5 color="#475569">PESO CONCLUÍDO (PRODUZIDO) NO MÊS</font>',
                   st_sub),
         Paragraph(f'<font size=19 color="{VERDE}"><b>{_br(d["peso_concluido"])} kg</b></font>', st_sub)],
        [Paragraph(f'{d["qtd_concluidas"]} OPs concluídas · {_br(d["perc_meta"], 1)}% da meta '
                   f'de {_br(d["meta"], 0)} kg', st_sub), ''],
    ], colWidths=[doc.width * .42, doc.width * .58])
    destaque.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#ecfdf5')),
        ('BOX', (0, 0), (-1, -1), 1.1, VERDE_C),
        ('SPAN', (0, 1), (1, 1)),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    el.append(destaque)
    el.append(Spacer(1, 1.5 * mm))
    el.append(Paragraph(
        f'Peso total lançado no mês: <b>{_br(d["peso_lancado"])} kg</b>  ·  '
        f'concluído: <b>{_br(d["peso_concluido"])} kg</b>  ·  '
        f'em produção: <b>{_br(d["peso_em_producao"])} kg</b>  ·  '
        f'sem rastreio: {d["qtd_sem_rastreio"]} OPs  ·  '
        f'meta: <b>{_br(d["meta"], 0)} kg</b>  ·  '
        f'a realizar: <b>{_br(max(0, d["meta"] - d["peso_concluido"]))} kg</b>', st_sub))
    el.append(Spacer(1, 3 * mm))

    # ---- KPIs ----
    linha_kpi = Table([[kpi_box(str(d['qtd_lancadas']), 'OPs LANÇADAS NO MÊS'),
                        kpi_box(str(d['qtd_concluidas']), 'OPs CONCLUÍDAS', VERDE_C,
                                colors.HexColor('#ecfdf5')),
                        kpi_box(_br(d['pecas'], 0), 'PEÇAS PRODUZIDAS'),
                        kpi_box(_br(d['peso_em_producao']), 'KG EM PRODUÇÃO', AMBAR,
                                colors.HexColor('#fffbeb'))]],
                      colWidths=[doc.width / 4.0] * 4)
    linha_kpi.setStyle(TableStyle([('LEFTPADDING', (0, 0), (-1, -1), 0),
                                   ('RIGHTPADDING', (0, 0), (-1, -1), 3),
                                   ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    el.append(linha_kpi)
    el.append(Spacer(1, 3 * mm))

    # ---- gráfico diário ----
    if any(d['por_dia']):
        el.append(Image(graficos['dia'], width=doc.width, height=doc.width * 2.1 / 7.4))
        el.append(Spacer(1, 2 * mm))
    else:
        aviso = Table([[Paragraph(
            '<b>Nenhuma OP concluída neste mês até o momento.</b> O peso concluído só entra '
            'quando a OP chega na <b>Expedição</b> (fim do fluxo).'
            + (f' Já existem <b>{_br(d["peso_em_producao"])} kg</b> em produção '
               f'({d["qtd_em_producao"]} OPs) — lista no fim do relatório.'
               if d['qtd_em_producao'] else ''), st_sub)]], colWidths=[doc.width])
        aviso.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fff7ed')),
            ('BOX', (0, 0), (-1, -1), 0.7, colors.HexColor('#d97706')),
            ('LEFTPADDING', (0, 0), (-1, -1), 9),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]))
        el.append(aviso)
        el.append(Spacer(1, 2 * mm))

    # ---- gráficos lado a lado ----
    par = []
    if 'mesa' in graficos:
        par.append(Image(graficos['mesa'], width=doc.width * .49, height=doc.width * .49 * 2.1 / 3.6))
    if 'setor_atual' in graficos:
        par.append(Image(graficos['setor_atual'], width=doc.width * .49,
                         height=doc.width * .49 * 2.1 / 3.6))
    if par:
        largura_total = doc.width * .49 * len(par) + 4 * (len(par) - 1)
        t = Table([par], colWidths=[doc.width * .49] * len(par))
        t.setStyle(TableStyle([('LEFTPADDING', (0, 0), (-1, -1), 0),
                               ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                               ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
        el.append(t)

    # ---- resumo por setor ----
    if d['por_setor']:
        el.append(CondPageBreak(45 * mm))
        el.append(Paragraph('Fluxo por setor no mês', st_h))
        linhas = [['Setor', 'OPs', 'Peças', 'Peso (kg)', 'Tempo médio (min)']]
        for s in d['por_setor']:
            linhas.append([s['nome'], str(s['qtd_ops']), _br(s['pecas'], 0),
                           _br(s['peso']), str(s['tempo_medio'])])
        linhas.append(['TOTAL (peças produzidas)', '—', _br(d['pecas'], 0), '—', '—'])
        el.append(tab(linhas, [doc.width * .34, doc.width * .12, doc.width * .16,
                               doc.width * .20, doc.width * .18],
                      direita=(1, 2, 3, 4), total=True))
        el.append(Paragraph('Peso do setor = peso das OPs que passaram por ele. '
                            'Não somar entre setores (a mesma OP conta em cada etapa).', st_sub))

    # ---- tempo médio por setor (gráfico) ----
    if 'tempo' in graficos:
        el.append(Spacer(1, 2 * mm))
        el.append(Image(graficos['tempo'], width=doc.width * .55,
                        height=doc.width * .55 * 2.1 / 3.6))

    # ---- produção por mesa (tabela) ----
    if any(m['qtd_ops'] for m in d['por_mesa']):
        el.append(Paragraph('Produção por mesa', st_h))
        linhas = [['Mesa', 'OPs', 'Peças', 'Peso (kg)', 'Tempo médio (min)']]
        for m in d['por_mesa']:
            linhas.append([m['nome'], str(m['qtd_ops']), _br(m['pecas'], 0),
                           _br(m['peso']), str(m['tempo_medio'])])
        linhas.append(['TOTAL', str(sum(m['qtd_ops'] for m in d['por_mesa'])),
                       _br(sum(m['pecas'] for m in d['por_mesa']), 0),
                       _br(sum(m['peso'] for m in d['por_mesa'])), ''])
        el.append(tab(linhas, [doc.width * .34, doc.width * .12, doc.width * .16,
                               doc.width * .20, doc.width * .18],
                      direita=(1, 2, 3, 4), total=True))
        el.append(Paragraph(
            'Peso por mesa = peso das OPs que passaram pela mesa no mês. Não é o peso concluído: '
            'uma OP pode passar na mesa num mês e ser concluída no seguinte.', st_sub))

    # ---- detalhado: o que cada mesa produziu ----
    if d.get('ops_mesa'):
        el.append(CondPageBreak(45 * mm))
        el.append(Paragraph('O que cada mesa produziu — detalhado', st_h))
        for numero in sorted(d['ops_mesa']):
            ops = sorted(d['ops_mesa'][numero].values(), key=lambda o: -o['peso'])
            total_kg = sum(o['peso'] for o in ops)
            total_pc = sum(o['pecas'] for o in ops)
            nome_mesa = 'ACM' if numero == 8 else f'Mesa {numero}'
            el.append(Paragraph(
                f'<b>{nome_mesa}</b> — {len(ops)} OPs · {_br(total_kg)} kg · {total_pc} peças',
                ParagraphStyle('ms', parent=st_cel_b, fontSize=8, textColor=AZUL_C,
                               spaceBefore=5, spaceAfter=2)))
            linhas = [['OP', 'Cliente', 'Qtd', 'Peso (kg)', 'Peças', 'Situação']]
            for o in ops:
                linhas.append([
                    Paragraph(str(o['codigo'])[:30], st_cel),
                    Paragraph(str(o['cliente'])[:24], st_cel),
                    str(o['qtd']), _br(o['peso']), str(o['pecas']),
                    'Concluída' if o['status'] == 'CONCLUIDA' else 'Em produção',
                ])
            linhas.append(['SUBTOTAL', '', str(sum(o['qtd'] for o in ops)),
                           _br(total_kg), str(total_pc), ''])
            el.append(tab(linhas, [doc.width * .30, doc.width * .30, doc.width * .07,
                                   doc.width * .14, doc.width * .07, doc.width * .12],
                          direita=(2, 3, 4), total=True))

    # ---- clientes ----
    if d['clientes']:
        el.append(Paragraph('Principais clientes (peso concluído)', st_h))
        linhas = [['Cliente', 'OPs', 'Peso (kg)', '% do mês']]
        for nome, info in d['clientes']:
            pct = (info['peso'] / d['peso_concluido'] * 100) if d['peso_concluido'] else 0
            linhas.append([Paragraph(str(nome)[:52], st_cel), str(info['ops']),
                           _br(info['peso']), _br(pct, 1) + '%'])
        el.append(tab(linhas, [doc.width * .52, doc.width * .12, doc.width * .20,
                               doc.width * .16], direita=(1, 2, 3)))

    # ---- OPs concluídas ----
    el.append(CondPageBreak(45 * mm))
    el.append(Paragraph(f'OPs concluídas no mês — detalhado ({d["qtd_concluidas"]})', st_h))
    if d['concluidas']:
        linhas = [['OP', 'Concluída em', 'Cliente', 'Esquadria', 'Qtd', 'Peso (kg)']]
        for c in d['concluidas']:
            linhas.append([
                Paragraph(str(c['codigo'])[:24], st_cel_b),
                c['data'].strftime('%d/%m/%Y') if c['data'] else '—',
                Paragraph(str(c['cliente'])[:26], st_cel),
                Paragraph(str(c['esquadria'])[:22], st_cel),
                str(c['qtd']), _br(c['peso']),
            ])
        linhas.append(['TOTAL', '', '', '', str(sum(c['qtd'] for c in d['concluidas'])),
                       _br(d['peso_concluido'])])
        el.append(tab(linhas, [doc.width * .21, doc.width * .10, doc.width * .27,
                               doc.width * .24, doc.width * .05, doc.width * .13],
                      direita=(4, 5), total=True))
    else:
        el.append(Paragraph('Nenhuma OP concluída neste mês até o momento.', st_sub))

    # ---- OPs em produção ----
    if d['em_producao']:
        el.append(CondPageBreak(45 * mm))
        el.append(Paragraph(f'OPs em produção — ainda não concluídas ({d["qtd_em_producao"]})', st_h))
        linhas = [['OP', 'Cliente', 'Esquadria', 'Qtd', 'Peso (kg)', 'Setor atual', 'No setor']]
        for e in d['em_producao']:
            linhas.append([
                Paragraph(str(e['codigo'])[:22], st_cel_b),
                Paragraph(str(e['cliente'])[:22], st_cel),
                Paragraph(str(e['esquadria'])[:18], st_cel),
                str(e['qtd']), _br(e['peso']),
                Paragraph(str(e['setor'])[:14], st_cel),
                Paragraph(str(e['tempo'])[:11], st_cel),
            ])
        linhas.append(['TOTAL', '', '', str(sum(e['qtd'] for e in d['em_producao'])),
                       _br(d['peso_em_producao']), '', ''])
        el.append(tab(linhas, [doc.width * .17, doc.width * .24, doc.width * .20,
                               doc.width * .05, doc.width * .11, doc.width * .13,
                               doc.width * .10], direita=(3, 4), total=True))

    # ---- OPs sem rastreio ----
    if d['sem_rastreio']:
        el.append(CondPageBreak(45 * mm))
        el.append(Paragraph(f'OPs lançadas no mês que não entraram no rastreio ({d["qtd_sem_rastreio"]})', st_h))
        linhas = [['OP', 'Cliente', 'Obra', 'Esquadria', 'Qtd', 'Peso (kg)']]
        for o in d['sem_rastreio']:
            linhas.append([
                Paragraph(str(o.codigo_formatado or o.pk)[:26], st_cel_b),
                Paragraph(str(o.cliente or '—')[:24], st_cel),
                Paragraph(str(o.obra.codigo if o.obra else '—')[:18], st_cel),
                Paragraph(str(o.codigo_esquadria or '—')[:18], st_cel),
                str(o.quantidade or 0), _br(o.peso or 0),
            ])
        linhas.append(['TOTAL', '', '', '', str(sum(int(o.quantidade or 0) for o in d['sem_rastreio'])),
                       _br(sum(float(o.peso or 0) for o in d['sem_rastreio']))])
        el.append(tab(linhas, [doc.width * .17, doc.width * .24, doc.width * .19,
                               doc.width * .19, doc.width * .06, doc.width * .15],
                      direita=(4, 5), total=True))

    # ---- ANEXO: todas as OPs por cliente ----
    if d.get('por_cliente'):
        el.append(CondPageBreak(60 * mm))
        el.append(Paragraph('Anexo — todas as OPs do mês, por cliente', st_h))
        el.append(Paragraph(
            f'{d["qtd_lancadas"]} OPs lançadas · {_br(d["peso_lancado"])} kg — '
            'situação de cada uma e data de conclusão', st_sub))
        for cli in sorted(d['por_cliente'], key=lambda c: -sum(o['peso'] for o in d['por_cliente'][c])):
            ops = sorted(d['por_cliente'][cli], key=lambda o: -o['peso'])
            kg = sum(o['peso'] for o in ops)
            el.append(Paragraph(
                f'<b>{str(cli).upper()}</b> — {len(ops)} OPs · {_br(kg)} kg',
                ParagraphStyle('cs', parent=st_cel_b, fontSize=7.5, textColor=AZUL_C,
                               spaceBefore=5, spaceAfter=2)))
            linhas = [['OP', 'Qtd', 'Peso (kg)', 'Situação', 'Concluída em']]
            for o in ops:
                stt = ('Concluída' if o['status'] == 'CONCLUIDA'
                       else ('Sem rastreio' if o['status'] == 'SEM RASTREIO' else 'Em produção'))
                linhas.append([
                    Paragraph(str(o['codigo'])[:52], st_cel),
                    str(o['qtd']), _br(o['peso']), stt,
                    o['data'].strftime('%d/%m') if o.get('data') else '-',
                ])
            linhas.append(['SUBTOTAL', str(sum(o['qtd'] for o in ops)), _br(kg), '', ''])
            el.append(tab(linhas, [doc.width * .50, doc.width * .08, doc.width * .15,
                                   doc.width * .15, doc.width * .12],
                          direita=(1, 2), total=True))

    doc.build(el)

    for f in graficos.values():
        try:
            os.remove(f)
        except OSError:
            pass
    return caminho, nome_arquivo


# ---------------------------------------------------------------------------
# View
# ---------------------------------------------------------------------------
def relatorio_mes_pdf(request):
    """Baixa o PDF do mês (não apaga nada). Só superusuário."""
    from django.contrib import messages
    from django.http import FileResponse, Http404
    from django.shortcuts import redirect

    if not request.user.is_authenticated:
        raise Http404()
    if not request.user.is_superuser:
        messages.error(request, 'Apenas o administrador baixa o relatório.')
        return redirect('lista_ordem_producao')

    valor = request.GET.get('mes') or ''
    ref = date.today().replace(day=1)
    if valor:
        try:
            ano, mes = valor.split('-')[:2]
            ref = date(int(ano), int(mes), 1)
        except (ValueError, TypeError):
            ref = date.today().replace(day=1)

    usuario = request.user.get_full_name() or request.user.username
    caminho, nome = gerar_pdf_mes(ref, usuario)
    return FileResponse(open(caminho, 'rb'), as_attachment=True, filename=nome)


from django.contrib.auth.decorators import login_required as _login_required  # noqa: E402
relatorio_mes_pdf = _login_required(login_url='login')(relatorio_mes_pdf)
