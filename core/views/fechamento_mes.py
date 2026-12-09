"""Fechamento de mês — backup completo + limpeza da produção.

Regra combinada com a diretoria:
1. O operador (superusuário) clica em "FECHAR MÊS" na rotina de Ordem de Produção.
2. Informa a senha de fechamento.
3. O sistema GERA o backup do mês (Excel + JSON), grava na pasta local e, se a
   pasta de rede estiver disponível (X:\\SISTEMA CASANOVA), copia para lá.
4. SÓ DEPOIS DE CONFERIR O ARQUIVO ele apaga a produção do período.

O que é apagado: OPs lançadas ANTES do primeiro dia do mês seguinte, que NÃO
estejam mais em produção (rastreio concluído ou sem rastreio) — junto com seus
itens, componentes, vidros, rastreio e movimentações.

O que é mantido: OPs lançadas a partir do mês seguinte E as OPs que ainda estão
em produção desde o mês passado. Cadastros (obras, clientes, fornecedores,
produtos, usuários, permissões) nunca são tocados.
"""
import json
import os
import hmac
from datetime import date, datetime, timedelta
from decimal import Decimal

from decouple import config as env_config
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render

from core.models import (
    CustoOP, FechamentoMes, MovimentacaoOP, ObraOP, ObraOPComponente,
    ObraOPItem, ObraOPVidro, RastreioOP, RomaneioItem,
)

NOME_PASTA_REDE = 'SISTEMA CASANOVA'


# ---------------------------------------------------------------------------
# Configuração (settings / ambiente)
# ---------------------------------------------------------------------------
def _senha_fechamento():
    """Senha do fechamento — SEMPRE do ambiente (.env), nunca no codigo."""
    return (getattr(settings, 'FECHAR_MES_SENHA', '')
            or env_config('FECHAR_MES_SENHA', default='')
            or os.environ.get('FECHAR_MES_SENHA', ''))


def pasta_backup_local():
    """Pasta local onde o arquivo é SEMPRE gravado (fonte da verdade)."""
    destino = getattr(settings, 'BACKUP_MES_DIR', None)
    if not destino:
        destino = os.path.join(str(settings.BASE_DIR), 'backups_mensais')
    os.makedirs(destino, exist_ok=True)
    return destino


CONFIG_SMB_PADRAO = {
    'host': '10.12.50.2',          # SRV-AD01
    'share': 'Producao$',          # o X: dos PCs aponta para cá
    'pasta': 'SISTEMA CASANOVA',
    # credenciais vem do ambiente: BACKUP_SMB_USUARIO / BACKUP_SMB_SENHA
    'usuario': env_config('BACKUP_SMB_USUARIO', default='')
               or os.environ.get('BACKUP_SMB_USUARIO', ''),
    'senha': env_config('BACKUP_SMB_SENHA', default='')
             or os.environ.get('BACKUP_SMB_SENHA', ''),
    'rotulo': 'X:' + chr(92) + 'SISTEMA CASANOVA',
}


def _config_smb():
    """Config do compartilhamento (settings.BACKUP_SMB ou variáveis de ambiente)."""
    cfg = dict(CONFIG_SMB_PADRAO)
    cfg.update(getattr(settings, 'BACKUP_SMB', {}) or {})
    for chave, env in (('host', 'BACKUP_SMB_HOST'), ('share', 'BACKUP_SMB_SHARE'),
                       ('pasta', 'BACKUP_SMB_PASTA'), ('usuario', 'BACKUP_SMB_USUARIO'),
                       ('senha', 'BACKUP_SMB_SENHA')):
        if os.environ.get(env):
            cfg[chave] = os.environ[env]
    return cfg


def _caminho_unc(cfg=None):
    cfg = cfg or _config_smb()
    return r'\\%s\%s\%s' % (cfg['host'], cfg['share'], cfg['pasta'])


