"""Etiqueta Vidro — etiquetas dos vidros cadastrados nas OPs.

Regras:
- Cada ObraOPVidro gera uma etiqueta (104 x 50,8 mm) repetida `quantidade` vezes.
- Quando a etiqueta é impressa (retirada), o vidro é marcado no BANCO
  (`etiqueta_retirada`), o que deixa a linha cinza na lista para todos os
  usuários e máquinas. Antes o estado vivia só no localStorage do navegador.
- O botão "Desmarcar" devolve o vidro para pendente (caso a impressão falhe).
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.models import ObraOP, ObraOPVidro
from core.views.permissao import requer_rotina

ITENS_POR_PAGINA = 10


def _peso_str(op):
    """Peso da OP no formato brasileiro: 12.345,678."""
    peso = float(op.peso or 0)
    return f'{peso:,.3f}'.replace(',', '_').replace('.', ',').replace('_', '.')


def _codigo_esquadria_quebrado(codigo):
    """'PA2_34 FALTAREV01' -> 'PA2 34\\nFALTAREV01'.

    O underscore faz parte do código da esquadria (PA2_34) e vira espaço;
    o espaço separa a esquadria do documento/revisão (FALTAREV01), que
    ganha uma linha própria.
    """
    codigo = (codigo or '').strip()
    if not codigo:
        return ''
    partes = codigo.split(None, 1)
    primeira = partes[0].replace('_', ' ')
    return '\n'.join([primeira] + partes[1:]) if len(partes) > 1 else primeira


def _etiquetas_do_vidro(vidro):
    """Uma etiqueta por unidade do vidro (mínimo 1)."""
    return [vidro] * max(1, vidro.quantidade or 1)


def _contexto_print(request, op, etiquetas, vidro=None):
    return {
        'op': op,
        'etiquetas': etiquetas,
        'vidro_unico': vidro,
        'total_etiquetas': len(etiquetas),
        'data_atual': timezone.localdate().strftime('%d/%m/%Y'),
        'peso_op': _peso_str(op),
        'codigo_quebrado': _codigo_esquadria_quebrado(op.codigo_esquadria),
        'marcar_op_id': vidro.op_id if vidro else op.pk,
        'marcar_vidro_id': vidro.pk if vidro else '',
        'url_marcar': reverse('etiqueta_vidro_marcar'),
        'url_voltar': reverse('etiqueta_vidro'),
    }


# ---------------------------------------------------------------------------
# Lista de OPs com vidros
# ---------------------------------------------------------------------------
@login_required(login_url='login')
@requer_rotina('etiqueta_vidro')
def etiqueta_vidro(request):
    """Lista as OPs que têm vidro, com o estado de retirada de cada etiqueta."""
    cliente = (request.GET.get('cliente') or '').strip()
    esquadria = (request.GET.get('esquadria') or '').strip()
    busca = (request.GET.get('q') or '').strip()
    situacao = (request.GET.get('situacao') or 'todas').strip()

    vidros = (
        ObraOPVidro.objects
        .select_related('op', 'op__obra', 'etiqueta_retirada_por')
        .order_by('-op_id', 'posicao', 'pk')
    )
    if cliente:
        vidros = vidros.filter(op__cliente__iexact=cliente)
    if esquadria:
        vidros = vidros.filter(op__codigo_esquadria__iexact=esquadria)
    if busca:
        vidros = vidros.filter(
            Q(op__codigo_esquadria__icontains=busca)
            | Q(op__cliente__icontains=busca)
            | Q(op__obra__codigo__icontains=busca)
            | Q(descricao__icontains=busca)
            | Q(codigo__icontains=busca)
        )

    clientes = sorted(set(
        ObraOP.objects.exclude(cliente='').exclude(cliente__isnull=True)
        .values_list('cliente', flat=True)
    ))
    esquadrias = sorted(set(
        ObraOP.objects.exclude(codigo_esquadria='').values_list('codigo_esquadria', flat=True)
    ))

    grupos = {}
    total_vidros = 0
    total_etiquetas = 0
    total_retirados = 0
    for v in vidros:
        total_vidros += 1
        total_etiquetas += max(1, v.quantidade or 1)
        if v.etiqueta_retirada:
            total_retirados += 1
        g = grupos.setdefault(v.op_id, {
            'op': v.op,
            'vidros': [],
            'retirados': 0,
            'pendentes': 0,
            'etiquetas': 0,
        })
        g['vidros'].append(v)
        g['etiquetas'] += max(1, v.quantidade or 1)
        if v.etiqueta_retirada:
            g['retirados'] += 1
        else:
            g['pendentes'] += 1

    lista_grupos = list(grupos.values())
    for g in lista_grupos:
        g['total'] = len(g['vidros'])
        g['percentual'] = round(100 * g['retirados'] / g['total']) if g['total'] else 0
        g['completo'] = g['pendentes'] == 0

    if situacao == 'pendentes':
        lista_grupos = [g for g in lista_grupos if g['pendentes']]
    elif situacao == 'retiradas':
        lista_grupos = [g for g in lista_grupos if g['completo']]

    paginator = Paginator(lista_grupos, ITENS_POR_PAGINA)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'core/industria/etiqueta_vidro_lista.html', {
        'grupos': page_obj.object_list,
        'page_obj': page_obj,
        'paginator': paginator,
        'total_ops': len(lista_grupos),
        'total_vidros': total_vidros,
        'total_etiquetas': total_etiquetas,
        'total_retirados': total_retirados,
        'total_pendentes': total_vidros - total_retirados,
        'clientes': clientes,
        'cliente': cliente,
        'esquadrias': esquadrias,
        'esquadria': esquadria,
        'busca': busca,
        'situacao': situacao,
        'url_marcar': reverse('etiqueta_vidro_marcar'),
        'url_status': reverse('etiqueta_vidro_status'),
    })


# ---------------------------------------------------------------------------
# Impressão
# ---------------------------------------------------------------------------
@login_required(login_url='login')
@requer_rotina('etiqueta_vidro')
def etiqueta_vidro_op(request, vidro_id):
    """Etiqueta de um vidro específico, repetida conforme a quantidade."""
    vidro = get_object_or_404(
        ObraOPVidro.objects.select_related('op', 'op__obra'), pk=vidro_id
    )
    return render(
        request,
        'core/industria/etiqueta_vidro.html',
        _contexto_print(request, vidro.op, _etiquetas_do_vidro(vidro), vidro),
    )


@login_required(login_url='login')
@requer_rotina('etiqueta_vidro')
def etiqueta_vidro_todos(request, op_id):
    """Todas as etiquetas de uma OP (cada vidro repetido pela sua quantidade)."""
    op = get_object_or_404(ObraOP.objects.select_related('obra'), pk=op_id)
    etiquetas = []
    for v in op.vidros.all().order_by('posicao', 'pk'):
        etiquetas.extend(_etiquetas_do_vidro(v))
    return render(
        request,
        'core/industria/etiqueta_vidro.html',
        _contexto_print(request, op, etiquetas),
    )


# ---------------------------------------------------------------------------
# Estado da etiqueta (retirada / pendente)
# ---------------------------------------------------------------------------
@login_required(login_url='login')
@requer_rotina('etiqueta_vidro')
@require_POST
def etiqueta_vidro_marcar(request):
    """Marca (ou desmarca) as etiquetas como retiradas.

    Aceita POST normal (formulário da lista) e POST de beacon/fetch (chamado
    pela tela de impressão, que envia `ajax=1`).
    """
    vidro_id = (request.POST.get('vidro_id') or '').strip()
    op_id = (request.POST.get('op_id') or '').strip()
    retirada = (request.POST.get('retirada') or '1').strip() not in ('0', 'false', 'nao', 'não')
    ajax = request.POST.get('ajax') == '1'

    if vidro_id.isdigit():
        qs = ObraOPVidro.objects.filter(pk=int(vidro_id))
    elif op_id.isdigit():
        qs = ObraOPVidro.objects.filter(op_id=int(op_id))
    else:
        if ajax:
            return JsonResponse({'ok': False, 'erro': 'Informe op_id ou vidro_id.'}, status=400)
        messages.error(request, 'Não foi possível identificar a OP/vidro.')
        return redirect('etiqueta_vidro')

    afetados = qs.update(
        etiqueta_retirada=retirada,
        etiqueta_retirada_em=timezone.now() if retirada else None,
        etiqueta_retirada_por=request.user if retirada else None,
    )

    if ajax:
        return JsonResponse({'ok': True, 'afetados': afetados, 'retirada': retirada})

    if retirada:
        messages.success(request, f'{afetados} etiqueta(s) marcada(s) como retirada(s).')
    else:
        messages.success(request, f'{afetados} etiqueta(s) devolvida(s) para pendente.')

    destino = request.POST.get('next') or ''
    if not (destino and url_has_allowed_host_and_scheme(
            destino, allowed_hosts={request.get_host()}, require_https=request.is_secure())):
        destino = reverse('etiqueta_vidro')
    return redirect(destino)


@login_required(login_url='login')
@requer_rotina('etiqueta_vidro')
def etiqueta_vidro_status(request):
    """JSON com o estado atual das OPs visíveis (atualiza a lista sem recarregar)."""
    ids = [i for i in (request.GET.get('op_ids') or '').split(',') if i.isdigit()]
    if not ids:
        return JsonResponse({'ok': True, 'ops': {}})
    dados = {}
    for v in ObraOPVidro.objects.filter(op_id__in=[int(i) for i in ids]).values(
            'op_id', 'etiqueta_retirada'):
        item = dados.setdefault(v['op_id'], {'retirados': 0, 'total': 0})
        item['total'] += 1
        if v['etiqueta_retirada']:
            item['retirados'] += 1
    for item in dados.values():
        item['pendentes'] = item['total'] - item['retirados']
        item['completo'] = item['pendentes'] == 0
        item['percentual'] = round(100 * item['retirados'] / item['total']) if item['total'] else 0
    return JsonResponse({'ok': True, 'ops': dados})
