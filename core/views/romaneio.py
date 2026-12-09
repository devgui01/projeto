"""Romaneio de Carga — agrupa as OPs que saem juntas numa entrega.

A Expedicao e o setor final do fluxo de producao. O romaneio pega as OPs que
ja chegaram la e monta a carga: veiculo, motorista, destino e o que vai.

Regra que o sistema garante (e a planilha nao garantia):
    So entra OP que JA CHEGOU na Expedicao. Se a peca ainda esta na fabrica,
    ela nao aparece na lista de disponiveis — assim a carga nao sai incompleta.
"""
import logging
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core.models import ObraOP, Obra, RastreioOP, Romaneio, RomaneioItem, Veiculo
from core.views.permissao import requer_rotina

logger = logging.getLogger(__name__)

ITENS_POR_PAGINA = 12
MSG_MIGRATION = (
    'A rotina de romaneio ainda não foi instalada neste servidor. '
    'Peça ao administrador para rodar as migrações.'
)

SETOR_EXPEDICAO = 'expedicao'


def _op_id_do_qr(codigo):
    """Extrai o ID da OP do QR da etiqueta.

    Aceita o JSON que sai na etiqueta ({"id": 850, "op": "...", ...}), só o
    número da OP (ex.: "850") ou o JSON de item. Retorna None se não achar.
    """
    import json

    txt = (codigo or '').strip()
    if not txt:
        return None
    try:
        dados = json.loads(txt)
        if isinstance(dados, dict):
            for chave in ('id', 'op_id', 'id_op', 'obra_op_id'):
                valor = dados.get(chave)
                if str(valor or '').isdigit():
                    return int(valor)
    except (ValueError, TypeError):
        pass
    if txt.isdigit():
        return int(txt)
    return None


def _cliente_da_op(op):
    """Cliente da OP — campo da própria OP é a fonte.

    Fallback para o cliente/nome da obra só se a OP estiver sem cliente.
    """
    cli = (op.cliente or '').strip()
    if cli:
        return cli
    if op.obra_id:
        obra = op.obra
        return (obra.cliente or '').strip() or (obra.nome or '').strip()
    return ''


def _cliente_da_obra(obra):
    return ((obra.cliente or '').strip() or (obra.nome or '').strip())


def _ops_na_expedicao(romaneio=None):
    """Todas as OPs fisicamente na Expedição, marcando as que já estão em romaneio.

    Devolve lista de (obra_op, numero_do_romaneio_onde_esta|None). A OP que já
    está em outra carga continua aparecendo na tela (para o operador saber onde
    ela está), mas fica bloqueada para seleção.
    """
    ocupacao = {}
    itens = (RomaneioItem.objects
             .exclude(romaneio__status='CANCELADO')
             .values('obra_op_id', 'romaneio__numero', 'romaneio_id'))
    for item in itens:
        ocupacao[item['obra_op_id']] = item['romaneio__numero'] or f'ROM#{item["romaneio_id"]}'
    if romaneio:
        # as OPs deste próprio romaneio contam como livres para ele
        for op_id in romaneio.itens.values_list('obra_op_id', flat=True):
            ocupacao.pop(op_id, None)

    ids = set(RastreioOP.objects.filter(setor_atual=SETOR_EXPEDICAO).values_list('op_id', flat=True))
    ops = (ObraOP.objects
           .filter(pk__in=ids)
           .select_related('obra')
           .order_by('obra__codigo', 'codigo_esquadria'))
    return [(op, ocupacao.get(op.pk)) for op in ops]


def _ops_disponiveis(romaneio=None):
    """OPs que podem entrar no romaneio.

    Criterio: o rastreio existe E o setor atual e a Expedicao (a peca ja saiu
    da fabrica). OPs que ja estao em outro romaneio nao aparecem — evita a
    mesma peca sair em duas cargas.
    """
    ja_em_romaneio = set(
        RomaneioItem.objects
        .exclude(romaneio__status='CANCELADO')
        .values_list('obra_op_id', flat=True)
    )
    if romaneio:
        # As que ja estao NESTE romaneio continuam disponiveis para ele
        ja_em_romaneio -= set(
            romaneio.itens.values_list('obra_op_id', flat=True)
        )

    ids_na_expedicao = list(
        RastreioOP.objects
        .filter(setor_atual=SETOR_EXPEDICAO)
        .values_list('op_id', flat=True)
    )

    qs = (
        ObraOP.objects
        .filter(pk__in=ids_na_expedicao)
        .exclude(pk__in=ja_em_romaneio)
        .select_related('obra')
        .order_by('obra__codigo', 'codigo_esquadria')
    )
    return qs