def _conectar_smb():
    """Abre sessão SMB. Retorna (smbclient, erro)."""
    try:
        import smbclient
    except ImportError:
        return None, ('biblioteca SMB não instalada no servidor '
                      '(pip install smbprotocol)')
    cfg = _config_smb()
    try:
        smbclient.ClientConfig(username=cfg['usuario'], password=cfg['senha'])
        return smbclient, ''
    except Exception as exc:
        return None, f'{type(exc).__name__}: {exc}'


def pasta_backup_rede():
    """(rótulo, disponível) do compartilhamento X:SISTEMA CASANOVA."""
    cfg = _config_smb()
    cliente, erro = _conectar_smb()
    if cliente is None:
        return cfg['rotulo'], False
    try:
        return cfg['rotulo'], bool(cliente.path.isdir(_caminho_unc(cfg)))
    except Exception:
        return cfg['rotulo'], False


def _enviar_para_rede(arquivos):
    """Copia os arquivos para o compartilhamento. Retorna (enviados, erro)."""
    cfg = _config_smb()
    cliente, erro = _conectar_smb()
    if cliente is None:
        return [], erro
    base = _caminho_unc(cfg)
    enviados = []
    try:
        if not cliente.path.isdir(base):
            cliente.makedirs(base)
        for local in arquivos:
            remoto = base + '\\' + os.path.basename(local)
            with open(local, 'rb') as f:
                dados = f.read()
            with cliente.open_file(remoto, mode='wb') as f:
                f.write(dados)
            if not cliente.path.isfile(remoto) or cliente.stat(remoto).st_size != len(dados):
                raise IOError('arquivo no destino com tamanho diferente')
            enviados.append(remoto)
        return enviados, ''
    except Exception as exc:
        return enviados, f'{type(exc).__name__}: {exc}'


# ---------------------------------------------------------------------------
# Seleção do que sai / do que fica
# ---------------------------------------------------------------------------
def _proximo_mes(d):
    return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)


def _mes_anterior(d):
    return date(d.year - 1, 12, 1) if d.month == 1 else date(d.year, d.month - 1, 1)


def _selecao(referencia=None):
    """Calcula o que será arquivado e apagado.

    `referencia` = mês que está sendo fechado (default: mês atual).
    """
    hoje = date.today()
    ref = referencia or hoje.replace(day=1)
    corte = _proximo_mes(ref)                      # 1º dia do mês seguinte
    inicio_periodo = ref.replace(day=1)
    fim_periodo = corte - timedelta(days=1)

    # OPs ainda em produção (rastreio não concluído) — ficam, mesmo antigas.
    em_producao_ids = set(
        RastreioOP.objects.exclude(status='CONCLUIDA').values_list('op_id', flat=True)
    )
    # OPs lançadas a partir do mês seguinte — ficam.
    novas_ids = set(
        ObraOP.objects.filter(data_lancamento__date__gte=corte).values_list('pk', flat=True)
    )

    todas_ids = set(ObraOP.objects.values_list('pk', flat=True))
    manter_ids = (em_producao_ids & todas_ids) | (novas_ids & todas_ids)
    apagar_ids = todas_ids - manter_ids

    ops_apagar = list(
        ObraOP.objects.filter(pk__in=apagar_ids)
        .select_related('obra')
        .order_by('-data_lancamento', '-pk')
    )
    ops_manter_producao = list(
        RastreioOP.objects.filter(op_id__in=em_producao_ids & todas_ids)
        .order_by('-op_id')[:15]
    )
    rastreios_apagar = RastreioOP.objects.filter(op_id__in=apagar_ids)
    qtd_concluidas = rastreios_apagar.filter(status='CONCLUIDA').count()
    qtd_com_rastreio = rastreios_apagar.count()
    movs_apagar = MovimentacaoOP.objects.filter(rastreio__op_id__in=apagar_ids)

    peso_arquivado = float(
        sum(float(op.peso or 0) for op in ObraOP.objects.filter(pk__in=apagar_ids))
    )

    return {
        'referencia': ref,
        'inicio_periodo': inicio_periodo,
        'fim_periodo': fim_periodo,
        'corte': corte,
        'apagar_ids': apagar_ids,
        'ops_apagar': ops_apagar,
        'ops_manter_producao': ops_manter_producao,
        'qtd_ops_apagar': len(apagar_ids),
        'qtd_ops_manter': len(manter_ids),
        'qtd_ops_manter_producao': len(em_producao_ids & todas_ids),
        'qtd_ops_manter_novas': len(novas_ids & todas_ids),
        'qtd_rastreios': rastreios_apagar.count(),
        'qtd_concluidas': qtd_concluidas,
        'qtd_sem_rastreio': len(apagar_ids) - qtd_com_rastreio,
        'qtd_movimentacoes': movs_apagar.count(),
        'peso_arquivado': peso_arquivado,
    }


