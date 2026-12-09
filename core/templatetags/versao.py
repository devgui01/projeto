# -*- coding: utf-8 -*-
"""Versão do sistema — lida do arquivo VERSION na raiz do projeto.

Fonte única: para subir a versão, edite o arquivo VERSION (uma linha, ex.
``2.0.0``) e faça commit + tag ``v2.0.0``. Nada de número espalhado em template.
"""
import os

from django import template
from django.conf import settings

register = template.Library()

FALLBACK = '1.0.0'


@register.simple_tag
def versao_sistema():
    caminho = os.path.join(str(settings.BASE_DIR), 'VERSION')
    try:
        with open(caminho, encoding='utf-8') as arquivo:
            versao = arquivo.read().strip()
        return versao or FALLBACK
    except OSError:
        # deploy antigo sem o arquivo: não derruba a tela por causa disso
        return FALLBACK
