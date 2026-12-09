from .mesas_producao_view import mesas_producao
"""Rastreio de Produção — acompanha a OP pelos setores via QR Code.

Fluxo padrão:
    Estoque → Separação → Corte → Usinagem → Mesa → (com vidro: Encaixilhamento) → Expedição

O operador escaneia o QR Code da OP em cada setor e o sistema
registra data, hora e usuário da passagem. A decisão "tem vidro?" acontece
na Mesa.

O leitor de QR Code funciona como teclado: digita o ID da OP e
pressiona Enter. A tela de escaneamento mantém o campo sempre focado.
"""
import logging
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse

from core.models import (
    MovimentacaoOP,
    RastreioOP,
    SetorProducao,
    garantir_setores_padrao,
)
from django.utils import timezone
from django.db.models import Avg, Count, Q, F, ExpressionWrapper, DurationField
from datetime import timedelta
from core.views.ordem_producao import _buscar_op_por_id
from core.views.permissao import requer_rotina
from core.producao import calcular_minutos_producao

logger = logging.getLogger(__name__)

ITENS_POR_PAGINA = 12

MSG_MIGRATION = (
    'A rotina de rastreio ainda não foi instalada neste servidor. '
    'Execute "python manage.py migrate" para criar as tabelas.'
)


def _garantir_setores():
    """Garante os setores padrão sem quebrar a página se a migration não rodou.

    Retorna True se a tabela existe; False caso contrário (deploy sem migrate).
    """
    try:
        garantir_setores_padrao()
        return True
    except Exception:  # noqa: BLE001 — tabela ausente (migration pendente)
        return False


def _setores_ativos():
    """Lista os setores ativos na ordem do fluxo."""
    return list(SetorProducao.objects.filter(ativo=True).order_by('ordem'))


def _proximo_setor(codigo_atual, tem_vidro):
    """Retorna o próximo setor do fluxo (pulando Encaixilhamento se não tiver vidro)."""
    setores = _setores_ativos()
    codigos = [s.codigo for s in setores]
    if codigo_atual not in codigos:
        return setores[0] if setores else None
    idx = codigos.index(codigo_atual)
    for prox in setores[idx + 1:]:
        if prox.requer_vidro and tem_vidro is False:
            continue
        return prox
    return None


def _setor_anterior(codigo_atual, tem_vidro):
    """Retorna o setor anterior do fluxo (para correções)."""
    setores = _setores_ativos()
    codigos = [s.codigo for s in setores]
    if codigo_atual not in codigos:
        return None
    idx = codigos.index(codigo_atual)
    for ant in reversed(setores[:idx]):
        if ant.requer_vidro and tem_vidro is False:
            continue
        return ant
    return None


def _setor_do_usuario(user, setor_param=''):
    """Retorna o SetorProducao do usuário.

    Superusuário pode informar `setor_param` (código) para agir como um setor.
    """
    if user.is_superuser and setor_param:
        return SetorProducao.objects.filter(codigo=setor_param).first()
    perfil = getattr(user, 'perfil', None)
    if perfil and perfil.setor_producao_id:
        return perfil.setor_producao
    return None