# ---------------------------------------------------------------------------
# Exportação
# ---------------------------------------------------------------------------
def _campos(model):
    return [f for f in model._meta.concrete_fields]


def _valor(obj, field):
    v = getattr(obj, field.attname, None)
    if isinstance(v, datetime):
        return v.strftime('%d/%m/%Y %H:%M:%S')
    if isinstance(v, date):
        return v.strftime('%d/%m/%Y')
    if isinstance(v, Decimal):
        return float(v)
    return v


def _escrever_aba(ws, model, objetos, extra=None):
    """Escreve uma ABA genérica: nome dos campos + linhas."""
    campos = _campos(model)
    cabecalhos = [f.attname for f in campos]
    if extra:
        cabecalhos += [c[0] for c in extra]
    ws.append(cabecalhos)
    for obj in objetos:
        linha = [_valor(obj, f) for f in campos]
        if extra:
            for _, func in extra:
                try:
                    linha.append(func(obj))
                except Exception:
                    linha.append('')
        ws.append(linha)


def gerar_backup(sel, usuario):
    """Gera Excel + JSON com tudo o que vai sair. Retorna dict de caminhos."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    ids = sel['apagar_ids']
    ops = ObraOP.objects.filter(pk__in=ids).select_related('obra').order_by('pk')
    rastreios = RastreioOP.objects.filter(op_id__in=ids).order_by('op_id')
    movs = (MovimentacaoOP.objects.filter(rastreio__op_id__in=ids)
            .select_related('rastreio').order_by('rastreio__op_id', 'data_entrada'))
    itens = ObraOPItem.objects.filter(op_id__in=ids).order_by('op_id', 'posicao')
    comps = ObraOPComponente.objects.filter(op_id__in=ids).order_by('op_id', 'posicao')
    vidros = ObraOPVidro.objects.filter(op_id__in=ids).order_by('op_id', 'posicao')
    custos = CustoOP.objects.filter(obra_op_id__in=ids).order_by('obra_op_id')

    wb = Workbook()
    ws = wb.active
    ws.title = 'RESUMO'
    titulo = Font(bold=True, size=14, color='FFFFFF')
    fundo = PatternFill('solid', fgColor='0B3882')

    resumo = [
        ('FECHAMENTO DE MÊS — CASANOVA ESQUADRIAS', ''),
        ('Período fechado', f"{sel['inicio_periodo']:%d/%m/%Y} a {sel['fim_periodo']:%d/%m/%Y}"),
        ('Gerado em', datetime.now().strftime('%d/%m/%Y %H:%M:%S')),
        ('Gerado por', usuario.get_full_name() or usuario.username),
        ('OPs arquivadas', sel['qtd_ops_apagar']),
        ('OPs mantidas (mês seguinte)', sel['qtd_ops_manter_novas']),
        ('OPs mantidas (ainda em produção)', sel['qtd_ops_manter_producao']),
        ('Peso arquivado (kg)', round(sel['peso_arquivado'], 2)),
        ('Rastreios arquivados', sel['qtd_rastreios']),
        ('Movimentações arquivadas', sel['qtd_movimentacoes']),
        ('Itens', itens.count()),
        ('Componentes', comps.count()),
        ('Vidros', vidros.count()),
        ('Custos de OP', custos.count()),
    ]
    for linha in resumo:
        ws.append(list(linha))
    ws['A1'].font = titulo
    ws['A1'].fill = fundo
    ws.column_dimensions['A'].width = 38
    ws.column_dimensions['B'].width = 40

    def _cabecalho(aba):
        for cell in aba[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = fundo
            cell.alignment = Alignment(horizontal='center')

    def _largura(aba):
        for i, col in enumerate(aba.columns, start=1):
            maior = max((len(str(c.value)) if c.value is not None else 0) for c in col)
            aba.column_dimensions[get_column_letter(i)].width = min(max(maior + 2, 10), 48)

    # OPs com dados do rastreio
    ws_ops = wb.create_sheet('OPS')
    _escrever_aba(ws_ops, ObraOP, ops, extra=[
        ('rastreio_status', lambda o: (RastreioOP.objects.filter(op_id=o.pk)
                                       .values_list('status', flat=True).first() or '')),
        ('rastreio_setor', lambda o: (RastreioOP.objects.filter(op_id=o.pk)
                                      .values_list('setor_atual', flat=True).first() or '')),
    ])
    _cabecalho(ws_ops)

    abas = [
        ('ITENS', ObraOPItem, itens),
        ('COMPONENTES', ObraOPComponente, comps),
        ('VIDROS', ObraOPVidro, vidros),
        ('RASTREIO', RastreioOP, rastreios),
        ('MOVIMENTACOES', MovimentacaoOP, movs),
        ('CUSTOS', CustoOP, custos),
    ]
    for nome, model, objetos in abas:
        aba = wb.create_sheet(nome)
        _escrever_aba(aba, model, objetos)
        _cabecalho(aba)
        _largura(aba)
    _largura(ws_ops)

    pasta = pasta_backup_local()
    base = f"FECHAMENTO_{sel['inicio_periodo']:%Y-%m}"
    nome_xlsx = base + '.xlsx'
    nome_json = base + '.json'
    caminho_xlsx = os.path.join(pasta, nome_xlsx)
    caminho_json = os.path.join(pasta, nome_json)

    wb.save(caminho_xlsx)

    # JSON de fidelidade (para reimportar/depurar depois)
    dados = {
        'periodo_inicio': sel['inicio_periodo'].isoformat(),
        'periodo_fim': sel['fim_periodo'].isoformat(),
        'gerado_em': datetime.now().isoformat(timespec='seconds'),
        'gerado_por': usuario.username,
        'totais': {
            'ops': sel['qtd_ops_apagar'],
            'rastreios': sel['qtd_rastreios'],
            'movimentacoes': sel['qtd_movimentacoes'],
            'peso_kg': round(sel['peso_arquivado'], 2),
        },
        'ops': [],
    }
    for op in ops:
        dados['ops'].append({
            'id': op.pk,
            'obra': op.obra.codigo if op.obra else '',
            'cliente': op.cliente,
            'codigo_esquadria': op.codigo_esquadria,
            'tipologia': op.tipologia,
            'quantidade': op.quantidade,
            'largura': op.largura,
            'altura': op.altura,
            'peso': float(op.peso or 0),
            'data_lancamento': op.data_lancamento.isoformat() if op.data_lancamento else None,
            'itens': [
                {'codigo': i.codigo, 'tamanho': i.tamanho, 'quantidade': i.quantidade}
                for i in ObraOPItem.objects.filter(op_id=op.pk)
            ],
            'vidros': [
                {'descricao': v.descricao, 'largura': v.largura, 'altura': v.altura,
                 'quantidade': v.quantidade}
                for v in ObraOPVidro.objects.filter(op_id=op.pk)
            ],
            'movimentacoes': [
                {'setor': m.setor, 'entrada': m.data_entrada.isoformat() if m.data_entrada else None,
                 'saida': m.data_saida.isoformat() if m.data_saida else None,
                 'quantidade_produzida': m.quantidade_produzida, 'mesa': m.mesa}
                for m in MovimentacaoOP.objects.filter(rastreio__op_id=op.pk).order_by('data_entrada')
            ],
        })
    with open(caminho_json, 'w', encoding='utf-8') as f:
        json.dump(dados, f, ensure_ascii=False, indent=1, default=str)

    # Relatório em PDF do mês (para mostrar à diretoria) — vai junto no backup
    caminho_pdf, nome_pdf, erro_pdf = '', '', ''
    try:
        from core.views.relatorio_mes import gerar_pdf_mes
        caminho_pdf, nome_pdf = gerar_pdf_mes(sel['referencia'], usuario.get_full_name() or usuario.username)
    except Exception as exc:
        erro_pdf = f'{type(exc).__name__}: {exc}'

    # Copia para o compartilhamento (X:\SISTEMA CASANOVA) via SMB
    arquivos_backup = [caminho_xlsx, caminho_json] + ([caminho_pdf] if caminho_pdf else [])
    enviados, erro_rede = _enviar_para_rede(arquivos_backup)
    caminho_rede = enviados[0] if enviados else ''

    return {
        'nome': nome_xlsx,
        'local': caminho_xlsx,
        'json': caminho_json,
        'pdf': caminho_pdf,
        'pdf_nome': nome_pdf,
        'pdf_erro': erro_pdf,
        'rede': caminho_rede,
        'rede_pasta': _config_smb()['rotulo'],
        'rede_existe': bool(caminho_rede),
        'rede_erro': erro_rede,
        'tamanho': os.path.getsize(caminho_xlsx),
    }


def _conferir_arquivo(caminho):
    """O arquivo precisa existir, ter tamanho e abrir como Excel."""
    if not os.path.isfile(caminho) or os.path.getsize(caminho) < 5000:
        return False
    try:
        from openpyxl import load_workbook
        wb = load_workbook(caminho, read_only=True)
        abas = wb.sheetnames
        wb.close()
        return 'OPS' in abas
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------
def _mes_padrao():
    """Mês sugerido para fechamento.

    Normalmente o fechamento é feito no fim do mês ou nos primeiros dias do mês
    seguinte. Se hoje já é dia 1º/2º, o "mês atual" está vazio — sugerir ele
    faria o usuário fechar o mês errado. Então devolvemos o mês mais recente
    (até 6 atrás) que tenha OPs concluídas.
    """
    hoje = date.today().replace(day=1)
    ref = hoje
    for _ in range(6):
        ids_mes = ObraOP.objects.filter(
            data_lancamento__date__gte=ref,
            data_lancamento__date__lt=_proximo_mes(ref)).values_list('pk', flat=True)
        if RastreioOP.objects.filter(status='CONCLUIDA', op_id__in=ids_mes).exists():
            return ref
        ref = _mes_anterior(ref)
    return hoje


def _mes_referencia(valor):
    """'2026-11' -> date(2026, 11, 1). Inválido/vazio -> mês mais recente com produção."""
    hoje = date.today().replace(day=1)
    if not valor:
        return _mes_padrao()
    try:
        ano, mes = str(valor).split('-')[:2]
        ref = date(int(ano), int(mes), 1)
    except (ValueError, TypeError):
        return _mes_padrao()
    if ref > hoje:
        return hoje
    return ref


@login_required(login_url='login')
def fechar_mes(request):
    """Tela de fechamento: mostra o que vai sair, pede a senha e executa."""
    if not request.user.is_superuser:
        messages.error(request, 'Apenas o administrador pode fechar o mês.')
        return redirect('lista_ordem_producao')

    # Mês de referência: por padrão o mês atual, mas pode ser escolhido
    # (evita fechar o mês errado por um clique).
    ref_valor = request.POST.get('mes') or request.GET.get('mes') or ''
    referencia = _mes_referencia(ref_valor)
    sel = _selecao(referencia)
    senha_ok = None

    if request.method == 'POST':
        senha = (request.POST.get('senha') or '').strip()
        if not hmac.compare_digest(senha, _senha_fechamento()):
            messages.error(request, 'Senha incorreta. O mês NÃO foi fechado.')
            senha_ok = False
        else:
            try:
                backup = gerar_backup(sel, request.user)
            except Exception as exc:
                messages.error(request, f'Falha ao gerar o backup: {exc}. NADA foi apagado.')
                return redirect('fechar_mes')

            if not _conferir_arquivo(backup['local']):
                messages.error(
                    request,
                    'O backup foi gerado mas não pôde ser conferido. '
                    'NADA foi apagado — verifique a pasta de backup.',
                )
                return redirect('fechar_mes')

            # O backup TEM que estar na rede antes de apagar. Se o envio para
            # \\10.12.50.2\Producao$\SISTEMA CASANOVA falhar, nada é apagado.
            if not backup['rede']:
                messages.error(
                    request,
                    'O fechamento foi BLOQUEADO: o backup não pôde ser copiado para '
                    f"{backup['rede_pasta']} ({backup['rede_erro'] or 'sem acesso ao compartilhamento'}). "
                    f'NADA foi apagado. O arquivo está em {backup["local"]} — copie para a rede '
                    f'e clique em Fechar Mês de novo.',
                )
                return redirect('fechar_mes')

            ids = sel['apagar_ids']
            n_ops = len(ids)
            n_rastreios = sel['qtd_rastreios']
            n_movs = sel['qtd_movimentacoes']
            try:
                with transaction.atomic():
                    RomaneioItem.objects.filter(obra_op_id__in=ids).delete()
                    MovimentacaoOP.objects.filter(rastreio__op_id__in=ids).delete()
                    RastreioOP.objects.filter(op_id__in=ids).delete()
                    ObraOP.objects.filter(pk__in=ids).delete()

                registro = FechamentoMes.objects.create(
                    usuario=request.user,
                    periodo_inicio=sel['inicio_periodo'],
                    periodo_fim=sel['fim_periodo'],
                    arquivo_nome=backup['nome'],
                    arquivo_local=backup['local'],
                    arquivo_rede=backup['rede'],
                    ops_exportadas=n_ops,
                    ops_apagadas=n_ops,
                    rastreios_apagados=n_rastreios,
                    movimentacoes_apagadas=n_movs,
                    peso_kg=round(sel['peso_arquivado'], 2),
                    observacao=f"Arquivo JSON: {backup['json']}",
                )
                messages.success(
                    request,
                    f'Mês de {sel["referencia"]:%m/%Y} fechado: {n_ops} OPs arquivadas, '
                    f'{n_rastreios} rastreios e {n_movs} movimentações apagadas. '
                    f'Backup: {backup["nome"]}'
                    + (f' Copiado para {backup["rede"]}.' if backup['rede']
                       else f' ATENÇÃO: não foi possível copiar para {backup["rede_pasta"]} ({backup["rede_erro"]}). '
                            f'O arquivo está em {backup["local"]}.'),
                )
                return redirect('fechar_mes')
            except Exception as exc:
                messages.error(request, f'Erro ao limpar a produção: {exc}. Backup preservado em {backup["local"]}.')
                return redirect('fechar_mes')

    return render(request, 'core/industria/fechar_mes.html', {
        'sel': sel,
        'referencia': referencia,
        'mes_input': f"{referencia:%Y-%m}",
        'mes_atual': date.today().replace(day=1),
        'mes_em_andamento': referencia == date.today().replace(day=1),
        'fechamentos': FechamentoMes.objects.select_related('usuario')[:24],
        'pasta_local': pasta_backup_local(),
        'pasta_rede': pasta_backup_rede()[0],
        'rede_disponivel': pasta_backup_rede()[1],
        'rede_unc': _caminho_unc(),
        'senha_ok': senha_ok,
    })


@login_required(login_url='login')
def baixar_backup(request, pk):
    """Baixa o arquivo de um fechamento já feito."""
    if not request.user.is_superuser:
        raise Http404()
    registro = get_object_or_404(FechamentoMes, pk=pk)
    pasta = pasta_backup_local()
    caminho = os.path.join(pasta, os.path.basename(registro.arquivo_nome))
    if not os.path.isfile(caminho):
        messages.error(request, 'Arquivo não está mais na pasta de backup local.')
        return redirect('fechar_mes')
    return FileResponse(open(caminho, 'rb'), as_attachment=True,
                        filename=registro.arquivo_nome)
