# -*- coding: utf-8 -*-
"""Chat global da fábrica.

Rotina aberta a TODOS os usuários logados (não usa requer_rotina): é o canal
para o Estoque avisar que faltou material, a Mesa avisar de um vidro quebrado
etc. Cada mensagem mostra o nome do usuário e o setor no momento do envio.
"""
import json
import re

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from core.models import ChatMensagem

LIMITE_INICIAL = 100
LIMITE_POLL = 200
TAMANHO_MAXIMO = 2000

# @usuario — usado para chamar atencao de alguem no chat.
MENCAO_RE = re.compile(r'@([A-Za-z0-9_.\-]{2,30})')


def setor_do_usuario(user):
    """Setor exibido ao lado do nome (Estoque, Corte, Comercial...)."""
    try:
        perfil = user.perfil
    except (ObjectDoesNotExist, AttributeError):
        return ''

    setor_producao = getattr(perfil, 'setor_producao', None)
    if setor_producao is not None:
        return setor_producao.nome
    return perfil.get_setor_display()


def foto_do_usuario(user):
    """URL da foto de perfil (ou '' se o usuario nao tiver)."""
    try:
        perfil = user.perfil
    except (ObjectDoesNotExist, AttributeError):
        return ''
    if perfil and perfil.foto:
        try:
            return perfil.foto.url
        except ValueError:
            return ''
    return ''


def _usuarios_por_username():
    from django.contrib.auth.models import User
    return {u.username.lower(): u for u in User.objects.filter(is_active=True)}


def _mencoes_do_texto(texto, mapa):
    """Nomes de usuario citados com @ que realmente existem."""
    encontrados = []
    for nome in MENCAO_RE.findall(texto or ''):
        chave = nome.lower()
        if chave in mapa and chave not in encontrados:
            encontrados.append(chave)
    return encontrados


def _serializar(mensagem, usuario_id, mapa_usuarios=None, meu_username=''):
    local = timezone.localtime(mensagem.criado_em)
    nome = mensagem.usuario.get_full_name().strip() or mensagem.usuario.username
    mapa = mapa_usuarios if mapa_usuarios is not None else _usuarios_por_username()
    mencoes = _mencoes_do_texto(mensagem.texto, mapa)
    meu = (meu_username or '').lower()
    return {
        'id': mensagem.id,
        'autor': nome,
        'username': mensagem.usuario.username,
        'foto': foto_do_usuario(mensagem.usuario),
        'setor': mensagem.setor or '—',
        'texto': mensagem.texto,
        'hora': local.strftime('%H:%M'),
        'data': local.strftime('%d/%m/%Y'),
        'meu': mensagem.usuario_id == usuario_id,
        'mencoes': mencoes,
        'me_mencionou': bool(meu) and meu in mencoes,
    }


@login_required
def chat(request):
    return render(request, 'core/chat.html', {
        'meu_setor': setor_do_usuario(request.user),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def chat_mensagens(request):
    """GET: lista mensagens (polling). POST: envia mensagem."""
    if request.method == 'POST':
        try:
            corpo = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({'erro': 'JSON inválido.'}, status=400)

        texto = (corpo.get('texto') or '').strip()
        if not texto:
            return JsonResponse({'erro': 'Mensagem vazia.'}, status=400)
        if len(texto) > TAMANHO_MAXIMO:
            return JsonResponse(
                {'erro': f'Mensagem muito longa (máximo {TAMANHO_MAXIMO} caracteres).'},
                status=400,
            )

        # Evita duplo clique/duplo envio em menos de 2 segundos.
        ultima = (
            ChatMensagem.objects.filter(usuario=request.user)
            .order_by('-criado_em')
            .first()
        )
        if ultima and (timezone.now() - ultima.criado_em).total_seconds() < 2 \
                and ultima.texto.strip() == texto:
            return JsonResponse({'ok': True, 'duplicada': True})

        mensagem = ChatMensagem.objects.create(
            usuario=request.user,
            setor=setor_do_usuario(request.user),
            texto=texto,
        )
        return JsonResponse({
            'ok': True,
            'mensagem': _serializar(mensagem, request.user.id,
                                    meu_username=request.user.username),
        })

    desde = request.GET.get('desde')
    qs = ChatMensagem.objects.select_related('usuario', 'usuario__perfil').order_by('criado_em', 'id')

    if desde:
        try:
            desde_id = int(desde)
        except (TypeError, ValueError):
            desde_id = 0
        mensagens = list(qs.filter(id__gt=desde_id)[:LIMITE_POLL])
    else:
        mensagens = list(qs.order_by('-criado_em', '-id')[:LIMITE_INICIAL])
        mensagens.reverse()

    mapa = _usuarios_por_username()
    return JsonResponse({
        'mensagens': [
            _serializar(m, request.user.id, mapa, request.user.username)
            for m in mensagens
        ],
    })
