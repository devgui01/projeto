# -*- coding: utf-8 -*-
"""Versão do sistema — lida do arquivo VERSION na raiz do projeto.

Convenção: MAJOR.MINOR.COMMITS
- MAJOR sobe quando muda a geração do sistema (2 = rastreio/fechamento/apontamento)
- MINOR sobe em bloco de funcionalidades
- PATCH = número de commits do repositório (`git rev-list --count HEAD`), então o
  número nunca fica redondo e acompanha o histórico.

Para subir: edite o VERSION, faça commit e crie a tag com o mesmo número
(ex.: ``v2.0.204``). Nada de número espalhado em template.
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
