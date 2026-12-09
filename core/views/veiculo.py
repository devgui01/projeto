"""Frota — cadastro e gestão de veículos (nível indústria).

O veículo é o recurso da Expedição: define o que cabe na carga (m³ e kg),
quem está apto a sair (situação e documentação em dia) e alimenta o cálculo
de frete. Aqui ficam o cadastro completo, a ficha com histórico de viagens e
os alertas de vencimento (licenciamento, seguro e manutenção).
"""
import logging
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, ProtectedError, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core.models import ObraOP, Romaneio, Veiculo
from core.views.permissao import requer_rotina

logger = logging.getLogger(__name__)

ITENS_POR_PAGINA = 12
DIAS_ALERTA = 30


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _to_float(valor):
    """'12,5' -> 12.5 · '12.50' -> 12.5 · '1.234,56' -> 1234.56 · vazio -> None"""
    txt = (str(valor) if valor is not None else '').strip()
    if not txt:
        return None
    if ',' in txt:
        txt = txt.replace('.', '').replace(',', '.')
    try:
        return float(txt)
    except (TypeError, ValueError):
        return None


CAMPOS_FORM = [
    'placa', 'chassi', 'marca_modelo', 'ano_fabricacao', 'cor', 'tipo_combustivel',
    'tipo_carroceria', 'propriedade', 'situacao', 'capacidade_kg', 'litros_tanque',
    'comprimento_bau', 'largura_bau', 'altura_bau', 'capacidade_volumetrica',
    'consumo_combustivel', 'renavam', 'uf', 'km_atual', 'data_licenciamento',
    'vencimento_seguro', 'proxima_manutencao', 'rastreador', 'especificacao_tecnica',
    'observacoes', 'ativo',
]

DECIMAIS = {'capacidade_kg', 'litros_tanque', 'comprimento_bau', 'largura_bau',
            'altura_bau', 'capacidade_volumetrica', 'consumo_combustivel'}


def _dados_para_form(veiculo=None):
    """Valores prontos para preencher o formulário (objeto -> strings)."""
    dados = {campo: '' for campo in CAMPOS_FORM}
    if not veiculo:
        dados.update({'situacao': 'DISPONIVEL', 'propriedade': 'FROTA', 'ativo': True})
        return dados

    for campo in CAMPOS_FORM:
        valor = getattr(veiculo, campo, None)
        if valor is None:
            dados[campo] = ''
        elif campo in DECIMAIS:
            dados[campo] = f'{valor:.2f}'.replace('.', ',') if valor != '' else ''
        elif hasattr(valor, 'isoformat'):
            dados[campo] = valor.isoformat()
        else:
            dados[campo] = valor
    return dados


def _to_date(valor):
    if not valor:
        return None
    try:
        return date.fromisoformat(str(valor))
    except (TypeError, ValueError):
        return None


def _situacao_classe(veiculo):
    return {
        'DISPONIVEL': 'situacao-ok',
        'EM_VIAGEM': 'situacao-viagem',
        'MANUTENCAO': 'situacao-manutencao',
        'INATIVO': 'situacao-inativa',
    }.get(veiculo.situacao, 'situacao-ok')


def _vencimentos(veiculo):
    """Lista de (rótulo, data) dos vencimentos controlados."""
    return [
        ('Licenciamento', veiculo.data_licenciamento),
        ('Seguro', veiculo.vencimento_seguro),
        ('Manutenção', veiculo.proxima_manutencao),
    ]


def _alertas(veiculo, limite=DIAS_ALERTA):
    """Vencimentos vencidos ou vencendo nos próximos N dias."""
    hoje = timezone.localdate()
    saida = []
    for rotulo, quando in _vencimentos(veiculo):
        if not quando:
            continue
        dias = (quando - hoje).days
        if dias < 0:
            saida.append({'rotulo': rotulo, 'data': quando, 'dias': dias, 'nivel': 'vencido'})
        elif dias <= limite:
            saida.append({'rotulo': rotulo, 'data': quando, 'dias': dias, 'nivel': 'proximo'})
    return saida