def _painel_mesas():
    """Estado das 7 mesas: qual OP está em produção, desde quando e quem bipou.

    Sete operadores usam o MESMO computador. Um único "última leitura" na tela
    faz o segundo achar que a OP do primeiro é a dele — por isso a tela mostra
    uma coluna por mesa, e não um estado global.
    """
    mesas = {n: None for n in range(1, 8)}
    movs = (
        MovimentacaoOP.objects
        .filter(setor='mesa', mesa__isnull=False, data_saida__isnull=True)
        .select_related('rastreio', 'usuario_entrada')
        .order_by('-data_entrada')
    )
    agora = timezone.localtime()
    for m in movs:
        if m.mesa not in mesas or mesas[m.mesa] is not None:
            continue  # mantém a movimentação mais recente da mesa
        r = m.rastreio
        entrada = timezone.localtime(m.data_entrada) if m.data_entrada else None
        minutos = int((agora - entrada).total_seconds() // 60) if entrada else 0
        usu = m.usuario_entrada
        mesas[m.mesa] = {
            'op_id': r.op_id if r else None,
            'op_numero': (r.op_numero or r.op_id) if r else '',
            'variante': ((r.variante or r.produto or '') if r else ''),
            'desde': entrada.strftime('%H:%M') if entrada else '',
            'minutos': minutos,
            'usuario': (usu.get_full_name() or usu.username) if usu else '',
        }
    return [{'numero': n, 'info': mesas[n]} for n in range(1, 8)]


def _pode_gerenciar(user):
    """Só gerência (ou superusuário) pode registrar movimentações."""
    if user.is_superuser:
        return True
    perfil = getattr(user, 'perfil', None)
    return bool(perfil and perfil.nivel_acesso == 'GERENCIA')


def _pode_registrar(user):
    """Quem pode registrar movimentação na tela de Produção.

    O operador de chão de fábrica (peão) tem um setor de produção vinculado no
    perfil — é ele quem bipa a peça. Gerência e superusuário também podem.
    """
    if user.is_superuser:
        return True
    perfil = getattr(user, 'perfil', None)
    if not perfil:
        return False
    if perfil.nivel_acesso == 'GERENCIA':
        return True
    return bool(perfil.setor_producao_id)


ICONES_SETOR = {
    'estoque': 'fa-warehouse',
    'separacao': 'fa-boxes-stacked',
    'corte': 'fa-scissors',
    'usinagem': 'fa-gears',
    'mesa': 'fa-table-cells',
    'encaixilhamento': 'fa-border-all',
    'expedicao': 'fa-truck',
}


def _minutos_para_texto(minutos):
    """Formata minutos para '2h 30min' / '45min'. Usado nos gráficos."""
    if not minutos or minutos <= 0:
        return '—'
    if minutos < 60:
        return f'{int(round(minutos))}min'
    horas = int(minutos // 60)
    mins = int(round(minutos % 60))
    return f'{horas}h {mins}min' if mins else f'{horas}h'


def _tem_filtro_ativo(get_params):
    """True se algum filtro está aplicado (para destacar a barra na tela)."""
    return any(
        (get_params.get(chave) or '').strip()
        for chave in ('q', 'setor', 'status', 'vidro', 'obra', 'cliente', 'mesa')
    )


def _filtrar_rastreios(queryset, get_params):
    """Aplica os filtros da barra sobre um queryset de RastreioOP.

    Fonte única de verdade: a mesma função alimenta KPIs, os três gráficos e a
    tabela. Antes cada bloco montava seu próprio queryset e os gráficos ficavam
    presos ao banco inteiro — filtrar por setor não mudava nada neles.
    """
    q = (get_params.get('q') or '').strip()
    setor = (get_params.get('setor') or '').strip()
    status = (get_params.get('status') or '').strip()
    vidro = (get_params.get('vidro') or '').strip()
    obra = (get_params.get('obra') or '').strip()
    cliente = (get_params.get('cliente') or '').strip()
    mesa = (get_params.get('mesa') or '').strip()

    if q:
        queryset = queryset.filter(
            Q(op_numero__icontains=q)
            | Q(obra__icontains=q)
            | Q(produto__icontains=q)
            | Q(variante__icontains=q)
        )
    if setor:
        queryset = queryset.filter(setor_atual=setor)
    if status == 'LIBERADA':
        queryset = queryset.filter(aguardando_saida=True, status='EM_PRODUCAO')
    elif status:
        queryset = queryset.filter(status=status)
    if vidro == 'sim':
        queryset = queryset.filter(tem_vidro=True)
    elif vidro == 'nao':
        queryset = queryset.filter(tem_vidro=False)
    elif vidro == 'a_definir':
        queryset = queryset.filter(tem_vidro__isnull=True)
    if obra:
        queryset = queryset.filter(obra=obra)
    # Cliente fica na ObraOP (o RastreioOP só guarda o op_id).
    if cliente:
        from core.models import ObraOP
        ids_cliente = ObraOP.objects.filter(
            cliente__icontains=cliente
        ).values_list('pk', flat=True)
        queryset = queryset.filter(op_id__in=ids_cliente)
    # Mesa fica nas movimentações do setor Mesa.
    if mesa:
        queryset = queryset.filter(
            movimentacoes__setor='mesa', movimentacoes__mesa=int(mesa)
        ).distinct()

    return queryset


def _montar_fluxo(rastreio):
    """Monta a trilha do fluxo produtivo com o estado de cada setor.

    Devolve uma lista de dicts (codigo, nome, icone, estado, tempo) pronta para
    o template — evita lógica condicional pesada dentro do HTML.
    estado: 'concluido' | 'atual' | 'pendente'
    """
    setores = _setores_ativos()
    tem_vidro = rastreio.tem_vidro if rastreio else None

    # Setores que fazem parte do fluxo desta OP (pula Encaixilhamento sem vidro)
    ativos = [
        s for s in setores
        if not (s.requer_vidro and tem_vidro is False)
    ]
    codigos = [s.codigo for s in ativos]
    atual = rastreio.setor_atual if rastreio else ''
    idx_atual = codigos.index(atual) if atual in codigos else -1

    fluxo = []
    for pos, setor in enumerate(ativos):
        tempo = rastreio.tempo_no_setor_formatado(setor.codigo) if rastreio else '—'
        if not rastreio:
            estado = 'pendente'
        elif rastreio.concluida:
            estado = 'concluido'
        elif setor.codigo == atual:
            estado = 'atual'
        elif idx_atual >= 0 and pos < idx_atual:
            estado = 'concluido'
        else:
            estado = 'pendente'
        fluxo.append({
            'codigo': setor.codigo,
            'nome': setor.nome,
            'icone': ICONES_SETOR.get(setor.codigo, 'fa-industry'),
            'estado': estado,
            'tempo': tempo if tempo != '—' else '',
        })
    return fluxo


def _limite_quantidade(rastreio):
    """Quantidade maxima que a OP comporta (None = sem limite conhecido)."""
    total = getattr(rastreio, 'quantidade_total', None)
    return total if total else None


def _validar_quantidade(rastreio, qtd):
    """Confere a quantidade informada contra o total da OP.

    O operador nao pode informar que produziu mais pecas do que a OP pede.
    Um erro de digitacao (55 em vez de 5) liberava o setor com um numero
    impossivel e o rastreio ficava com quantidade maior que a OP inteira.

    Retorna a mensagem de erro, ou None se estiver dentro do limite.
    """
    if qtd is None:
        return None
    limite = _limite_quantidade(rastreio)
    if limite and qtd > limite:
        plural = 'pecas' if limite != 1 else 'peca'
        return (
            f'Quantidade maior que a OP: ela pede {limite} {plural} '
            f'e voce informou {qtd}. Corrija para no maximo {limite}.'
        )
    return None


def _registrar_por_setor(request, op_id, setor_usuario, vidro='', observacao_saida='',
                         quantidade_produzida=None, pedir_quantidade=True, mesa=None,
                         pedir_observacao=False, obs_confirmada=False):
    """Registra automaticamente a passagem da OP pelo setor do usuário.

    Lógica de DUPLO BIP:
    - 1º bip (entrada): operador do setor bipa para iniciar o trabalho
    - 2º bip (saída): operador do setor bipa novamente para finalizar e liberar
    - O próximo setor só pode receber após o setor anterior ter bipado a saída

    Fluxo especial para o setor MESA:
    - 1º bip: apenas registra entrada (sem perguntas)
    - 2º bip: pergunta mesa (1-7), depois pergunta vidro (sim/não), depois libera

    Retorna (erro, resultado, precisa_mesa, precisa_vidro):
      - erro: mensagem de erro (ou None)
      - resultado: dict com dados do registro (ou None)
      - precisa_mesa: True se o setor Mesa precisa informar o número da mesa (2º bip)
      - precisa_vidro: True se o setor Mesa precisa decidir sobre vidro (após mesa)

    `pedir_quantidade`:
      - True (padrão)  — no 2º bip sem quantidade, devolve o formulário para o
        operador informar quantas peças produziu (tela "Escanear OP").
      - False          — no 2º bip libera o setor direto, sem perguntar nada
        (tela "Produção", onde a quantidade não é coletada).
    """
    rastreio = RastreioOP.objects.filter(op_id=op_id).first()
    codigo_setor = setor_usuario.codigo

    # --- OP ainda não iniciada: só o Estoque pode iniciar ---
    if not rastreio:
        primeiro = _setores_ativos()[0] if _setores_ativos() else None
        if not primeiro or codigo_setor != primeiro.codigo:
            return (
                f'A OP ainda não foi iniciada. Ela precisa ser lida primeiro '
                f'pelo setor de {primeiro.nome if primeiro else "Estoque"}.',
                None,
                False,
                False,
            )
        # Busca dados da ObraOP
        obra_op = _buscar_obra_op_por_id(op_id)
        if obra_op:
            dados = {
                'NumeroDocumento': obra_op.codigo_esquadria,
                'ProjetoObra': obra_op.obra.codigo if obra_op.obra else '',
                'Produto': obra_op.tipologia or '',
                'Variante': obra_op.codigo_esquadria or '',
            }
        else:
            dados = None
            try:
                dados = _buscar_op_por_id(op_id)
            except Exception:  # noqa: BLE001
                dados = None
        dados = dados or {}

        # Busca quantidade total da OP na ObraOP
        quantidade_total = None
        if obra_op:
            quantidade_total = obra_op.quantidade

        with transaction.atomic():
            rastreio = RastreioOP.objects.create(
                op_id=op_id,
                op_numero=dados.get('NumeroDocumento') or '',
                obra=dados.get('ProjetoObra') or '',
                produto=dados.get('Produto') or '',
                variante=dados.get('Variante') or '',
                setor_atual=codigo_setor,
                status='EM_PRODUCAO',
                aguardando_saida=False,
                quantidade_total=quantidade_total,
            )
            MovimentacaoOP.objects.create(
                rastreio=rastreio,
                setor=codigo_setor,
                setor_nome=setor_usuario.nome,
                usuario_entrada=request.user,
                observacao_entrada='Início do rastreio',
                data_entrada=timezone.now(),
            )

        logger.info(
            'Rastreio iniciado — OP %s pelo usuário %s no setor %s (1º bip)',
            op_id, request.user.username, setor_usuario.nome,
        )
        return (None, {'rastreio': rastreio, 'setor': setor_usuario, 'iniciou': True, 'bip': 'entrada'}, False, False)

    # --- OP já concluída ---
    if rastreio.concluida:
        return ('Esta OP já foi concluída e não pode receber novas leituras.', None, False, False)

    # --- Fluxo especial do setor MESA ---
    if rastreio.setor_atual == 'mesa' and codigo_setor == 'mesa':
        # Se está no mesmo setor (Mesa) e não bipou a saída ainda → 2º bip
        if not rastreio.aguardando_saida:
            # A mesa já foi escolhida na ENTRADA (é a identidade do operador
            # neste PC compartilhado). Aqui só confirma a mesa gravada.
            mov_aberta = (
                MovimentacaoOP.objects
                .filter(rastreio=rastreio, setor='mesa', data_saida__isnull=True)
                .order_by('-pk')
                .first()
            )
            mesa_num = None
            if mesa not in (None, ''):
                try:
                    mesa_num = int(mesa)
                    if mesa_num < 1 or mesa_num > 7:
                        return ('Número da mesa inválido. Informe um número de 1 a 7.', None, False, False)
                except (ValueError, TypeError):
                    return ('Número da mesa inválido. Informe um número de 1 a 7.', None, False, False)
            elif mov_aberta and mov_aberta.mesa:
                mesa_num = mov_aberta.mesa
            else:
                # OP antiga (entrada feita antes desta regra): pergunta agora.
                return (
                    None,
                    {'rastreio': rastreio, 'setor': setor_usuario, 'iniciou': False, 'bip': 'entrada', 'precisa_mesa': True},
                    True,  # precisa_mesa
                    False, # precisa_vidro
                )
            
            # 2º passo do 2º bip: pedir vidro (sim/não)
            if vidro not in ('sim', 'nao'):
                return (
                    None,
                    {'rastreio': rastreio, 'setor': setor_usuario, 'iniciou': False, 'bip': 'entrada', 
                     'mesa_definida': mesa_num, 'precisa_vidro': True},
                    False, # precisa_mesa
                    True,  # precisa_vidro
                )
            
            # 3º passo: ambos fornecidos — pedir quantidade antes de liberar.
            # Na tela de Produção o operador de Mesa deve informar quantas
            # peças produziu antes de finalizar o bip (etiqueta).
            # A liberação só acontece no POST, quando a quantidade vem preenchida.
            if quantidade_produzida is None and pedir_quantidade:
                return (
                    None,
                    {'rastreio': rastreio, 'setor': setor_usuario,
                     'iniciou': False, 'bip': 'entrada',
                     'mesa_definida': mesa_num, 'precisa_quantidade_etiqueta': True},
                    False,
                    False,
                )

            # Sem limite de quantidade na Mesa: o operador informa livremente
            # quantas peças produziu (a etiqueta não é limitada ao total da OP).

            rastreio.tem_vidro = (vidro == 'sim')

            with transaction.atomic():
                # Atualiza a movimentação da Mesa com o número da mesa
                MovimentacaoOP.objects.filter(
                    rastreio=rastreio,
                    setor='mesa',
                    data_saida__isnull=True,
                ).update(
                    mesa=mesa_num,
                    data_saida=timezone.now(),
                    usuario_saida=request.user,
                    observacao_saida=observacao_saida,
                    quantidade_produzida=quantidade_produzida,
                )
                
                # Salva a decisão de vidro no rastreio
                rastreio.save(update_fields=['tem_vidro'])
                
                # Libera a OP para o próximo setor
                rastreio.aguardando_saida = True
                rastreio.save(update_fields=['aguardando_saida'])
            
            logger.info(
                'OP %s liberada do setor Mesa (2º bip) — Mesa %s, Vidro: %s — usuário %s',
                op_id, mesa_num, 'SIM' if rastreio.tem_vidro else 'NÃO', request.user.username,
            )
            
            proximo = _proximo_setor('mesa', rastreio.tem_vidro)
            proximo_nome = proximo.nome if proximo else 'Finalizado'
            
            return (
                None,
                {
                    'rastreio': rastreio, 
                    'setor': setor_usuario, 
                    'iniciou': False, 
                    'bip': 'saida',
                    'mesa': mesa_num,
                    'tem_vidro': rastreio.tem_vidro,
                    'proximo_setor': proximo_nome,
                    'liberada_com_sucesso': True
                },
                False, # precisa_mesa
                False, # precisa_vidro
            )
        
        # Já bipou a saída da Mesa, aguardando próximo setor receber
        else:
            return (
                f'A OP já foi liberada do setor de {setor_usuario.nome}. '
                f'Aguardando o próximo setor receber.',
                None,
                False, False
            )

    # --- OP está no MESMO setor do usuário (outros setores): verificar se é 1º ou 2º bip ---
    if rastreio.setor_atual == codigo_setor:
        # Se já bipou a entrada e NÃO bipou a saída → este é o 2º bip (saída)
        if not rastreio.aguardando_saida:
            # Separação: antes de liberar a OP, o operador anota se ela está
            # saindo com perfil faltante (vai para observacao_saida).
            if pedir_observacao and codigo_setor == 'separacao' and not obs_confirmada:
                return (
                    None,
                    {'rastreio': rastreio, 'setor': setor_usuario,
                     'iniciou': False, 'bip': 'entrada', 'precisa_observacao': True},
                    False,
                    False,
                )

            # Sem a quantidade informada: na tela de Produção a saída é
            # registrada direto (a quantidade não é coletada lá). Na tela
            # "Escanear OP" devolve o formulário, como antes.
            if quantidade_produzida is None and pedir_quantidade:
                return (
                    None,
                    {'rastreio': rastreio, 'setor': setor_usuario,
                     'iniciou': False, 'bip': 'entrada', 'precisa_quantidade': True},
                    False,
                    False,
                )

            # Nao deixa informar mais pecas do que a OP pede
            erro_qtd = _validar_quantidade(rastreio, quantidade_produzida)
            if erro_qtd:
                return (erro_qtd, None, False, False)

            with transaction.atomic():
                update_fields = {
                    'data_saida': timezone.now(),
                    'usuario_saida': request.user,
                    'observacao_saida': observacao_saida,
                }
                if quantidade_produzida is not None:
                    update_fields['quantidade_produzida'] = quantidade_produzida

                MovimentacaoOP.objects.filter(
                    rastreio=rastreio,
                    setor=codigo_setor,
                    data_saida__isnull=True,
                ).update(**update_fields)

                rastreio.aguardando_saida = True
                rastreio.save(update_fields=['aguardando_saida'])

            logger.info(
                'OP %s liberada do setor %s (2º bip) — usuário %s',
                op_id, setor_usuario.nome, request.user.username,
            )
            # `proximo_setor`: a tela de Produção mostra em letras grandes
            # para onde a OP vai ("Agora vai para USINAGEM").
            prox = _proximo_setor(codigo_setor, rastreio.tem_vidro)
            return (
                None,
                {'rastreio': rastreio, 'setor': setor_usuario, 'iniciou': False, 'bip': 'saida',
                 'proximo_setor': prox.nome if prox else 'Expedição (fim do fluxo)',
                 'observacao_saida': observacao_saida},
                False,
                False,
            )
        else:
            # Já bipou a saída, está aguardando o próximo setor receber
            return (
                f'A OP já foi liberada do setor de {setor_usuario.nome}. '
                f'Aguardando o próximo setor receber.',
                None,
                False,
                False,
            )

    # --- OP está em outro setor: verificar se pode receber ---
    # O setor atual já bipou a saída? Se não, o próximo setor não pode receber
    if not rastreio.aguardando_saida:
        return (
            f'A OP ainda está em {rastreio.setor_atual_nome}. '
            f'O operador precisa bipar a saída antes de liberar para o próximo setor.',
            None,
            False,
            False,
        )

    # --- Valida se é o próximo setor esperado ---
    proximo = _proximo_setor(rastreio.setor_atual, rastreio.tem_vidro)
    if not proximo:
        return ('Não há próximo setor no fluxo.', None, False, False)

    if proximo.codigo != codigo_setor:
        return (
            f'Fora de ordem. A OP está em {rastreio.setor_atual_nome} e o próximo '
            f'setor é {proximo.nome}. O setor de {setor_usuario.nome} só pode ler '
            f'após essa etapa.',
            None,
            False,
            False,
        )

    # --- Receber no próximo setor (1º bip) ---
    # SETOR MESA: a mesa é a identidade do operador (os 7 mesários usam o MESMO
    # login neste computador). Por isso ela é perguntada JÁ NA ENTRADA, e fica
    # gravada na movimentação — assim o painel mostra a OP de cada mesa e o
    # próximo que senta no PC não confunde a OP do colega com a dele.
    mesa_entrada = None
    if codigo_setor == 'mesa':
        if mesa not in (None, ''):
            try:
                mesa_entrada = int(mesa)
                if mesa_entrada < 1 or mesa_entrada > 7:
                    return ('Número da mesa inválido. Informe um número de 1 a 7.', None, False, False)
            except (ValueError, TypeError):
                return ('Número da mesa inválido. Informe um número de 1 a 7.', None, False, False)
        else:
            return (
                None,
                {'rastreio': rastreio, 'setor': setor_usuario, 'iniciou': False,
                 'bip': 'entrada', 'precisa_mesa': True},
                True,   # precisa_mesa
                False,  # precisa_vidro
            )

    with transaction.atomic():
        rastreio.setor_atual = codigo_setor
        rastreio.aguardando_saida = False
        # Se não há próximo setor, a OP é concluída ao chegar no último
        if _proximo_setor(codigo_setor, rastreio.tem_vidro) is None:
            rastreio.status = 'CONCLUIDA'
        else:
            rastreio.status = 'EM_PRODUCAO'
        rastreio.save(update_fields=['setor_atual', 'aguardando_saida', 'status'])
        MovimentacaoOP.objects.create(
            rastreio=rastreio,
            setor=codigo_setor,
            setor_nome=setor_usuario.nome,
            mesa=mesa_entrada,
            usuario_entrada=request.user,
            observacao_entrada='Recebimento no setor',
            data_entrada=timezone.now(),
        )

    logger.info(
        'OP %s recebida no setor %s (1º bip) — usuário %s',
            op_id, setor_usuario.nome, request.user.username,
        )

    if mesa_entrada:
        return (
            None,
            {'rastreio': rastreio, 'setor': setor_usuario, 'iniciou': False,
             'bip': 'entrada', 'mesa': mesa_entrada},
            False,
            False,
        )

    return (None, {'rastreio': rastreio, 'setor': setor_usuario, 'iniciou': False, 'bip': 'entrada'}, False, False)

@login_required(login_url='login')
@requer_rotina('rastreio_producao')
def rastreio_producao(request):
    """Painel com todas as OPs em rastreio.

    Filtros: a barra de filtros alimenta TUDO — KPIs, os três gráficos e a
    tabela. Antes os gráficos eram calculados sobre o banco inteiro, então
    filtrar não mudava nada neles.

    Cada gráfico ainda tem seus próprios controles (métrica, agrupamento,
    janela de dias), resolvidos no navegador para trocar sem recarregar.
    """
    if not _garantir_setores():
        messages.error(request, MSG_MIGRATION)
        return render(request, 'core/industria/rastreio_producao.html', {
            'page_obj': None,
            'rastreios': [],
            'setores': [],
            'filtros': request.GET,
            'querystring': '',
            'migration_pendente': True,
        })

    setores = _setores_ativos()

    # ------------------------------------------------------------------
    # Base: todos os rastreios. Os filtros abaixo reduzem este conjunto e o
    # resultado alimenta KPIs, gráficos e tabela (antes só a tabela).
    # ------------------------------------------------------------------
    rastreios = _filtrar_rastreios(RastreioOP.objects.all(), request.GET)

    # Adiciona cliente e tempo no setor para cada rastreio (evita N+1 no template)
    from core.models import ObraOP
    op_ids = list(rastreios.values_list('op_id', flat=True))
    # Busca cliente da ObraOP
    ops_cliente = dict(
    ObraOP.objects.filter(pk__in=op_ids)
    .values_list('pk', 'cliente')
    )
    # Busca peso da ObraOP
    ops_peso = dict(
    ObraOP.objects.filter(pk__in=op_ids)
    .values_list('pk', 'peso')
    )

    # Converte para lista e adiciona campos extras
    rastreios_list = list(rastreios)
    for r in rastreios_list:
        r.cliente_display = ops_cliente.get(r.op_id, "—")
        r.peso_display = ops_peso.get(r.op_id)
    # tempo_no_setor_atual_formatado já é property do model

    # tempo_no_setor_atual_formatado já property do model

    paginator = Paginator(rastreios_list, ITENS_POR_PAGINA)
    page_obj = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop('page', None)

    # ------------------------------------------------------------------
    # KPIs — calculados sobre o conjunto filtrado
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    rastreios_ativos = rastreios.filter(status='EM_PRODUCAO')
    rastreios_concluidos = rastreios.filter(status='CONCLUIDA')

    ops_sem_problema = ops_atencao = ops_critico = 0
    for r in rastreios_ativos:
        if r.status_tempo == 'CRITICO':
            ops_critico += 1
        elif r.status_tempo == 'ATENCAO':
            ops_atencao += 1
        else:
            ops_sem_problema += 1

    # ------------------------------------------------------------------
    # Gráfico 1 — Tempo por setor (média e total, em horário útil)
    #
    # Usa `calcular_minutos_producao`, o mesmo cálculo do resto do sistema:
    # conta só o horário de fábrica (7h-11h, 12h12-17h; sexta até 16h) e
    # ignora noites, almoço e fins de semana. Antes o gráfico subtraía os
    # timestamps direto, então uma OP que ficou das 17h de sexta às 7h de
    # segunda aparecia com ~3.800 min de "trabalho" que nunca existiu.
    # ------------------------------------------------------------------
    movimentacoes = MovimentacaoOP.objects.filter(
        rastreio__in=rastreios,
        data_entrada__isnull=False,
    )
    movs_por_setor = {}
    for mov in movimentacoes.only('setor', 'data_entrada', 'data_saida'):
        minutos = calcular_minutos_producao(mov.data_entrada, mov.data_saida)
        if minutos <= 0:
            continue
        acumulado = movs_por_setor.setdefault(mov.setor, {'soma': 0.0, 'n': 0})
        acumulado['soma'] += minutos
        acumulado['n'] += 1

    tempo_setores_medio = []
    tempo_setores_total = []
    for setor in setores:
        dados = movs_por_setor.get(setor.codigo)
        if dados:
            media = dados['soma'] / dados['n']
            total = dados['soma']
        else:
            media = total = 0
        tempo_setores_medio.append({
            'nome': setor.nome,
            'valor': round(media, 1),
            'texto': _minutos_para_texto(media),
        })
        tempo_setores_total.append({
            'nome': setor.nome,
            'valor': round(total, 1),
            'texto': _minutos_para_texto(total),
        })

    # ------------------------------------------------------------------
    # Gráfico 2 — Distribuição (por setor atual, status ou vidro)
    # ------------------------------------------------------------------
    def _distribuicao(rotulos):
        """Conta o conjunto filtrado para cada rótulo e descarta os zeros."""
        itens = []
        for chave, nome in rotulos:
            if chave is None:
                qtd = rastreios.filter(tem_vidro__isnull=True).count()
            elif chave in ('SIM', 'NAO'):
                qtd = rastreios.filter(tem_vidro=(chave == 'SIM')).count()
            elif chave in ('EM_PRODUCAO', 'CONCLUIDA'):
                qtd = rastreios.filter(status=chave).count()
            else:
                qtd = rastreios.filter(setor_atual=chave).count()
            if qtd:
                itens.append({'nome': nome, 'quantidade': qtd})
        return itens

    dist_setor = _distribuicao([(s.codigo, s.nome) for s in setores])
    dist_status = _distribuicao([
        ('EM_PRODUCAO', 'Em Produção'),
        ('CONCLUIDA', 'Concluída'),
    ])
    dist_vidro = _distribuicao([
        ('SIM', 'Com vidro'),
        ('NAO', 'Sem vidro'),
        (None, 'A definir'),
    ])

    # ------------------------------------------------------------------
    # Gráfico 3 — Concluídas por dia (janelas de 7, 30 e 90 dias)
    # ------------------------------------------------------------------
    def _concluidas_por_dia(dias):
        from datetime import date, timedelta as _td
        hoje = date.today()
        # Uma consulta só: agrupa por dia e depois preenche os vazios.
        contagem = (
            rastreios_concluidos
            .filter(atualizado_em__date__gte=hoje - _td(days=dias - 1))
            .values_list('atualizado_em__date', flat=True)
        )
        por_dia = {}
        for d in contagem:
            por_dia[d] = por_dia.get(d, 0) + 1
        serie = []
        for i in range(dias - 1, -1, -1):
            dia = hoje - _td(days=i)
            serie.append({
                'dia': dia.strftime('%d/%m'),
                'quantidade': por_dia.get(dia, 0),
            })
        return serie

    # ------------------------------------------------------------------
    # Opções de filtro (obras existentes, período selecionado)
    # ------------------------------------------------------------------
    obras = list(
        RastreioOP.objects.exclude(obra='')
        .values_list('obra', flat=True)
        .distinct()
        .order_by('obra')
    )

    # Opções de cliente (para o filtro) — vem da ObraOP, ligada pelo op_id.
    clientes = sorted(set(
        ObraOP.objects.exclude(cliente='')
        .values_list('cliente', flat=True)
    ))
    # Mesas que já apareceram nas movimentações (para o filtro).
    # Sempre 1 a 8 (a mesa 8 é a ACM), mesmo quando ainda não há movimentações.
    mesas = [str(i) for i in range(1, 9)]

    # ------------------------------------------------------------------
    # Gráfico 4 — Peso por Setor (peso atual por setor)
    # ------------------------------------------------------------------
    # Calcula peso somando apenas o peso das OPs que ESTÃO ATUALMENTE em cada setor.
    # Não multiplica o peso por cada setor que a OP já passou (mesmo físico, não multiplica).
    # Mostra TODOS os setores ativos, mesmo com peso 0.
    from core.models import ObraOP
    op_ids = list(rastreios.values_list('op_id', flat=True))
    ops_peso = dict(
        ObraOP.objects.filter(pk__in=op_ids)
        .values_list('pk', 'peso')
    )

    # ------------------------------------------------------------------
    # KPIs de PESO (3 exibidores)
    #   - Lancado: TUDO que está na rotina de Ordem de Produção (ObraOP),
    #     inclusive concluídas, liberadas e as que ainda não produziram.
    #   - Em producao: OPs do rastreio NAO concluidas (inclui liberadas).
    #   - Concluido: OPs do rastreio com status CONCLUIDA.
    # O lançado vem direto da ObraOP (349 OPs), não do rastreio (266 OPs).
    # ------------------------------------------------------------------
    from django.db.models import Sum as _Sum
    peso_lancado = float(
        ObraOP.objects.aggregate(total=_Sum('peso'))['total'] or 0
    )
    peso_concluido = sum(
        float(ops_peso.get(r.op_id) or 0)
        for r in rastreios if r.status == 'CONCLUIDA'
    )
    peso_em_producao = sum(
        float(ops_peso.get(r.op_id) or 0)
        for r in rastreios if r.status != 'CONCLUIDA'
    )

    # ------------------------------------------------------------------
    # Previsão de fechamento do mês
    #   Produção do mês = peso das OPs que SAÍRAM DA MESA (peça produzida),
    #   contando cada OP uma única vez.
    #   Média diária = produção / dias úteis já decorridos.
    #   Previsão = média x dias úteis do mês (seg-sex).
    # ------------------------------------------------------------------
    from datetime import date as _date, timedelta as _timedelta

    from core.models import MovimentacaoOP as _Movimentacao

    hoje = _date.today()
    inicio_mes = hoje.replace(day=1)
    fim_mes = (inicio_mes.replace(day=28) + _timedelta(days=4)).replace(day=1) - _timedelta(days=1)

    def _dias_uteis(ini, fim):
        total, dia = 0, ini
        while dia <= fim:
            if dia.weekday() < 5:
                total += 1
            dia += _timedelta(days=1)
        return total

    dias_uteis_decorridos = _dias_uteis(inicio_mes, hoje)
    dias_uteis_mes = _dias_uteis(inicio_mes, fim_mes)
    dias_uteis_restantes = max(0, dias_uteis_mes - dias_uteis_decorridos)

    # OPs produzidas no mês (saíram da mesa) — cada OP conta uma vez
    ids_mes = (_Movimentacao.objects
               .filter(setor='mesa',
                       data_saida__date__gte=inicio_mes,
                       data_saida__date__lte=hoje)
               .values_list('rastreio__op_id', flat=True)
               .distinct())
    peso_mes = float(
        ObraOP.objects.filter(pk__in=list(ids_mes))
        .aggregate(total=_Sum('peso'))['total'] or 0
    )
    media_dia = peso_mes / dias_uteis_decorridos if dias_uteis_decorridos else 0.0
    previsao_kg = media_dia * dias_uteis_mes

    previsao = {
        'peso_mes': round(peso_mes, 1),
        'media_dia': round(media_dia, 1),
        'previsao_kg': round(previsao_kg, 1),
        'previsao_t': round(previsao_kg / 1000, 2),
        'dias_uteis_decorridos': dias_uteis_decorridos,
        'dias_uteis_mes': dias_uteis_mes,
        'dias_uteis_restantes': dias_uteis_restantes,
    }

    # Inicializa TODOS os setores ativos com peso 0
    peso_setor = {s.nome: 0.0 for s in setores}
    peso_por_setor_detalhado = {s.codigo: {'nome': s.nome, 'valor': 0.0} for s in setores}

    # Soma o peso das OPs pelo setor ATUAL (rastreio.setor_atual)
    for r in rastreios:
        peso = ops_peso.get(r.op_id) or 0
        if peso:
            setor_nome = r.setor_atual_nome
            setor_codigo = r.setor_atual
            peso_setor[setor_nome] = peso_setor.get(setor_nome, 0) + float(peso)
            if setor_codigo in peso_por_setor_detalhado:
                peso_por_setor_detalhado[setor_codigo]['valor'] += float(peso)

    peso_por_setor = [
        {'nome': k, 'valor': round(v, 1), 'texto': f'{v:,.1f} kg'.replace(',', 'X').replace('.', ',').replace('X', '.')}
        for k, v in sorted(peso_setor.items(), key=lambda x: -x[1])
    ]

    # Converte para lista ordenada
    peso_por_setor_detalhado_lista = [
        {'codigo': k, 'nome': v['nome'], 'valor': round(v['valor'], 1),
         'texto': f'{v["valor"]:,.1f} kg'.replace(',', 'X').replace('.', ',').replace('X', '.')}
    for k, v in sorted(peso_por_setor_detalhado.items(), key=lambda x: -x[1]['valor'])
    ]

    context = {
            'page_obj': page_obj,
            'rastreios': page_obj.object_list,
            'setores': setores,
            'obras': obras,
            'clientes': clientes,
            'mesas': mesas,
            'filtros': request.GET,
            'querystring': params.urlencode(),
            'tem_filtro_ativo': _tem_filtro_ativo(request.GET),
            'kpis': {
                'total_ativas': rastreios_ativos.count(),
                'total_concluidas': rastreios_concluidos.count(),
                'sem_problema': ops_sem_problema,
                'atencao': ops_atencao,
                'critico': ops_critico,
                'peso_lancado': round(peso_lancado, 1),
                'peso_em_producao': round(peso_em_producao, 1),
                'peso_concluido': round(peso_concluido, 1),
            },
            'previsao': previsao,
            'tempo_setores_medio': tempo_setores_medio,
            'tempo_setores_total': tempo_setores_total,
            'dist_setor': dist_setor,
            'dist_status': dist_status,
            'dist_vidro': dist_vidro,
            'peso_por_setor': peso_por_setor,
            'peso_por_setor_detalhado': peso_por_setor_detalhado_lista,
            'concluidas_7': _concluidas_por_dia(7),
            'concluidas_30': _concluidas_por_dia(30),
            'concluidas_90': _concluidas_por_dia(90),
    }
    return render(request, 'core/industria/rastreio_producao.html', context)



@login_required(login_url='login')
@requer_rotina('rastreio_producao')
def rastreio_op(request, op_id):
    """Tela de rastreio de uma OP (aberta ao escanear o código de barras)."""
    if not _garantir_setores():
        messages.error(request, MSG_MIGRATION)
        return render(request, "core/industria/rastreio_op.html", {
            'op_id': op_id,
            'rastreio': None,
            'dados': {},
            'info': {
                'op_numero': str(op_id),
                'obra': '—',
                'produto': '—',
                'variante': '—',
            },
            'erro_conexao': None,
            'setores': [],
            'setor_atual': None,
            'proximo': None,
            'anterior': None,
            'movimentacoes': [],
            'precisa_decidir_vidro': False,
            'migration_pendente': True,
        })

    rastreio = RastreioOP.objects.filter(op_id=op_id).first()

    if request.method == 'POST' and request.POST.get('acao') == 'finalizar_op':
        # Atalho de gestão: encerra a OP direto na Expedição, sem bipar setor a setor.
        if not request.user.is_superuser:
            messages.error(
                request,
                'Somente o superusuário pode finalizar a OP direto na Expedição.',
            )
        else:
            from core.views.ordem_producao import _finalizar_op_na_expedicao

            obra_op_post = _buscar_obra_op_por_id(op_id)
            if not obra_op_post:
                messages.error(request, f'OP {op_id} não encontrada na Ordem de Produção.')
            else:
                feito, msg = _finalizar_op_na_expedicao(obra_op_post, request.user)
                (messages.success if feito else messages.error)(request, msg)
        return redirect('rastreio_op', op_id=op_id)

    obra_op = _buscar_obra_op_por_id(op_id)

    dados = None
    erro_conexao = None
    try:
        dados = _buscar_op_por_id(op_id)
    except Exception as exc:  # noqa: BLE001
        erro_conexao = str(exc)

    setor_atual = None
    proximo = None
    anterior = None
    if rastreio:
        setor_atual = SetorProducao.objects.filter(codigo=rastreio.setor_atual).first()
        proximo = _proximo_setor(rastreio.setor_atual, rastreio.tem_vidro)
        anterior = _setor_anterior(rastreio.setor_atual, rastreio.tem_vidro)

    movimentacoes = (
        rastreio.movimentacoes.select_related('usuario_entrada', 'usuario_saida').all() if rastreio else []
    )

    # Dados exibidos no cabeçalho (prioriza o rastreio local; completa com o ERP)
    dados = dados or {}
    info = {
        'op_numero': (rastreio.op_numero if rastreio else '') or dados.get('NumeroDocumento') or str(op_id),
        'obra': (rastreio.obra if rastreio else '') or dados.get('ProjetoObra') or '—',
        'produto': (rastreio.produto if rastreio else '') or dados.get('Produto') or '—',
        'variante': (rastreio.variante if rastreio else '') or dados.get('Variante') or '—',
    }
    obra_op_info = None
    if obra_op:
        obra_op_info = {
            'item': obra_op.itens_texto,
            'codigo': obra_op.codigo_esquadria,
            'cliente': obra_op.cliente,
            'person_autovolume': obra_op.person_autovolume,
            'obra': obra_op.obra_nome or obra_op.obra.codigo,
            'qtd': obra_op.quantidade,
            'largura': obra_op.largura,
            'altura': obra_op.altura,
            'peso': obra_op.peso,
            'area': obra_op.area,
            'localizacao': obra_op.localizacao or obra_op.vidro_localizacao,
            'tipologia': obra_op.tipologia,
            'sistema': obra_op.sistema,
            'linha': obra_op.linha,
            'fabricante': obra_op.fabricante,
            'data_op': obra_op.data_op,
        }

    context = {
        'op_id': op_id,
        'rastreio': rastreio,
        'dados': dados,
        'info': info,
        'obra_op': obra_op_info,
        'erro_conexao': erro_conexao,
        'setores': _setores_ativos(),
        'fluxo': _montar_fluxo(rastreio),
        'setor_atual': setor_atual,
        'proximo': proximo,
        'anterior': anterior,
        'movimentacoes': movimentacoes,
        'precisa_decidir_vidro': bool(
            rastreio
            and rastreio.setor_atual == 'mesa'
            and rastreio.tem_vidro is None
        ),
        # Estado do fluxo Mesa para o template
        'mesa_selecionada': request.POST.get('mesa', '').strip() or 
                           (movimentacoes.filter(setor='mesa', mesa__isnull=False).order_by('-data_entrada').first().mesa 
                            if movimentacoes.filter(setor='mesa', mesa__isnull=False).exists() else ''),
        'vidro_selecionado': request.POST.get('vidro', '').strip(),
    }
    return render(request, 'core/industria/rastreio_op.html', context)


@login_required(login_url='login')
@requer_rotina('rastreio_producao')
def registrar_movimentacao(request, op_id):
    """Registra a passagem da OP por um setor (iniciar, saída, avançar, retroceder).

    Lógica de DUPLO BIP:
    - iniciar: cria o rastreio (1º bip no Estoque)
    - saída: operador bipa para finalizar e liberar o setor (2º bip)
    - avançar: próximo setor bipa para receber (1º bip no próximo setor)
    - retroceder: volta para setor anterior (correção)
    """
    if request.method != 'POST':
        return redirect('rastreio_op', op_id=op_id)

    if not _garantir_setores():
        messages.error(request, MSG_MIGRATION)
        return redirect('rastreio_op', op_id=op_id)

    acao = request.POST.get('acao', '').strip()
    # Observação de saída/B.O. — apenas quando o operário finaliza o trabalho
    observacao_saida = request.POST.get('observacao', '').strip()
    # Quantidade produzida no setor (informada pelo operário no 2º bip)
    quantidade_produzida = request.POST.get('quantidade_produzida', '').strip()
    
    # Converte quantidade para int se fornecida
    qtd_produzida = None
    if quantidade_produzida:
        try:
            qtd_produzida = int(quantidade_produzida)
            if qtd_produzida < 0:
                raise ValueError
        except ValueError:
            messages.error(request, 'Quantidade produzida inválida.')
            return redirect('rastreio_op', op_id=op_id)

    rastreio = RastreioOP.objects.filter(op_id=op_id).first()

    # --- Iniciar rastreio (primeiro scan, no Estoque) ---
    if acao == 'iniciar':
        if rastreio:
            messages.info(request, 'Esta OP já possui rastreio iniciado.')
            return redirect('rastreio_op', op_id=op_id)

        setores = _setores_ativos()
        if not setores:
            messages.error(request, 'Nenhum setor de produção configurado.')
            return redirect('rastreio_op', op_id=op_id)
        primeiro = setores[0]

        # Busca dados da ObraOP
        obra_op = _buscar_obra_op_por_id(op_id)
        if obra_op:
            dados = {
                'NumeroDocumento': obra_op.codigo_esquadria,
                'ProjetoObra': obra_op.obra.codigo if obra_op.obra else '',
                'Produto': obra_op.tipologia or '',
                'Variante': obra_op.codigo_esquadria or '',
            }
        else:
            dados = None
            try:
                dados = _buscar_op_por_id(op_id)
            except Exception:  # noqa: BLE001
                dados = None
        dados = dados or {}

        # Busca quantidade total da OP na ObraOP
        quantidade_total = None
        if obra_op:
            quantidade_total = obra_op.quantidade

        with transaction.atomic():
            rastreio = RastreioOP.objects.create(
                op_id=op_id,
                op_numero=dados.get('NumeroDocumento') or '',
                obra=dados.get('ProjetoObra') or '',
                produto=dados.get('Produto') or '',
                variante=dados.get('Variante') or '',
                setor_atual=primeiro.codigo,
                status='EM_PRODUCAO',
                aguardando_saida=False,
                quantidade_total=quantidade_total,
            )
            MovimentacaoOP.objects.create(
                rastreio=rastreio,
                setor=primeiro.codigo,
                setor_nome=primeiro.nome,
                usuario_entrada=request.user,
                observacao_entrada='Início do rastreio',
                data_entrada=timezone.now(),
            )

        logger.info(
            'Rastreio iniciado (manual) — OP %s pelo usuário %s no setor %s',
            op_id, request.user.username, primeiro.nome,
        )
        messages.success(request, f'Rastreio iniciado em {primeiro.nome} (1º bip).')
        return redirect('rastreio_op', op_id=op_id)

    if not rastreio:
        messages.error(request, 'Rastreio não encontrado. Inicie o rastreio primeiro.')
        return redirect('rastreio_op', op_id=op_id)

    # Pega parâmetros extras do POST
    mesa = request.POST.get('mesa', '').strip()
    vidro = request.POST.get('vidro', '').strip()

    # --- Fluxo especial Mesa: 2º bip pede mesa (1-7) e depois vidro ---
    if rastreio.setor_atual == 'mesa' and not rastreio.aguardando_saida:
        if acao == 'saida':
            # Passo 1: pedir número da mesa
            if not mesa:
                messages.warning(request, 'Informe o número da mesa (1 a 7) para liberar a OP.')
                return redirect('rastreio_op', op_id=op_id)
            
            # Validar mesa (1-7)
            try:
                mesa_num = int(mesa)
                if mesa_num < 1 or mesa_num > 7:
                    messages.error(request, 'Número da mesa inválido. Informe um número de 1 a 7.')
                    return redirect('rastreio_op', op_id=op_id)
            except (ValueError, TypeError):
                messages.error(request, 'Número da mesa inválido. Informe um número de 1 a 7.')
                return redirect('rastreio_op', op_id=op_id)
            
            # Passo 2: pedir vidro
            if vidro not in ('sim', 'nao'):
                messages.warning(request, 'Informe se a OP tem vidro (Sim/Não).')
                return redirect('rastreio_op', op_id=op_id)
            
            # Passo 3: ambos fornecidos — salvar mesa, salvar vidro, liberar
            rastreio.tem_vidro = (vidro == 'sim')
            
            with transaction.atomic():
                MovimentacaoOP.objects.filter(
                    rastreio=rastreio,
                    setor='mesa',
                    data_saida__isnull=True,
                ).update(
                    mesa=mesa_num,
                    data_saida=timezone.now(),
                    usuario_saida=request.user,
                    observacao_saida=observacao_saida,
                    quantidade_produzida=qtd_produzida if qtd_produzida else None,
                )
                
                rastreio.tem_vidro = (vidro == 'sim')
                rastreio.aguardando_saida = True
                rastreio.save(update_fields=['tem_vidro', 'aguardando_saida'])
            
            logger.info(
                'OP %s liberada do setor Mesa (2º bip manual) — Mesa %s, Vidro: %s — usuário %s',
                op_id, mesa_num, 'SIM' if rastreio.tem_vidro else 'NÃO', request.user.username,
            )
            
            proximo = _proximo_setor('mesa', rastreio.tem_vidro)
            proximo_nome = proximo.nome if proximo else 'Finalizado'
            
            messages.success(
                request,
                f'OP liberada da Mesa {mesa_num} (2º bip). Vidro: {"Sim" if rastreio.tem_vidro else "Não"} → Próximo: {proximo_nome}'
            )
            return redirect('rastreio_op', op_id=op_id)

    # --- Decisão de vidro (na Mesa) - compatibilidade com fluxo antigo ---
    if acao in ('vidro_sim', 'vidro_nao'):
        rastreio.tem_vidro = (acao == 'vidro_sim')
        rastreio.save(update_fields=['tem_vidro'])
        logger.info(
            'Decisão de vidro (manual) — OP %s: %s (usuário %s)',
            op_id, 'SIM' if rastreio.tem_vidro else 'NÃO', request.user.username,
        )

    # --- Saída do setor (2º bip) - outros setores ---
    if acao == 'saida':
        if rastreio.aguardando_saida:
            messages.warning(request, 'A OP já foi liberada deste setor.')
            return redirect('rastreio_op', op_id=op_id)

        with transaction.atomic():
            MovimentacaoOP.objects.filter(
                rastreio=rastreio,
                setor=rastreio.setor_atual,
                data_saida__isnull=True,
            ).update(
                data_saida=timezone.now(),
                quantidade_produzida=qtd_produzida,
            )

            rastreio.aguardando_saida = True
            rastreio.save(update_fields=['aguardando_saida'])

        logger.info(
            'OP %s liberada do setor %s (2º bip) — usuário %s, qtd: %s',
            op_id, rastreio.setor_atual_nome, request.user.username,
            qtd_produzida if qtd_produzida else 'N/A',
        )
        if qtd_produzida is not None:
            messages.success(
                request,
                f'OP liberada do setor {rastreio.setor_atual_nome} (2º bip). '
                f'Produzidas: {qtd_produzida} de {rastreio.quantidade_total or "?"} peças.',
            )
        else:
            messages.success(request, f'OP liberada do setor {rastreio.setor_atual_nome} (2º bip).')
        return redirect('rastreio_op', op_id=op_id)

    # --- Retroceder (correção) ---
    if acao == 'retroceder':
        anterior = _setor_anterior(rastreio.setor_atual, rastreio.tem_vidro)
        if not anterior:
            messages.warning(request, 'Não há setor anterior no fluxo.')
            return redirect('rastreio_op', op_id=op_id)

        # Se volta para Mesa, preserva a mesa da passagem anterior
        mesa_anterior = None
        if anterior.codigo == 'mesa':
            mov_mesa = MovimentacaoOP.objects.filter(
                rastreio=rastreio, setor='mesa', mesa__isnull=False
            ).order_by('-data_entrada').first()
            if mov_mesa:
                mesa_anterior = mov_mesa.mesa

        with transaction.atomic():
            rastreio.setor_atual = anterior.codigo
            rastreio.status = 'EM_PRODUCAO'
            rastreio.aguardando_saida = False
            rastreio.save(update_fields=['setor_atual', 'status', 'aguardando_saida'])
            MovimentacaoOP.objects.create(
                rastreio=rastreio,
                setor=anterior.codigo,
                setor_nome=anterior.nome,
                usuario_entrada=request.user,
                observacao_entrada='Retorno (correção)',
                data_entrada=timezone.now(),
                mesa=mesa_anterior,
            )

        logger.info(
            'OP %s retornou para %s (usuário %s)',
            op_id, anterior.nome, request.user.username,
        )
        messages.success(request, f'OP retornada para {anterior.nome}.')
        return redirect('rastreio_op', op_id=op_id)

    # --- Avançar (1º bip no próximo setor) ---
    if (
        rastreio.setor_atual == 'mesa'
        and rastreio.tem_vidro is None
        and acao == 'avancar'
    ):
        messages.warning(
            request,
            'Informe se a OP tem vidro antes de avançar da Mesa.',
        )
        return redirect('rastreio_op', op_id=op_id)

    # Verifica se o setor atual já bipou a saída
    if not rastreio.aguardando_saida:
        messages.warning(
            request,
            f'A OP ainda está em {rastreio.setor_atual_nome}. '
            f'Bipe a saída antes de avançar.',
        )
        return redirect('rastreio_op', op_id=op_id)

    proximo = _proximo_setor(rastreio.setor_atual, rastreio.tem_vidro)
    if not proximo:
        with transaction.atomic():
            rastreio.status = 'CONCLUIDA'
            rastreio.save(update_fields=['status'])
        messages.success(request, 'OP concluída — chegou ao fim do fluxo.')
        return redirect('rastreio_op', op_id=op_id)

    with transaction.atomic():
        rastreio.setor_atual = proximo.codigo
        rastreio.status = 'EM_PRODUCAO'
        rastreio.aguardando_saida = False
        rastreio.save(update_fields=['setor_atual', 'status', 'aguardando_saida'])

        # Se avança para Mesa, preserva a mesa da passagem anterior
        mesa_anterior = None
        if proximo.codigo == 'mesa':
            mov_mesa = MovimentacaoOP.objects.filter(
                rastreio=rastreio, setor='mesa', mesa__isnull=False
            ).order_by('-data_entrada').first()
            if mov_mesa:
                mesa_anterior = mov_mesa.mesa

        MovimentacaoOP.objects.create(
            rastreio=rastreio,
            setor=proximo.codigo,
            setor_nome=proximo.nome,
            usuario_entrada=request.user,
            observacao_entrada='Recebimento no setor',
            data_entrada=timezone.now(),
            mesa=mesa_anterior,
        )

    logger.info(
        'OP %s recebida no setor %s (1º bip) — usuário %s',
        op_id, proximo.nome, request.user.username,
    )
    messages.success(request, f'OP recebida no setor {proximo.nome} (1º bip).')
    return redirect('rastreio_op', op_id=op_id)

def _explicar_codigo_nao_encontrado(codigo):
    """Explica por que o codigo nao achou a OP — sem culpar o codigo.

    Caso importante: a OP pode estar no RASTREIO mas ter o cadastro removido.
    RastreioOP.op_id e um inteiro solto (nao e ForeignKey), entao excluir a
    ObraOP nao apaga o rastreio: sobra um rastreio orfao. O operador ve a OP
    listada no rastreio e recebe "codigo nao reconhecido" — confuso, porque a
    OP existe na tela.

    Aqui a mensagem diz o que realmente aconteceu.
    """
    import re

    from core.models import RastreioOP

    codigo = (codigo or '').strip()
    if not codigo:
        return 'Código não reconhecido.'

    # Tenta achar um rastreio cujo codigo case com o que foi lido
    alvo = None
    m = re.match(r'^(.+?)[^A-Za-z0-9_]+([A-Za-z]\d+)$', codigo)
    if m:
        obra_cod, doc = m.group(1).strip(), m.group(2).strip()
        alvo = (
            RastreioOP.objects.filter(obra__iexact=obra_cod,
                                      op_numero__iexact=doc).first()
            or RastreioOP.objects.filter(op_numero__iexact=doc).first()
        )
    if not alvo and re.match(r'^[A-Za-z]+\d+$', codigo):
        alvo = RastreioOP.objects.filter(op_numero__iexact=codigo).first()
    if not alvo and codigo.isdigit():
        alvo = RastreioOP.objects.filter(op_id=int(codigo)).first()

    if alvo:
        return (
            f'A OP {alvo.op_numero} (obra {alvo.obra}) está no rastreio, no '
            f'setor de {alvo.setor_atual_nome}, mas o cadastro dela foi '
            f'removido da Ordem de Produção. Por isso o código não encontra a '
            f'OP. Peça ao responsável para reimportar a OP.'
        )

    return f'Código não reconhecido: "{codigo}".'


def _achar_por_obra_e_doc(obra_cod, doc):
    """Procura a OP casando obra + documento, com tolerancia de caixa.

    O documento do Alumisoft nem sempre é 'J01': as listas de caixilhos usam
    rótulos como 'P32_PROD', 'VF4 BD', 'BD P32'. O lookup é exato (sem LIKE)
    e só precisa casar o documento inteiro — quem decide a divisória entre obra
    e documento é quem chamou.
    """
    from core.models import ObraOP

    doc = (doc or '').strip()
    if not doc:
        return None
    return (
        ObraOP.objects.filter(
            obra__codigo=obra_cod, codigo_esquadria__iexact=doc
        ).first()
        or ObraOP.objects.filter(
            obra__codigo__iexact=obra_cod, codigo_esquadria__iexact=doc
        ).first()
    )


def _achar_por_documento(doc):
    """Procura a OP só pelo documento (etiquetas antigas sem a obra).

    Desempata por obra quando o mesmo documento existe em mais de uma obra.
    """
    from core.models import ObraOP

    doc = (doc or '').strip()
    if not doc:
        return None
    return ObraOP.objects.filter(codigo_esquadria__iexact=doc).first()


def _qr_svg_etiqueta(conteudo):
    """QR Code em SVG (tamanho controlado pelo CSS) para a etiqueta da mesa.

    O conteúdo é EXATAMENTE o mesmo do QR da folha da OP (JSON com id/op/obra/
    esquadria), então o leitor já existente continua funcionando — e a rotina
    de romaneio da Expedição vai poder usar o mesmo código.
    """
    import re
    import qrcode
    import qrcode.image.svg

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=1,
    )
    qr.add_data(str(conteudo))
    qr.make(fit=True)
    svg = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage).to_string().decode('utf-8')
    svg = re.sub(r'width="[^"]*"\s*', '', svg, count=1)
    svg = re.sub(r'height="[^"]*"\s*', '', svg, count=1)
    return svg.replace('<svg ', '<svg preserveAspectRatio="xMidYMid meet" ', 1)