@login_required(login_url='login')
@requer_rotina('lista_romaneios')
def lista_romaneios(request):
    """Lista os romaneios com filtro por status e busca."""
    query = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    participante = request.GET.get('participante', '').strip()
    projeto = request.GET.get('projeto', '').strip()
    data_de = request.GET.get('data_de', '').strip()
    data_ate = request.GET.get('data_ate', '').strip()

    romaneios = Romaneio.objects.select_related('obra', 'veiculo', 'criado_por')

    if query:
        romaneios = romaneios.filter(
            Q(numero__icontains=query)
            | Q(obra__codigo__icontains=query)
            | Q(obra__nome__icontains=query)
            | Q(motorista__icontains=query)
            | Q(veiculo__placa__icontains=query)
        )
    if status:
        romaneios = romaneios.filter(status=status)
    if participante:
        romaneios = romaneios.filter(obra__cliente__icontains=participante)
    if projeto:
        romaneios = romaneios.filter(obra__codigo__icontains=projeto)
    if data_de:
        try:
            from datetime import datetime
            romaneios = romaneios.filter(data_saida__date__gte=datetime.strptime(data_de, '%Y-%m-%d').date())
        except ValueError:
            pass
    if data_ate:
        try:
            from datetime import datetime
            romaneios = romaneios.filter(data_saida__date__lte=datetime.strptime(data_ate, '%Y-%m-%d').date())
        except ValueError:
            pass

    paginator = Paginator(romaneios, ITENS_POR_PAGINA)
    page_obj = paginator.get_page(request.GET.get('page'))

    params = request.GET.copy()
    params.pop('page', None)

    # OPs fisicamente na Expedição x já comprometidas em romaneio
    ids_expedicao = (RastreioOP.objects
                     .filter(setor_atual=SETOR_EXPEDICAO)
                     .values('op_id'))
    na_expedicao = len({r['op_id'] for r in ids_expedicao})
    em_romaneio = (RomaneioItem.objects
                   .exclude(romaneio__status='CANCELADO')
                   .filter(obra_op_id__in=ids_expedicao)
                   .values('obra_op_id').distinct().count())

    # Contadores para os cards
    contagem = {
        'abertos': Romaneio.objects.filter(status='ABERTO').count(),
        'em_carga': Romaneio.objects.filter(status='EM_CARGA').count(),
        'saiu': Romaneio.objects.filter(status='SAIU').count(),
        'entregue': Romaneio.objects.filter(status='ENTREGUE').count(),
    }

    context = {
        'romaneios': page_obj,
        'page_obj': page_obj,
        'querystring': params.urlencode(),
        'query': query,
        'status_atual': status,
        'participante': participante,
        'projeto': projeto,
        'data_de': data_de,
        'data_ate': data_ate,
        'status_opcoes': Romaneio._meta.get_field('status').choices,
        'contagem': contagem,
        'disponiveis': _ops_disponiveis().count(),
        'na_expedicao': na_expedicao,
        'em_romaneio': em_romaneio,
    }
    return render(request, 'core/romaneio/lista_romaneio.html', context)