def _kpis():
    """Números do topo da lista."""
    hoje = timezone.localdate()
    limite = hoje + timedelta(days=DIAS_ALERTA)
    qs = Veiculo.objects.all()
    total = qs.count()
    ativos = qs.filter(ativo=True).count()
    disponiveis = qs.filter(ativo=True, situacao='DISPONIVEL').count()
    em_viagem = qs.filter(ativo=True, situacao='EM_VIAGEM').count()
    manutencao = qs.filter(ativo=True, situacao='MANUTENCAO').count()

    capacidade_kg = qs.filter(ativo=True).aggregate(s=Sum('capacidade_kg'))['s'] or 0
    capacidade_m3 = qs.filter(ativo=True).aggregate(s=Sum('capacidade_volumetrica'))['s'] or 0

    vencendo = qs.filter(ativo=True).filter(
        Q(data_licenciamento__lte=limite)
        | Q(vencimento_seguro__lte=limite)
        | Q(proxima_manutencao__lte=limite)
    ).count()

    return {
        'total': total,
        'ativos': ativos,
        'disponiveis': disponiveis,
        'em_viagem': em_viagem,
        'manutencao': manutencao,
        'capacidade_kg': capacidade_kg,
        'capacidade_m3': capacidade_m3,
        'vencendo': vencendo,
    }


def _dados_do_post(request):
    """Lê o formulário e devolve (dados, erros)."""
    dados = {
        'placa': (request.POST.get('placa') or '').strip().upper(),
        'chassi': (request.POST.get('chassi') or '').strip(),
        'marca_modelo': (request.POST.get('marca_modelo') or '').strip(),
        'ano_fabricacao': (request.POST.get('ano_fabricacao') or '').strip(),
        'cor': (request.POST.get('cor') or '').strip(),
        'tipo_combustivel': (request.POST.get('tipo_combustivel') or '').strip(),
        'tipo_carroceria': (request.POST.get('tipo_carroceria') or '').strip(),
        'propriedade': (request.POST.get('propriedade') or 'FROTA').strip(),
        'situacao': (request.POST.get('situacao') or 'DISPONIVEL').strip(),
        'capacidade_kg': _to_float(request.POST.get('capacidade_kg')),
        'litros_tanque': _to_float(request.POST.get('litros_tanque')),
        'comprimento_bau': _to_float(request.POST.get('comprimento_bau')),
        'largura_bau': _to_float(request.POST.get('largura_bau')),
        'altura_bau': _to_float(request.POST.get('altura_bau')),
        'capacidade_volumetrica': _to_float(request.POST.get('capacidade_volumetrica')),
        'consumo_combustivel': _to_float(request.POST.get('consumo_combustivel')),
        'renavam': (request.POST.get('renavam') or '').strip(),
        'uf': (request.POST.get('uf') or '').strip().upper()[:2],
        'km_atual': (request.POST.get('km_atual') or '').strip(),
        'data_licenciamento': _to_date(request.POST.get('data_licenciamento')),
        'vencimento_seguro': _to_date(request.POST.get('vencimento_seguro')),
        'proxima_manutencao': _to_date(request.POST.get('proxima_manutencao')),
        'rastreador': (request.POST.get('rastreador') or '').strip(),
        'especificacao_tecnica': (request.POST.get('especificacao_tecnica') or '').strip(),
        'observacoes': (request.POST.get('observacoes') or '').strip(),
        'ativo': request.POST.get('ativo') == 'on',
    }

    erros = []
    if not dados['placa'] or len(dados['placa']) < 7:
        erros.append('Placa obrigatória (mínimo 7 caracteres, ex.: ABC1D23).')
    if not dados['marca_modelo']:
        erros.append('Marca/Modelo é obrigatório.')
    if not dados['ano_fabricacao'].isdigit():
        erros.append('Ano de fabricação deve ser um número.')
    if not dados['capacidade_volumetrica']:
        erros.append('Capacidade volumétrica (m³) é obrigatória.')
    if not dados['consumo_combustivel']:
        erros.append('Consumo (km/L) é obrigatório.')
    if dados['km_atual'] and not dados['km_atual'].isdigit():
        erros.append('KM atual deve ser número inteiro.')

    return dados, erros