def _extrair_op_id_do_qr(codigo):
    """Extrai o pk da ObraOP a partir do que o leitor enviou.

    Formatos aceitos, na ordem em que são tentados:
      1. JSON do QR Code      — {"id": 21, "op": "44-J01", ...}
      2. OBRA + separador + DOCUMENTO — "26-0053-02_PROD-J01"
      3. J01                  — só o documento (etiquetas antigas)
      4. 21                   — só o ID numérico (etiquetas antigas)

    TOLERÂNCIA DE SEPARADOR (importante):
    O leitor laser emula teclado, então o caractere separador depende do layout
    do teclado dele. Na prática o '|' chega como '}' (visto em produção:
    '?codigo=26-0053-02_PROD%7DJ01'). Por isso o parser aceita QUALQUER
    separador não-alfanumérico e também o caso sem separador nenhum — assim a
    etiqueta continua sendo lida mesmo que o leitor troque o caractere.
    """
    import json
    import re

    from core.models import ObraOP

    codigo = (codigo or '').strip()
    if not codigo:
        return None

    # --- 1. JSON do QR Code ---
    try:
        dados = json.loads(codigo)
        if isinstance(dados, dict):
            if 'id' in dados:
                try:
                    return int(dados['id'])
                except (TypeError, ValueError):
                    pass
            # 'op' vem como '44-J01' (pk-documento): o pk é o número ANTES do
            # hífen. Pegar todos os dígitos daria '4401' e apontaria errado.
            m = re.match(r'^(\d+)', str(dados.get('op') or ''))
            if m:
                return int(m.group(1))
    except (json.JSONDecodeError, ValueError, TypeError):
        pass

    # --- 2. OBRA + separador + DOCUMENTO ---
    # O documento não é sempre 'J01': as listas de caixilhos usam rótulos como
    # 'P32_PROD', 'VF4 BD', 'BD P32'. Por isso a divisória é definida por um
    # padrão de OBRA (NN-NNNN-NN...) e o resto vira o documento.
    #
    # Normalização de layout de teclado do leitor: alguns leitores enviam
    # caracteres diferentes do que está no banco (ex.: ';' em vez de '/').
    def _normalizar_doc(doc: str) -> str:
        """Normaliza diferenças comuns de layout de teclado no documento."""
        # Ponto e vírgula -> barra (comum em leitores US/BR)
        return doc.replace(';', '/')

    # 2a. Padrão explícito de obra (NN-NNNN-NN[ _]XXX) seguido de separador
    #       Aceita QUALQUER separador não-alfanumérico (|, }, /, -, etc.)
    #       Ex.: '25-2816-05 PROD|VF5', '25-2816-05_PROD-VF5', '25-3663-011_PROD}J01'
    #       O sufixo da obra pode ter espaços (ex.: 'FACHADA DE CANTO')
    m = re.match(r'^(\d{2}-\d{4}-\d{2}[ _][A-Za-z0-9_ ]+)[^A-Za-z0-9_]+(.+)$', codigo)
    if m:
        obra_op = _achar_por_obra_e_doc(m.group(1).strip(), _normalizar_doc(m.group(2).strip()))
        if obra_op:
            return obra_op.pk

    # 2b. Fallback: separador genérico (para códigos que não casam o padrão de obra)
    #       Tenta dividir no último separador não-alfanumérico para evitar
    #       cortar nos hífens internos do código da obra.
    m = re.match(r'^(.+)[^A-Za-z0-9_]+(.+)$', codigo)
    if m:
        # Pega a divisão mais à direita (último separador)
        separadores = list(re.finditer(r'[^A-Za-z0-9_]+', codigo))
        if separadores:
            match = separadores[-1]
            ultima_pos = match.start()
            if ultima_pos > 0:
                obra_tentativa = codigo[:ultima_pos].strip()
                doc_tentativa = _normalizar_doc(codigo[ultima_pos + len(match.group(0)):].strip())
                obra_op = _achar_por_obra_e_doc(obra_tentativa, doc_tentativa)
                if obra_op:
                    return obra_op.pk

    # 2c. Sem separador óbvio: tenta cada ponto de corte do fim para o começo.
    for i in range(len(codigo) - 2, 0, -1):
        prefixo, sufixo = codigo[:i], codigo[i:]
        # Remove separadores não-alfanuméricos nas bordas (hífens, pipes, etc.)
        prefixo = prefixo.strip().rstrip('-|/} ')
        sufixo = sufixo.strip().lstrip('-|/} ')
        obra_op = _achar_por_obra_e_doc(prefixo, _normalizar_doc(sufixo))
        if obra_op:
            return obra_op.pk

    # --- 3. Só o documento (ex.: J01, P32_PROD, VF4 BD) ---
    obra_op = _achar_por_documento(_normalizar_doc(codigo))
    if obra_op:
        return obra_op.pk

    # --- 4. Só o ID numérico ---
    if codigo.isdigit():
        return int(codigo)

    return None


