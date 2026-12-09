# -*- coding: utf-8 -*-
"""Versão do sistema — acompanha a última versão PUBLICADA (tag do git).

Ordem de resolução:
1. a MAIOR tag semver do repositório (ex.: ``v2.0.0``, ``v2.1.3``) — é o que
   você publica no GitHub quando cria uma tag/release;
2. o arquivo ``VERSION`` (usado quando o deploy não leva o .git);
3. ``2.0.0`` como base.

Não há número escrito no template: a sidebar sempre mostra o que estiver na tag
mais alta, então publicar uma versão nova no GitHub muda o rótulo no próximo
deploy. Use ``scripts/sync_versao.py`` para copiar a tag para o VERSION antes de
subir, e o workflow ``.github/workflows/versao.yml`` mantém o VERSION em dia no
próprio repositório quando você publica a tag.
"""
import os
import re

from django import template
from django.conf import settings

register = template.Library()

BASE = '2.0.0'
_PADRAO = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)$')


def _tags_do_git(raiz):
    """Nomes de tag sem abrir subprocesso (refs/tags + packed-refs)."""
    nomes = []
    pasta = os.path.join(raiz, '.git', 'refs', 'tags')
    if os.path.isdir(pasta):
        nomes.extend(os.listdir(pasta))

    packed = os.path.join(raiz, '.git', 'packed-refs')
    if os.path.isfile(packed):
        try:
            with open(packed, encoding='utf-8', errors='ignore') as arquivo:
                for linha in arquivo:
                    if 'refs/tags/' in linha:
                        nomes.append(linha.split('refs/tags/', 1)[1].strip())
        except OSError:
            pass
    return nomes


def versao_atual():
    raiz = str(settings.BASE_DIR)

    versoes = []
    for nome in _tags_do_git(raiz):
        casou = _PADRAO.match((nome or '').strip())
        if casou:
            versoes.append(tuple(int(parte) for parte in casou.groups()))
    if versoes:
        return '.'.join(str(parte) for parte in max(versoes))

    try:
        with open(os.path.join(raiz, 'VERSION'), encoding='utf-8') as arquivo:
            conteudo = arquivo.read().strip()
        if conteudo:
            return conteudo
    except OSError:
        pass
    return BASE


@register.simple_tag
def versao_sistema():
    return versao_atual()