@login_required(login_url='login')
@requer_rotina('lista_romaneios')
def novo_romaneio(request):
    """Cria um romaneio escolhendo as OPs que ja estao na Expedicao."""
    if request.method == 'POST':
        obra_id = request.POST.get('obra', '').strip()
        veiculo_id = request.POST.get('veiculo', '').strip()
        motorista = request.POST.get('motorista', '').strip()
        distancia = request.POST.get('distancia_km', '').strip().replace(',', '.')
        endereco = request.POST.get('endereco_entrega', '').strip()
        observacao = request.POST.get('observacao', '').strip()
        ops_ids = request.POST.getlist('ops')

        erros = []
        if not obra_id:
            erros.append('Escolha a obra de destino.')
        if not ops_ids:
            erros.append('Escolha pelo menos uma OP para a carga.')

        if erros:
            for e in erros:
                messages.error(request, e)
            return redirect('novo_romaneio')

        obra = get_object_or_404(Obra, pk=obra_id)
        veiculo = Veiculo.objects.filter(pk=veiculo_id).first() if veiculo_id else None

        # Confere de novo no servidor: a OP tem de estar na Expedicao.
        # O HTML marca so as disponiveis, mas o POST pode vir alterado.
        disponiveis = set(_ops_disponiveis().values_list('pk', flat=True))
        escolhidas = [int(i) for i in ops_ids if str(i).isdigit()]
        invalidas = [i for i in escolhidas if i not in disponiveis]
        if invalidas:
            messages.error(
                request,
                'Alguma OP escolhida ainda não chegou na Expedição ou já está '
                'em outro romaneio. A carga não foi criada.',
            )
            return redirect('novo_romaneio')

        with transaction.atomic():
            romaneio = Romaneio(
                obra=obra,
                veiculo=veiculo,
                motorista=motorista,
                endereco_entrega=endereco or (obra.cliente or ''),
                observacao=observacao,
                criado_por=request.user,
            )
            romaneio.numero = romaneio.gerar_numero()
            if distancia:
                try:
                    romaneio.distancia_km = distancia
                except (ValueError, TypeError):
                    pass
            elif obra.distancia_km:
                romaneio.distancia_km = obra.distancia_km
            romaneio.save()

            for op in ObraOP.objects.filter(pk__in=escolhidas):
                RomaneioItem.objects.create(
                    romaneio=romaneio,
                    obra_op=op,
                    quantidade=op.quantidade or 1,
                )

        logger.info(
            'Romaneio %s criado por %s — obra %s, %d OP(s)',
            romaneio.numero, request.user.username, obra.codigo, len(escolhidas),
        )
        messages.success(
            request,
            f'Romaneio {romaneio.numero} criado com {len(escolhidas)} OP(s).',
        )
        return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

    # GET: formulario
    cliente_sel = (request.GET.get('cliente') or '').strip()
    obra_id = request.GET.get('obra', '').strip()

    todas = _ops_na_expedicao()
    disponiveis = todas
    if cliente_sel:
        disponiveis = [(o, r) for (o, r) in disponiveis
                       if (_cliente_da_op(o) == cliente_sel)]
    if obra_id:
        disponiveis = [(o, r) for (o, r) in disponiveis if str(o.obra_id) == obra_id]

    # clientes que têm OP na Expedição (é o ponto de partida da escolha)
    clientes = sorted({_cliente_da_op(o) for (o, _) in todas if _cliente_da_op(o)})

    # Obras que realmente têm OP na Expedição (é isso que o operador enxerga).
    # Se escolheu cliente, só as obras das OPs daquele cliente.
    obras_map = {}
    for (op, _) in todas:
        if cliente_sel and _cliente_da_op(op) != cliente_sel:
            continue
        if op.obra_id and op.obra_id not in obras_map:
            obras_map[op.obra_id] = op.obra
    obras = sorted(obras_map.values(), key=lambda ob: (ob.codigo or ''))

    context = {
        'clientes': clientes,
        'cliente_selecionado': cliente_sel,
        'obras': obras,
        'veiculos': Veiculo.objects.filter(ativo=True).order_by('placa'),
        'disponiveis': disponiveis,
        'total_disponivel': sum(1 for _, ocup in disponiveis if not ocup),
        'total_expedicao': len(disponiveis),
        'obra_selecionada': obra_id,
    }
    return render(request, 'core/romaneio/novo_romaneio.html', context)