def _aplicar(veiculo, dados):
    """Copia os campos validados para a instância (tipos já convertidos)."""
    veiculo.placa = dados['placa']
    veiculo.chassi = dados['chassi'] or None
    veiculo.marca_modelo = dados['marca_modelo']
    veiculo.ano_fabricacao = int(dados['ano_fabricacao'])
    veiculo.cor = dados['cor'] or None
    veiculo.tipo_combustivel = dados['tipo_combustivel'] or None
    veiculo.tipo_carroceria = dados['tipo_carroceria'] or ''
    veiculo.propriedade = dados['propriedade']
    veiculo.situacao = dados['situacao']
    veiculo.capacidade_kg = dados['capacidade_kg']
    veiculo.litros_tanque = dados['litros_tanque']
    veiculo.comprimento_bau = dados['comprimento_bau']
    veiculo.largura_bau = dados['largura_bau']
    veiculo.altura_bau = dados['altura_bau']
    veiculo.capacidade_volumetrica = dados['capacidade_volumetrica']
    veiculo.consumo_combustivel = dados['consumo_combustivel']
    veiculo.renavam = dados['renavam']
    veiculo.uf = dados['uf']
    veiculo.km_atual = int(dados['km_atual']) if dados['km_atual'] else None
    veiculo.data_licenciamento = dados['data_licenciamento']
    veiculo.vencimento_seguro = dados['vencimento_seguro']
    veiculo.proxima_manutencao = dados['proxima_manutencao']
    veiculo.rastreador = dados['rastreador']
    veiculo.especificacao_tecnica = dados['especificacao_tecnica'] or None
    veiculo.observacoes = dados['observacoes']
    veiculo.ativo = dados['ativo']


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------
@login_required(login_url='login')
@requer_rotina('lista_veiculos')
def lista_veiculos(request):
    query = (request.GET.get('q') or '').strip()
    situacao = (request.GET.get('situacao') or '').strip()
    carroceria = (request.GET.get('tipo') or '').strip()
    ordenar = (request.GET.get('ordenar') or '').strip()

    veiculos = Veiculo.objects.all()

    if query:
        veiculos = veiculos.filter(
            Q(placa__icontains=query)
            | Q(marca_modelo__icontains=query)
            | Q(chassi__icontains=query)
            | Q(renavam__icontains=query)
        )
    if situacao:
        veiculos = veiculos.filter(situacao=situacao)
    if carroceria:
        veiculos = veiculos.filter(tipo_carroceria=carroceria)

    ordenacoes = {
        'recentes': '-id',
        'antigos': 'id',
        'modelo_asc': 'marca_modelo',
        'modelo_desc': '-marca_modelo',
        'placa_asc': 'placa',
        'placa_desc': '-placa',
        'km_desc': '-km_atual',
        'capacidade_desc': '-capacidade_volumetrica',
    }
    veiculos = veiculos.order_by(ordenacoes.get(ordenar, '-id'))

    # indica vencimentos por linha (badge na tabela)
    hoje = timezone.localdate()
    limite = hoje + timedelta(days=DIAS_ALERTA)
    for v in veiculos:
        v.tem_alerta = bool(
            (v.data_licenciamento and v.data_licenciamento <= limite)
            or (v.vencimento_seguro and v.vencimento_seguro <= limite)
            or (v.proxima_manutencao and v.proxima_manutencao <= limite)
        )
        v.classe_situacao = _situacao_classe(v)

    paginator = Paginator(veiculos, ITENS_POR_PAGINA)
    page_obj = paginator.get_page(request.GET.get('page'))

    params = request.GET.copy()
    params.pop('page', None)

    return render(request, 'core/veiculos/lista_veiculo.html', {
        'veiculos': page_obj,
        'page_obj': page_obj,
        'querystring': params.urlencode(),
        'query': query,
        'situacao_filtro': situacao,
        'tipo_filtro': carroceria,
        'ordenacao_atual': ordenar,
        'kpis': _kpis(),
        'situacoes': Veiculo.SITUACAO,
        'carrocerias': Veiculo.TIPO_CARROCERIA,
    })


@login_required(login_url='login')
@requer_rotina('lista_veiculos')
def cadastrar_veiculo(request):
    if request.method == 'POST':
        dados, erros = _dados_do_post(request)
        if erros:
            for erro in erros:
                messages.error(request, erro)
            return render(request, 'core/veiculos/form_veiculo.html',
                          {'veiculo': None, 'dados': dados,
                           'situacoes': Veiculo.SITUACAO,
                           'carrocerias': Veiculo.TIPO_CARROCERIA,
                           'propriedades': Veiculo.PROPRIEDADE})

        if Veiculo.objects.filter(placa=dados['placa']).exists():
            messages.error(request, f'Já existe veículo com a placa {dados["placa"]}.')
            return render(request, 'core/veiculos/form_veiculo.html',
                          {'veiculo': None, 'dados': dados,
                           'situacoes': Veiculo.SITUACAO,
                           'carrocerias': Veiculo.TIPO_CARROCERIA,
                           'propriedades': Veiculo.PROPRIEDADE})

        veiculo = Veiculo(usuario_responsavel=request.user)
        _aplicar(veiculo, dados)
        veiculo.save()
        logger.info('Veiculo %s cadastrado por %s', veiculo.placa, request.user.username)
        messages.success(request, f'Veículo {veiculo.placa} cadastrado com sucesso!')
        return redirect('lista_veiculos')

    return render(request, 'core/veiculos/form_veiculo.html', {
        'veiculo': None, 'dados': _dados_para_form(),
        'situacoes': Veiculo.SITUACAO,
        'carrocerias': Veiculo.TIPO_CARROCERIA,
        'propriedades': Veiculo.PROPRIEDADE,
    })


