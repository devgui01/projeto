#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Copia a versão publicada (tag mais alta) para o arquivo VERSION.

Rode antes de publicar/deployar:

    python scripts/sync_versao.py

Sem tag no repositório, mantém a base 2.0.0. O deploy envia o VERSION junto,
então a sidebar passa a mostrar a versão publicada sem edição manual.
"""
import os
import re
import subprocess
import sys

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = '2.0.0'
PADRAO = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)$')


def tags():
    try:
        saida = subprocess.run(['git', 'tag', '--list'], cwd=RAIZ,
                               capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [linha.strip() for linha in saida.splitlines() if linha.strip()]


def principal():
    versoes = []
    for nome in tags():
        casou = PADRAO.match(nome)
        if casou:
            versoes.append(tuple(int(p) for p in casou.groups()))

    versao = '.'.join(str(p) for p in max(versoes)) if versoes else BASE
    destino = os.path.join(RAIZ, 'VERSION')
    with open(destino, 'w', encoding='utf-8', newline='\n') as arquivo:
        arquivo.write(versao + '\n')

    print(f'VERSION = {versao}  (tags encontradas: {len(versoes)})')
    return versao


if __name__ == '__main__':
    sys.exit(0 if principal() else 1)
