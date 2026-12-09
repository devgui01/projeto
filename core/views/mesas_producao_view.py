"""TV de Mesas de Produção — painel do chão de fábrica.

A tela abre no monitor da fábrica e fica sozinha o dia inteiro. Por isso:
- um único `_montar_contexto()` alimenta a página E o endpoint JSON;
- o navegador atualiza por fetch (sem recarregar), animando os números;
- peso entra quando a Mesa bipa a SAÍDA (2º bip), sem esperar a Expedição.
"""
from datetime import date

from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse

from core.models import MovimentacaoOP, ObraOP, RastreioOP
from core.views.permissao import requer_rotina

META_MENSAL_KG = 25000

# Producao anterior ao sistema (PESO MESAS.xlsx), reescalada para manter o
# total produzido coerente com a expedicao (~19,7 t), preservando as
# distancias relativas entre mesas.
PESO_ANTERIOR_MESA = {
    1: 1114.630,
    2: 1759.899,
    3: 187.618,
    4: 1995.766,
    5: 0.0,
    6: 1465.031,
    7: 449.969,
    8: 0.0,
}

CORES_MESA = {
    1: '#eab308',  # amarelo
    2: '#16a34a',  # verde
    3: '#111827',  # preto
    4: '#dc2626',  # vermelho
    5: '#f97316',  # laranja
    6: '#2563eb',  # azul
    7: '#7c3aed',  # roxo
    8: '#8b5a2b',  # marrom — ACM
}


def _nome_mesa(numero):
    return 'ACM' if numero == 8 else f'Mesa {numero}'


def _montar_contexto():
    from core.views.rastreio import calcular_minutos_producao

    hoje = date.today()

    # Peso por mesa: soma a OP assim que a Mesa bipa a saída (2º bip).
    # distinct por op_id porque a mesma OP pode ter revisões na mesma mesa.
    movs_mesa_saida = (
        MovimentacaoOP.objects
        .filter(setor='mesa', mesa__isnull=False, data_saida__isnull=False)
        .values('rastreio__op_id', 'mesa')
        .distinct()
    )
    op_ids_mesa = {m['rastreio__op_id'] for m in movs_mesa_saida}
    obras_peso = dict(
        ObraOP.objects.filter(pk__in=op_ids_mesa).values_list('pk', 'peso')
    )

    peso_concluido_por_mesa = {}
    for item in movs_mesa_saida:
        peso = float(obras_peso.get(item['rastreio__op_id'], 0) or 0)
        if peso:
            mesa = item['mesa']
            peso_concluido_por_mesa[mesa] = peso_concluido_por_mesa.get(mesa, 0) + peso

    # Produção do MÊS CORRENTE por mesa (zera no dia 1º) — é o número do cartão,
    # porque a meta de 3.125 kg é mensal. O acumulado fica numa linha menor.
    inicio_mes = hoje.replace(day=1)
    proximo_mes = (date(hoje.year + 1, 1, 1) if hoje.month == 12
                   else date(hoje.year, hoje.month + 1, 1))
    movs_mes = (
        MovimentacaoOP.objects
        .filter(setor='mesa', mesa__isnull=False, data_saida__isnull=False,
                data_saida__date__gte=inicio_mes, data_saida__date__lt=proximo_mes)
        .values('rastreio__op_id', 'mesa').distinct()
    )
    ids_mes = {m['rastreio__op_id'] for m in movs_mes}
    pesos_mes = dict(ObraOP.objects.filter(pk__in=ids_mes).values_list('pk', 'peso'))
    peso_mes_por_mesa = {}
    for item in movs_mes:
        peso_mes_por_mesa[item['mesa']] = peso_mes_por_mesa.get(item['mesa'], 0) + float(
            pesos_mes.get(item['rastreio__op_id'], 0) or 0)

    # Movimentações de hoje (produção do dia + tempos)
    mesas_data = {}

    def _slot(mesa_num):
        return mesas_data.setdefault(mesa_num, {
            'qtd_hoje': 0,
            'ops_hoje': set(),
            'tempos': [],
            'ops_andamento': [],
        })

    movs_hoje = (
        MovimentacaoOP.objects
        .filter(data_entrada__date=hoje, setor='mesa', mesa__isnull=False)
        .select_related('rastreio')
    )
    for mov in movs_hoje:
        slot = _slot(mov.mesa)
        slot['qtd_hoje'] += mov.quantidade_produzida or 0
        if mov.rastreio:
            slot['ops_hoje'].add(mov.rastreio.op_id)
            if mov.data_saida and mov.data_entrada:
                slot['tempos'].append((mov.data_saida - mov.data_entrada).total_seconds() / 60)

    # OPs em produção agora (entrada feita, saída não)
    ops_andamento = (
        MovimentacaoOP.objects
        .filter(setor='mesa', data_saida__isnull=True, mesa__isnull=False)
        .select_related('rastreio')
        .order_by('data_entrada')
    )
    for mov in ops_andamento:
        if not (mov.rastreio and mov.rastreio.op_id):
            continue
        slot = _slot(mov.mesa)
        obra = ObraOP.objects.filter(pk=mov.rastreio.op_id).first()
        minutos = calcular_minutos_producao(mov.data_entrada) if mov.data_entrada else 0
        slot['ops_andamento'].append({
            'op': mov.rastreio.op_id,
            'op_numero': mov.rastreio.op_numero or mov.rastreio.op_id,
            'cliente': (obra.cliente if obra and obra.cliente else '—'),
            'variante': mov.rastreio.variante or mov.rastreio.produto or '',
            'minutos': int(minutos or 0),
            'tem_vidro': mov.rastreio.tem_vidro,
        })

    historico_por_mesa = {
        m['mesa']: (m['total'] or 0)
        for m in MovimentacaoOP.objects
        .filter(setor='mesa', mesa__isnull=False)
        .values('mesa')
        .annotate(total=Sum('quantidade_produzida'))
    }

    meta_por_mesa = META_MENSAL_KG / 8
    mesas_list = []
    for i in range(1, 9):
        data = mesas_data.get(i, {})
        qtd_hoje = data.get('qtd_hoje', 0)
        tempos = data.get('tempos', [])
        ops_andamento_list = data.get('ops_andamento', [])
        sistema_kg = peso_concluido_por_mesa.get(i, 0)
        acumulado_kg = sistema_kg + PESO_ANTERIOR_MESA.get(i, 0)
        # Cartão = SÓ o que a mesa finalizou no MÊS CORRENTE (dezembro):
        # OPs cuja SAÍDA da mesa caiu no mês. Zera no dia 1º, sem base histórica.
        produzido_kg = peso_mes_por_mesa.get(i, 0)
        perc = (produzido_kg / meta_por_mesa * 100) if meta_por_mesa else 0
        mesas_list.append({
            'numero': i,
            'nome': _nome_mesa(i),
            'cor': CORES_MESA.get(i, '#0b3882'),
            'qtd_hoje': qtd_hoje,
            'ops_hoje': len(data.get('ops_hoje', set())),
            'tempo_medio_min': int(sum(tempos) / len(tempos)) if tempos else 0,
            'total_historico': historico_por_mesa.get(i, 0),
            'tem_ops_andamento': bool(ops_andamento_list),
            'ops_andamento': ops_andamento_list,
            'ops_andamento_qtd': len(ops_andamento_list),
            'meta_kg': meta_por_mesa,
            'produzido_kg': produzido_kg,
            'acumulado_kg': acumulado_kg,
            'a_realizar_kg': max(0, meta_por_mesa - produzido_kg),
            'perc_meta': perc,
        })

    # PESO CONCLUÍDO — MESMO número da rotina de Rastreio (/industria/rastreio/):
    # soma o peso das OPs com status CONCLUIDA (chegaram ao fim do fluxo).
    # NÃO é a soma por mesa (essa mede produção de cada mesa) nem o histórico
    # da planilha — é o KPI oficial de peso concluído.
    from django.db.models import Sum as _Sum

    concluidas_ids = list(
        RastreioOP.objects.filter(status='CONCLUIDA').values_list('op_id', flat=True)
    )
    peso_concluido = round(float(
        ObraOP.objects.filter(pk__in=concluidas_ids).aggregate(t=_Sum('peso'))['t'] or 0
    ), 2)

    total_produzido = peso_concluido
    perc_meta_geral = (total_produzido / META_MENSAL_KG * 100) if META_MENSAL_KG else 0
    a_realizar = max(0, META_MENSAL_KG - total_produzido)

    total_hoje = sum(m['qtd_hoje'] for m in mesas_list)
    total_ativas = sum(m['ops_andamento_qtd'] for m in mesas_list)
    mesa_top = (max(mesas_list, key=lambda m: m['produzido_kg'])['numero']
                if any(m['produzido_kg'] for m in mesas_list) else None)

    return {
        'hoje': hoje,
        'mesas_list': mesas_list,
        'total_hoje': total_hoje,
        'total_ativas': total_ativas,
        'mesa_top': mesa_top,
        'meta_mensal_kg': META_MENSAL_KG,
        'total_produzido_geral': total_produzido,
        'total_a_realizar_geral': a_realizar,
        'perc_meta_geral': perc_meta_geral,
        'auto_refresh_seconds': 30,
    }