@login_required(login_url='login')
@requer_rotina('lista_veiculos')
def detalhe_veiculo(request, pk):
    veiculo = get_object_or_404(Veiculo, pk=pk)
    romaneios = (
        Romaneio.objects
        .filter(veiculo=veiculo)
        .select_related('obra')
        .order_by('-criado_em')[:15]
    )
    viagens = Romaneio.objects.filter(veiculo=veiculo).exclude(status='CANCELADO').count()
    peso_transportado = sum(
        (r.peso_total for r in Romaneio.objects.filter(veiculo=veiculo).exclude(status='CANCELADO'))
    )

    return render(request, 'core/veiculos/detalhe_veiculo.html', {
        'veiculo': veiculo,
        'romaneios': romaneios,
        'viagens': viagens,
        'peso_transportado': peso_transportado,
        'alertas': _alertas(veiculo),
        'classe_situacao': _situacao_classe(veiculo),
    })


@login_required(login_url='login')
@requer_rotina('lista_veiculos')
def editar_veiculo(request, pk):
    veiculo = get_object_or_404(Veiculo, pk=pk)

    if request.method == 'POST':
        dados, erros = _dados_do_post(request)
        if erros:
            for erro in erros:
                messages.error(request, erro)
            return render(request, 'core/veiculos/form_veiculo.html',
                          {'veiculo': veiculo, 'dados': dados,
                           'situacoes': Veiculo.SITUACAO,
                           'carrocerias': Veiculo.TIPO_CARROCERIA,
                           'propriedades': Veiculo.PROPRIEDADE})

        if Veiculo.objects.exclude(pk=veiculo.pk).filter(placa=dados['placa']).exists():
            messages.error(request, f'Já existe outro veículo com a placa {dados["placa"]}.')
            return render(request, 'core/veiculos/form_veiculo.html',
                          {'veiculo': veiculo, 'dados': dados,
                           'situacoes': Veiculo.SITUACAO,
                           'carrocerias': Veiculo.TIPO_CARROCERIA,
                           'propriedades': Veiculo.PROPRIEDADE})

        _aplicar(veiculo, dados)
        veiculo.save()
        logger.info('Veiculo %s atualizado por %s', veiculo.placa, request.user.username)
        messages.success(request, f'Veículo {veiculo.placa} atualizado.')
        return redirect('detalhe_veiculo', pk=veiculo.pk)

    return render(request, 'core/veiculos/form_veiculo.html', {
        'veiculo': veiculo, 'dados': _dados_para_form(veiculo),
        'situacoes': Veiculo.SITUACAO,
        'carrocerias': Veiculo.TIPO_CARROCERIA,
        'propriedades': Veiculo.PROPRIEDADE,
    })


@login_required(login_url='login')
@requer_rotina('lista_veiculos')
def excluir_veiculo(request, pk):
    veiculo = get_object_or_404(Veiculo, pk=pk)
    if request.method != 'POST':
        return redirect('detalhe_veiculo', pk=veiculo.pk)

    placa = veiculo.placa
    try:
        veiculo.delete()
        messages.success(request, f'Veículo {placa} excluído.')
    except ProtectedError:
        messages.error(
            request,
            f'Veículo {placa} já tem romaneios/viagens e não pode ser excluído. '
            'Marque como Inativo em vez de excluir.',
        )
        return redirect('detalhe_veiculo', pk=veiculo.pk)

    logger.info('Veiculo %s excluido por %s', placa, request.user.username)
    return redirect('lista_veiculos')


@login_required(login_url='login')
@requer_rotina('lista_veiculos')
def alternar_veiculo(request, pk):
    """Liga/desliga o veículo (ativo) direto da lista."""
    if request.method != 'POST':
        return redirect('lista_veiculos')
    veiculo = get_object_or_404(Veiculo, pk=pk)
    veiculo.ativo = not veiculo.ativo
    veiculo.save(update_fields=['ativo'])
    messages.success(
        request,
        f'Veículo {veiculo.placa} {"ativado" if veiculo.ativo else "desativado"}.',
    )
    return redirect(request.POST.get('voltar') or 'lista_veiculos')