def _buscar_obra_op_por_id(obra_op_id):
    """Busca uma ObraOP pelo ID."""
    from core.models import ObraOP
    return ObraOP.objects.filter(pk=obra_op_id).first()


@login_required(login_url='login')
@requer_rotina('producao')
def producao(request):
    """Tela de Produção — o operador de chão de fábrica só faz uma coisa:

    Bipa (ou digita) o código da OP. O sistema decide sozinho se é a entrada
    no setor ou a liberação para o próximo — ciclo de duplo bip, sem digitar
    quantidade (a quantidade não é coletada nesta tela).

    O foco nunca sai do campo de leitura: o leitor de código de barras digita
    como teclado e manda Enter sozinho, então o ciclo inteiro é feito sem mouse.
    """
    # Inicializa variáveis para evitar UnboundLocalError
    codigo = ''
    vidro = ''
    setor_param = ''
    erro = None
    resultado = None
    precisa_vidro = False
    precisa_mesa = False
    precisa_quantidade_etiqueta = False
    precisa_observacao = False
    op_id_pendente = None

    if not _garantir_setores():
        messages.error(request, MSG_MIGRATION)

    # ---------------------------------------------------------------
    # POST — 2º bip: finaliza o trabalho informando a quantidade produzida
    # ---------------------------------------------------------------
    if request.method == 'POST':
        return _producao_finalizar(request)

    # ---------------------------------------------------------------
    # GET — leitura do código (1º bip de entrada / troca de setor)
    # ---------------------------------------------------------------
    codigo = request.GET.get('codigo', '').strip()
    vidro = request.GET.get('vidro', '').strip()
    mesa = request.GET.get('mesa', '').strip()
    setor_param = request.GET.get('setor', '').strip()
    # Separação: observação opcional no 2º bip (ex.: OP saindo com perfil faltante)
    observacao = request.GET.get('obs', '').strip()[:255]
    obs_ok = request.GET.get('obs_ok') == '1'
    precisa_mesa = False

    if codigo:
        op_id = _extrair_op_id_do_qr(codigo)
        if not op_id:
            erro = _explicar_codigo_nao_encontrado(codigo)
        elif not _pode_registrar(request.user):
            erro = (
                'Seu usuário não está liberado para registrar produção. '
                'Peça ao administrador para vincular um setor ao seu perfil.'
            )
        else:
            setor_usuario = _setor_do_usuario(request.user, setor_param)
            if not setor_usuario:
                erro = 'Sem setor vinculado ao seu perfil.'
            else:
                obra_op = _buscar_obra_op_por_id(op_id)
                if not obra_op:
                    erro = 'OP não encontrada.'
                else:
                    pedir_qtd = (setor_usuario.codigo == 'mesa')
                    erro, resultado, precisa_mesa, precisa_vidro = _registrar_por_setor(
                        request, op_id, setor_usuario, vidro,
                        pedir_quantidade=pedir_qtd,
                        mesa=mesa if mesa else None,
                        pedir_observacao=True,
                        observacao_saida=observacao,
                        obs_confirmada=obs_ok,
                    )
                    if resultado and resultado.get('precisa_quantidade_etiqueta'):
                        precisa_quantidade_etiqueta = True
                    if resultado and resultado.get('precisa_observacao'):
                        precisa_observacao = True
                    if precisa_vidro or precisa_mesa or precisa_quantidade_etiqueta or precisa_observacao:
                        op_id_pendente = op_id

    # Tempo até a tela voltar sozinha ao estado neutro. Sete operadores usam o
    # MESMO login neste PC: se o resultado do colega fica na tela, o próximo
    # acha que a OP é dele. Só conta nos estados FINAIS (nunca durante as
    # perguntas de mesa/vidro/quantidade).
    reset_segundos = 0
    if not (precisa_mesa or precisa_vidro or precisa_quantidade_etiqueta or precisa_observacao):
        if resultado and resultado.get('bip') in ('entrada', 'saida'):
            reset_segundos = 22 if resultado.get('bip') == 'entrada' else 14
        elif erro:
            reset_segundos = 14
        elif resultado and (resultado.get('liberada_com_sucesso') or resultado.get('vidro_definido')):
            reset_segundos = 14

    setor_atual = _setor_do_usuario(request.user, setor_param)
    context = {
        'codigo': codigo,
        'erro': erro,
        'resultado': resultado,
        'precisa_vidro': precisa_vidro,
        'precisa_mesa': precisa_mesa,
        'precisa_quantidade_etiqueta': precisa_quantidade_etiqueta,
        'precisa_observacao': precisa_observacao,
        'observacao': observacao,
        'mesa_definida': (resultado or {}).get('mesa_definida') or (mesa or ''),
        'tem_vidro_ctx': vidro in ('sim',),
        'op_id_pendente': op_id_pendente,
        'setor_param': setor_param,
        'setor_usuario': setor_atual,
        'pode_registrar': _pode_registrar(request.user),
        # Vários operadores no MESMO computador: cada leitura precisa dizer
        # quem registrou e quando, e a tela volta sozinha ao estado neutro.
        'registrado_por': (request.user.get_full_name() or request.user.username),
        'registrado_em': timezone.localtime(),
        'painel_mesas': _painel_mesas(),
        'mostrar_painel_mesas': bool(setor_atual and setor_atual.codigo == 'mesa'),
        'reset_segundos': reset_segundos,
        'url_limpa': reverse('producao') + (f'?setor={quote(setor_param)}' if setor_param else ''),
    }
    return render(request, 'core/industria/producao.html', context)