@login_required(login_url='login')
@requer_rotina('lista_romaneios')
def detalhe_romaneio(request, romaneio_id):
    """Detalhe do romaneio: itens, status, conferencia."""
    romaneio = get_object_or_404(
        Romaneio.objects.select_related('obra', 'veiculo', 'criado_por'),
        pk=romaneio_id,
    )

    if request.method == 'POST':
        acao = request.POST.get('acao', '').strip()

        if not romaneio.pode_editar and acao in ('adicionar', 'remover'):
            messages.error(
                request,
                f'O romaneio está "{romaneio.status_nome}" e não pode mais '
                f'ser alterado.',
            )
            return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

        if acao == 'adicionar':
            ids = [int(i) for i in request.POST.getlist('ops') if str(i).isdigit()]
            disponiveis = set(_ops_disponiveis(romaneio).values_list('pk', flat=True))
            validas = [i for i in ids if i in disponiveis]
            with transaction.atomic():
                for op in ObraOP.objects.filter(pk__in=validas):
                    RomaneioItem.objects.get_or_create(
                        romaneio=romaneio, obra_op=op,
                        defaults={'quantidade': op.quantidade or 1},
                    )
            if validas:
                messages.success(request, f'{len(validas)} OP(s) adicionada(s).')
            else:
                messages.warning(request, 'Nenhuma OP válida para adicionar.')
            return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

        if acao == 'remover':
            item_id = request.POST.get('item_id', '').strip()
            item = RomaneioItem.objects.filter(pk=item_id, romaneio=romaneio).first()
            if item:
                item.delete()
                messages.success(request, 'OP removida do romaneio.')
            return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

        if acao == 'bipar':
            codigo = request.POST.get('codigo', '').strip()
            op_id_bip = _op_id_do_qr(codigo)
            op = (ObraOP.objects.filter(pk=op_id_bip).select_related('obra').first()
                  if op_id_bip else None)
            if not op:
                messages.error(
                    request,
                    f'QR não reconhecido. Leitura: {codigo[:60] or "(vazio)"}',
                )
                return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

            rastreio = RastreioOP.objects.filter(op_id=op.pk).first()
            if not rastreio or rastreio.setor_atual != SETOR_EXPEDICAO:
                messages.error(
                    request,
                    f'OP {op.codigo_formatado} ainda não chegou na Expedição '
                    f'(está em {rastreio.setor_atual_nome if rastreio else "sem rastreio"}).',
                )
                return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

            item = RomaneioItem.objects.filter(romaneio=romaneio, obra_op=op).first()
            total_op = int(op.quantidade or 1)
            if item:
                if item.quantidade >= total_op:
                    messages.warning(
                        request,
                        f'OP {op.codigo_formatado}: já bipada {item.quantidade}/{total_op}. '
                        'Quantidade completa.',
                    )
                else:
                    item.quantidade += 1
                    item.save(update_fields=['quantidade'])
                    if item.quantidade == total_op:
                        messages.success(
                            request,
                            f'OP {op.codigo_formatado}: {item.quantidade}/{total_op} — '
                            'quantidade completa.',
                        )
                    else:
                        messages.success(
                            request,
                            f'OP {op.codigo_formatado}: {item.quantidade}/{total_op} bipada(s).',
                        )
            else:
                RomaneioItem.objects.create(
                    romaneio=romaneio, obra_op=op, quantidade=1,
                    peso_kg=op.peso, volumes=1,
                )
                messages.success(
                    request,
                    f'OP {op.codigo_formatado} adicionada — 1/{total_op} bipada(s).',
                )
            return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

        if acao == 'qtd':
            item_id = request.POST.get('item_id', '').strip()
            qtd_nova = request.POST.get('quantidade', '').strip()
            item = RomaneioItem.objects.filter(pk=item_id, romaneio=romaneio).first()
            if item and qtd_nova.isdigit():
                qtd_int = int(qtd_nova)
                total_op = int(item.obra_op.quantidade or 0)
                if qtd_int < 1:
                    messages.error(request, 'Quantidade tem de ser pelo menos 1.')
                elif total_op and qtd_int > total_op:
                    messages.error(
                        request,
                        f'OP {item.obra_op.codigo_formatado} só tem {total_op} peça(s). '
                        f'A quantidade não pode passar disso.',
                    )
                else:
                    item.quantidade = qtd_int
                    item.save(update_fields=['quantidade'])
                    messages.success(
                        request,
                        f'OP {item.obra_op.codigo_formatado}: quantidade {qtd_int}/{total_op}.',
                    )
            return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

        if acao == 'conferir':
            item_id = request.POST.get('item_id', '').strip()
            item = RomaneioItem.objects.filter(pk=item_id, romaneio=romaneio).first()
            if item:
                item.conferido = not item.conferido
                item.save(update_fields=['conferido'])
            return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

        if acao == 'status':
            novo = request.POST.get('status', '').strip()
            validos = dict(Romaneio.STATUS_ROMANEIO) if hasattr(Romaneio, 'STATUS_ROMANEIO') else None
            from core.models import STATUS_ROMANEIO
            if novo in dict(STATUS_ROMANEIO):
                romaneio.status = novo
                campos = ['status']
                if novo == 'SAIU' and not romaneio.data_saida:
                    romaneio.data_saida = timezone.now()
                    campos.append('data_saida')
                if novo == 'ENTREGUE' and not romaneio.data_entrega:
                    romaneio.data_entrega = timezone.now()
                    campos.append('data_entrega')
                    recebido = request.POST.get('recebido_por', '').strip()
                    if recebido:
                        romaneio.recebido_por = recebido
                        campos.append('recebido_por')
                romaneio.save(update_fields=campos)
                messages.success(
                    request, f'Romaneio {romaneio.numero}: {romaneio.status_nome}.',
                )
            return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

        if acao == 'editar':
            romaneio.motorista = request.POST.get('motorista', '').strip()
            romaneio.endereco_entrega = request.POST.get('endereco_entrega', '').strip()
            romaneio.observacao = request.POST.get('observacao', '').strip()
            dist = request.POST.get('distancia_km', '').strip().replace(',', '.')
            campos = ['motorista', 'endereco_entrega', 'observacao']
            if dist:
                try:
                    romaneio.distancia_km = dist
                    campos.append('distancia_km')
                except (ValueError, TypeError):
                    pass
            veiculo_id = request.POST.get('veiculo', '').strip()
            if veiculo_id:
                romaneio.veiculo = Veiculo.objects.filter(pk=veiculo_id).first()
                campos.append('veiculo')
            romaneio.save(update_fields=campos)
            messages.success(request, 'Romaneio atualizado.')
            return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

    from core.models import STATUS_ROMANEIO
    itens = list(romaneio.itens.select_related('obra_op', 'obra_op__obra'))
    total_volumes = sum(int(i.volumes or i.quantidade or 0) for i in itens)
    conferidas = sum(1 for i in itens if i.conferido)
    context = {
        'romaneio': romaneio,
        'itens': itens,
        'disponiveis': _ops_na_expedicao(romaneio),
        'veiculos': Veiculo.objects.filter(ativo=True).order_by('placa'),
        'status_opcoes': STATUS_ROMANEIO,
        'total_volumes': total_volumes,
        'conferidas': conferidas,
    }
    return render(request, 'core/romaneio/detalhe_romaneio.html', context)