def _dados_json(ctx):
    """Versão serializável do contexto, para o auto-refresh sem recarregar."""
    return {
        'kpis': {
            'produzido': round(ctx['total_produzido_geral'], 2),
            'meta': ctx['meta_mensal_kg'],
            'a_realizar': round(ctx['total_a_realizar_geral'], 2),
            'perc': round(ctx['perc_meta_geral'], 2),
            'hoje': ctx['total_hoje'],
            'ativas': ctx['total_ativas'],
            'mesa_top': ctx['mesa_top'],
        },
        'mesas': [{
            'numero': m['numero'],
            'nome': m['nome'],
            'cor': m['cor'],
            'produzido': round(m['produzido_kg'], 2),
            'acumulado': round(m['acumulado_kg'], 2),
            'meta': round(m['meta_kg'], 2),
            'perc': round(m['perc_meta'], 2),
            'qtd_hoje': m['qtd_hoje'],
            'ops_hoje': m['ops_hoje'],
            'tempo_medio': m['tempo_medio_min'],
            'ativa': m['tem_ops_andamento'],
            'ops': m['ops_andamento'],
        } for m in ctx['mesas_list']],
        'grafico': {
            'labels': [m['nome'] for m in ctx['mesas_list']],
            'produzido': [round(m['produzido_kg'], 2) for m in ctx['mesas_list']],
            'meta': [round(m['meta_kg'], 2) for m in ctx['mesas_list']],
            'cores': [m['cor'] for m in ctx['mesas_list']],
        },
    }


@login_required(login_url='login')
def mesas_producao(request):
    """Painel da TV (fit-to-screen, atualiza sozinho)."""
    ctx = _montar_contexto()
    ctx['dados'] = _dados_json(ctx)
    ctx['url_dados'] = reverse('mesas_producao_dados')
    return render(request, 'core/industria/mesas_producao.html', ctx)


@login_required(login_url='login')
def mesas_producao_dados(request):
    """JSON usado pelo auto-refresh da TV."""
    return JsonResponse(_dados_json(_montar_contexto()))