@login_required(login_url='login')
@requer_rotina('rastreio_producao')
def escanear(request):
    """Tela de escaneamento: o leitor digita o ID da OP e pressiona Enter.

    O registro é AUTOMÁTICO: o setor do usuário logado define a etapa.
    - Só gerência (ou superusuário) pode registrar.
    - O Estoque inicia o rastreio.
    - Cada setor só avança se for o próximo do fluxo.
    - Na Mesa, se ainda não decidiu sobre vidro, pergunta antes de avançar.
    """
    if not _garantir_setores():
        messages.error(request, MSG_MIGRATION)

    codigo = request.GET.get('codigo', '').strip()
    vidro = request.GET.get('vidro', '').strip()
    setor_param = request.GET.get('setor', '').strip()
    quantidade_produzida = request.GET.get('quantidade_produzida', '').strip()
    observacao = request.GET.get('observacao', '').strip()
    mesa = request.GET.get('mesa', '').strip()
    erro = None
    resultado = None
    precisa_vidro = False
    precisa_mesa = False
    op_id_pendente = None

    if codigo:
        # Tenta extrair o ID do JSON do QR Code
        op_id = _extrair_op_id_do_qr(codigo)
        if not op_id:
            erro = _explicar_codigo_nao_encontrado(codigo)
        elif not _pode_gerenciar(request.user):
            erro = (
                'Apenas usuários de nível Gerência podem registrar a '
                'movimentação da OP.'
            )
        else:
            setor_usuario = _setor_do_usuario(request.user, setor_param)
            if not setor_usuario:
                erro = (
                    'Seu usuário não está vinculado a um setor de produção. '
                    'Peça ao administrador para definir o setor no seu perfil.'
                )
            else:
                # Busca a ObraOP pelo ID do QR Code
                obra_op = _buscar_obra_op_por_id(op_id)
                if not obra_op:
                    erro = f'OP não encontrada para o ID {op_id}.'
                else:
                    # Converte quantidade para int se fornecida
                    qtd = None
                    if quantidade_produzida:
                        try:
                            qtd = int(quantidade_produzida)
                            if qtd < 0:
                                raise ValueError
                        except ValueError:
                            erro = 'Quantidade produzida inválida.'
                    if not erro:
                        erro, resultado, precisa_mesa, precisa_vidro = _registrar_por_setor(
                            request, op_id, setor_usuario, vidro,
                            observacao_saida=observacao,
                            quantidade_produzida=qtd,
                            mesa=mesa if mesa else None,
                        )
                    if precisa_vidro or precisa_mesa:
                        op_id_pendente = op_id

    context = {
            'codigo': codigo,
            'erro': erro,
            'resultado': resultado,
            'precisa_vidro': precisa_vidro,
            'precisa_mesa': precisa_mesa,
            'op_id_pendente': op_id_pendente,
            'setor_usuario': _setor_do_usuario(request.user, setor_param),
            'pode_gerenciar': _pode_gerenciar(request.user),
            'setores': _setores_ativos(),
            'setor_param': setor_param,
        }
    return render(request, 'core/industria/escanear.html', context)