@login_required(login_url='login')
@requer_rotina('lista_romaneios')
def imprimir_romaneio(request, romaneio_id):
    """Comprovante de Entrega em folha A4 paisagem — espelho da planilha
    "COMPROVANTE EXEMPLO" (aba Romaneio Premium): cabeçalho com logo e título,
    bloco de dados, relação de material, totais, checklist, observações e
    assinaturas."""
    romaneio = get_object_or_404(
        Romaneio.objects.select_related('obra', 'veiculo', 'criado_por'),
        pk=romaneio_id,
    )

    itens = []
    total_volumes = 0
    total_peso_perfil = Decimal('0')
    total_m3 = Decimal('0')
    total_peso_vidro = Decimal('0')

    qs = romaneio.itens.select_related('obra_op', 'obra_op__obra').order_by('obra_op__codigo_documento')
    for seq, item in enumerate(qs, start=1):
        op = item.obra_op
        largura = Decimal(str(op.largura or 0))
        altura = Decimal(str(op.altura or 0))
        quantidade = int(item.quantidade or 0)
        # M³ = L x A x QTD (em metros) — mesma fórmula da planilha
        m3 = (largura * altura * quantidade) / Decimal('1000000') if largura and altura else Decimal('0')

        peso_perfil = item.peso_kg if item.peso_kg is not None else None
        itens.append({
            'seq': seq,
            'tipo': (op.codigo_esquadria or op.tipologia or '').strip(),
            'descricao': (op.descricao or op.sistema or '').strip(),
            'quantidade': quantidade,
            'largura': int(largura) if largura else None,
            'altura': int(altura) if altura else None,
            'observacao': (item.observacao or op.vidro_descricao or '').strip(),
            'localizacao': (op.localizacao or '').strip(),
            'cliente_op': (op.cliente or '').strip(),
            'peso_perfil': peso_perfil,
            'm3': m3,
            'peso_vidro': None,
        })

        total_volumes += quantidade
        if peso_perfil is not None:
            total_peso_perfil += Decimal(str(peso_perfil))
        total_m3 += m3

    # completa a folha até 6 linhas, como no modelo
    linhas_vazias = range(max(0, 6 - len(itens)))

    # Cliente do comprovante: vem da OP (é onde o dado vive); fallback obra.
    cliente = ''
    for i in itens:
        if i.get('cliente_op'):
            cliente = i['cliente_op']
            break
    if not cliente:
        cliente = (romaneio.obra.cliente or '').strip()
    if not cliente:
        cliente = (romaneio.obra.nome or '').strip() if (romaneio.obra.nome or '') != romaneio.obra.codigo else ''

    # Obra sem repetir código quando o nome é igual ao código.
    obra_nome = (romaneio.obra.nome or '').strip()
    obra_exibicao = romaneio.obra.codigo
    if obra_nome and obra_nome != romaneio.obra.codigo:
        obra_exibicao = f'{romaneio.obra.codigo} — {obra_nome}'

    context = {
        'romaneio': romaneio,
        'cliente': cliente,
        'obra_exibicao': obra_exibicao,
        'itens': itens,
        'linhas_vazias': linhas_vazias,
        'total_volumes': total_volumes,
        'total_peso_perfil': total_peso_perfil if total_peso_perfil else None,
        'total_m3': total_m3 if total_m3 else None,
        'total_peso_vidro': total_peso_vidro if total_peso_vidro else None,
        'peso_total': sum((Decimal(str(i['peso_perfil'])) for i in itens if i['peso_perfil'] is not None), Decimal('0')),
        'gerado_em': timezone.now(),
        'hoje': timezone.localdate(),
        'usuario': (request.user.get_full_name() or request.user.username),
    }
    return render(request, 'core/romaneio/imprimir_romaneio.html', context)


@login_required(login_url='login')
@requer_rotina('lista_romaneios')
def excluir_romaneio(request, romaneio_id):
    """Exclui um romaneio (so se ainda nao saiu)."""
    romaneio = get_object_or_404(Romaneio, pk=romaneio_id)
    if request.method != 'POST':
        return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

    # Exclusão de romaneio de entrega é restrita ao superusuário: apaga a carga
    # e o vínculo das OPs, então não fica na mão de qualquer operador.
    if not request.user.is_superuser:
        logger.warning(
            'Exclusao de romaneio %s bloqueada para %s (nao superusuario)',
            romaneio.numero, request.user.username,
        )
        messages.error(
            request,
            'Somente o superusuário pode excluir romaneio de entrega.',
        )
        return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

    if not romaneio.pode_editar:
        messages.error(
            request,
            f'O romaneio {romaneio.numero} já saiu para entrega e não pode '
            f'ser excluído.',
        )
        return redirect('detalhe_romaneio', romaneio_id=romaneio.pk)

    numero = romaneio.numero
    romaneio.delete()
    logger.info('Romaneio %s excluído por %s', numero, request.user.username)
    messages.success(request, f'Romaneio {numero} excluído.')
    return redirect('lista_romaneios')