def _producao_finalizar(request):
    """Finaliza o trabalho do setor (2º bip) a partir da tela de Produção.

    Diferente de , esta view NÃO manda o operador para
    a tela de rastreio (que é a visão do gestor) — ela volta para a própria
    tela de Produção, pronta para a próxima leitura.
    """
    setor_param = request.POST.get('setor', '').strip()
    op_id = request.POST.get('op_id', '').strip()
    quantidade = request.POST.get('quantidade_produzida', '').strip()
    observacao = request.POST.get('observacao', '').strip()

    context = {
        'codigo': '',
        "erro": None,
        "resultado": None,
        "precisa_vidro": False,
        "op_id_pendente": None,
        'setor_param': setor_param,
        'setor_usuario': _setor_do_usuario(request.user, setor_param),
        'pode_registrar': _pode_registrar(request.user),
    }

    if not _pode_registrar(request.user):
        context['erro'] = 'Seu usuário não está liberado para registrar produção.'
        return render(request, 'core/industria/producao.html', context)

    try:
        op_id_int = int(op_id)
    except (TypeError, ValueError):
        context['erro'] = 'OP inválida.'
        return render(request, 'core/industria/producao.html', context)

    rastreio = RastreioOP.objects.filter(op_id=op_id_int).first()
    if not rastreio:
        context['erro'] = 'Rastreio não encontrado. Bipe a OP novamente.'
        return render(request, 'core/industria/producao.html', context)

    if rastreio.aguardando_saida:
        context["erro"] = (
            f'A OP já foi liberada do setor de {rastreio.setor_atual_nome}. '
            f'Bipe a próxima peça.'
        )
        return render(request, 'core/industria/producao.html', context)

    # --- Setor MESA: fluxo unificado (salva mesa + vidro + quantidade) ---
    setor_usuario_final = context['setor_usuario']
    if rastreio.setor_atual == 'mesa' and setor_usuario_final and setor_usuario_final.codigo == 'mesa':
        mesa_post = request.POST.get('mesa', '').strip()
        vidro_post = request.POST.get('vidro', '').strip()
        qtd_mesa = None
        if quantidade:
            try:
                qtd_mesa = int(quantidade)
                if qtd_mesa < 0:
                    raise ValueError
            except ValueError:
                context['erro'] = 'Quantidade inválida. Informe apenas números.'
                context['resultado'] = {
                    'rastreio': rastreio, 'bip': 'entrada',
                    'setor': setor_usuario_final,
                }
                return render(request, 'core/industria/producao.html', context)

        erro_mesa, resultado_mesa, pm, pv = _registrar_por_setor(
            request, op_id_int, setor_usuario_final, vidro_post,
            observacao_saida=observacao,
            quantidade_produzida=qtd_mesa,
            pedir_quantidade=True,
            mesa=mesa_post if mesa_post else None,
        )
        if erro_mesa:
            context['erro'] = erro_mesa
            context['resultado'] = resultado_mesa
            return render(request, 'core/industria/producao.html', context)

        # Gera a página HTML das etiquetas (tamanho 104mm x 50,8mm) para
        # impressão via navegador — o operador escolhe a etiquetadora no
        # diálogo de impressão. Cada etiqueta sai numa página/quebra própria.
        # `voltar_url`: depois de imprimir, a tela da etiqueta fecha sozinha e
        # volta para a Produção, pronta para o próximo bip (preserva o setor
        # de quem está simulando como superusuário).
        from core.models import ObraOP
        obra_op_etq = ObraOP.objects.select_related('obra').filter(pk=op_id_int).first()
        if obra_op_etq:
            voltar = reverse('producao')
            if setor_param:
                voltar = f'{voltar}?setor={quote(setor_param)}'
            try:
                from core.views.ordem_producao import _conteudo_barcode
                qr_svg = _qr_svg_etiqueta(_conteudo_barcode(op_id_int))
            except Exception:
                qr_svg = ''
            return render(request, 'core/industria/etiqueta_caixilho.html', {
                'obra_op': obra_op_etq,
                'mesa': int(mesa_post) if mesa_post.isdigit() else 1,
                'qtd_etiquetas': qtd_mesa if qtd_mesa and qtd_mesa > 0 else 1,
                'voltar_url': voltar,
                'qr_svg': qr_svg,
                'qr_op_id': op_id_int,
            })

        context['resultado'] = resultado_mesa
        return render(request, 'core/industria/producao.html', context)

    # Quantidade produzida — OPCIONAL nesta tela (não é mais coletada).
    # O campo continua aceito para não quebrar chamadas antigas, e se vier
    # algum valor ele ainda é validado contra o total da OP.
    qtd = None
    if quantidade:
        try:
            qtd = int(quantidade)
            if qtd < 0:
                raise ValueError
        except ValueError:
            context['erro'] = 'Quantidade inválida. Informe apenas números.'
            context["resultado"] = {
                'rastreio': rastreio,
                'bip': 'entrada',
                'setor': context['setor_usuario'],
            }
            return render(request, 'core/industria/producao.html', context)

    # Nao deixa informar mais pecas do que a OP pede
    erro_qtd = _validar_quantidade(rastreio, qtd)
    if erro_qtd:
        context["erro"] = erro_qtd
        context["resultado"] = {
            'rastreio': rastreio,
            'bip': 'entrada',
            'setor': context['setor_usuario'],
        }
        return render(request, 'core/industria/producao.html', context)

    with transaction.atomic():
        MovimentacaoOP.objects.filter(
            rastreio=rastreio,
            setor=rastreio.setor_atual,
            data_saida__isnull=True,
        ).update(
            data_saida=timezone.now(),
            usuario_saida=request.user,
            observacao_saida=observacao,
            quantidade_produzida=qtd,
        )
        rastreio.aguardando_saida = True
        rastreio.save(update_fields=["aguardando_saida"])

    logger.info(
        'Produção: OP %s liberada do setor %s — usuário %s, qtd %s',
        op_id_int, rastreio.setor_atual_nome, request.user.username, qtd,
    )

    context["resultado"] = {
        'rastreio': rastreio,
        'bip': 'saida',
        'setor': context['setor_usuario'],
        'quantidade_produzida': qtd,
    }
    return render(request, 'core/industria/producao.html', context)
