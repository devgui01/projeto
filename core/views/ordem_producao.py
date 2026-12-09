"""Rotina de Ordem de Produção (OP).

A grid lista as OPs/Tipologias **importadas** do Excel do Alumisoft e,
quando há filtro e o ERP Faktory está configurado, também as OPs vindas do
ERP. Clicar duas vezes em uma OP abre o detalhe com perfis, componentes e
vidros.

Regras de paginação
-------------------
As duas origens (ERP e local) são combinadas em memória antes de paginar,
porque o ERP responde em SQL Server e o local em Django — paginar cada uma
isoladamente produziria páginas com quantidade errada de itens.
"""
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import connections, models
from django.http import HttpResponse
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from core.importacao_op import ErroImportacaoOP, importar_ops
from core.models import ObraOP, RastreioOP
from core.views.permissao import requer_rotina

logger = logging.getLogger(__name__)

ITENS_POR_PAGINA = 12

# Teto de linhas trazidas do ERP numa consulta. Uma busca livre (ex.: "RAFAEL")
# casa com centenas de OPs no Faktory; sem teto, tudo iria para a memória.
LIMITE_ERP = 200

# ---------------------------------------------------------------------------
# Mapeamentos do ERP Faktory
# ---------------------------------------------------------------------------
TIPOS_OP = {
    0: 'Fabricado',
    1: 'Revenda',
    2: 'Beneficiamento',
    3: 'Industrialização',
}

STATUS_ELABORACAO = {
    0: 'Em Edição',
    1: 'Finalizada',
    2: 'Cancelada',
}

STATUS_ATENDIMENTO = {
    0: 'Aberto',
    1: 'Atendido Parcialmente',
    2: 'Totalmente Atendido',
}

FROM_JOINS = """
    FROM dbo.ORDEMPRODUCAO OP
    LEFT JOIN dbo.ESTABELECIMENTO EST ON OP.ID_ESTABELECIMENTO = EST.ID_ESTABELECIMENTO
    LEFT JOIN dbo.DOCUMENTO DOC      ON OP.ID_DOCUMENTO = DOC.ID_DOCUMENTO
    LEFT JOIN dbo.PRODUTO PROD       ON OP.ID_PRODUTO = PROD.ID_PRODUTO
    LEFT JOIN dbo.PRODUTOVARIANTE PV ON OP.ID_PRODUTOVARIANTE = PV.ID_PRODUTOVARIANTE
    LEFT JOIN dbo.PROJETO PRJ        ON OP.ID_PROJETO = PRJ.ID_PROJETO
    LEFT JOIN dbo.PROJETOITEM PI     ON OP.ID_PROJETOITEM = PI.ID_PROJETOITEM
    LEFT JOIN dbo.PROJETOESTAGIO PE  ON OP.ID_PROJETOESTAGIO = PE.ID_PROJETOESTAGIO
"""

COLUNAS_ERP = """
    OP.ID_ORDEMPRODUCAO        AS IdOrdemProducao,
    EST.DS_FANTASIA            AS Estabelecimento,
    DOC.CD_DOCUMENTO           AS Documento,
    OP.NM_DOCUMENTO            AS NumeroDocumento,
    OP.TP_ORDEMPRODUCAO        AS Tipo,
    PROD.DS_PRODUTO            AS Produto,
    PV.CD_PRODUTOVARIANTE      AS Variante,
    OP.DT_NECESSIDADE          AS DataNecessidade,
    OP.DS_ESPECIFICACAO        AS Especificacao,
    PI.DS_PROJETOITEM          AS ItemProjeto,
    PE.DS_PROJETOESTAGIO       AS EtapaProjeto,
    OP.QT_PRODUZIR             AS QtdProduzir,
    OP.QT_PRODUZIDA            AS QtdProduzida,
    OP.TP_STATUSELABORACAO     AS StatusElaboracao,
    OP.TP_STATUSATENDIMENTO    AS StatusAtendimento,
    PRJ.NM_DOCUMENTO           AS ObraNumero,
    PRJ.NM_CODIGO              AS ObraCodigo,
    PRJ.DS_PROJETO             AS ObraDescricao,
    DOCP.CD_DOCUMENTO          AS ObraTipoDocumento
"""

# Critério de ordenação -> ORDER BY aceito pelo SQL Server
ORDENACAO_ERP = {
    'op_asc': 'OP.ID_ORDEMPRODUCAO ASC',
    'op_desc': 'OP.ID_ORDEMPRODUCAO DESC',
    'necessidade_asc': 'OP.DT_NECESSIDADE ASC',
    'necessidade_desc': 'OP.DT_NECESSIDADE DESC',
    'produto_asc': 'PROD.DS_PRODUTO ASC',
    'produto_desc': 'PROD.DS_PRODUTO DESC',
}

MSG_DRIVER_FAKTORY = (
    'O driver de conexão com o ERP Faktory não está instalado neste servidor. '
    'Instale os pacotes "mssql-django" e "pyodbc" e o "ODBC Driver 18 for '
    'SQL Server". Consulte DEPLOY_FAKTORY.md.'
)


# ---------------------------------------------------------------------------
# Filtros do ERP
# ---------------------------------------------------------------------------
def _montar_filtros(request):
    """Monta a cláusula WHERE e os parâmetros do ERP a partir da querystring."""
    where = []
    params = []

    estabelecimento = request.GET.get('estabelecimento', '').strip()
    if estabelecimento:
        where.append('EST.DS_FANTASIA LIKE %s')
        params.append(f'%{estabelecimento}%')

    tipo = request.GET.get('tipo', '').strip()
    if tipo.isdigit():
        where.append('OP.TP_ORDEMPRODUCAO = %s')
        params.append(int(tipo))

    documento = request.GET.get('documento', '').strip()
    if documento:
        where.append('(DOC.CD_DOCUMENTO LIKE %s OR CAST(OP.NM_DOCUMENTO AS VARCHAR) LIKE %s)')
        params.extend([f'%{documento}%', f'%{documento}%'])

    produto = request.GET.get('produto', '').strip()
    if produto:
        where.append('PROD.DS_PRODUTO LIKE %s')
        params.append(f'%{produto}%')

    variante = request.GET.get('variante', '').strip()
    if variante:
        where.append('PV.CD_PRODUTOVARIANTE LIKE %s')
        params.append(f'%{variante}%')

    projeto = request.GET.get('projeto', '').strip()
    if projeto:
        where.append(
            '(PRJ.DS_PROJETO LIKE %s OR PRJ.NM_CODIGO LIKE %s '
            'OR CAST(PRJ.NM_DOCUMENTO AS VARCHAR) LIKE %s)'
        )
        params.extend([f'%{projeto}%'] * 3)

    item_projeto = request.GET.get('item_projeto', '').strip()
    if item_projeto:
        where.append('PI.DS_PROJETOITEM LIKE %s')
        params.append(f'%{item_projeto}%')

    status = request.GET.get('status', '').strip()
    if status.isdigit():
        where.append('OP.TP_STATUSATENDIMENTO = %s')
        params.append(int(status))

    data_necessidade = request.GET.get('data_necessidade', '').strip()
    if data_necessidade:
        where.append('CAST(OP.DT_NECESSIDADE AS DATE) = %s')
        params.append(data_necessidade)

    q = request.GET.get('q', '').strip()
    if q:
        where.append(
            '(CAST(OP.ID_ORDEMPRODUCAO AS VARCHAR) LIKE %s '
            'OR PROD.DS_PRODUTO LIKE %s '
            'OR PRJ.DS_PROJETO LIKE %s)'
        )
        params.extend([f'%{q}%'] * 3)

    if request.GET.get('exibir_cancelados') != 'on':
        where.append('OP.DT_CANCELAMENTO IS NULL')

    clausula = ('WHERE ' + ' AND '.join(where)) if where else ''
    return clausula, params


def _tem_filtro(request):
    """O ERP só é consultado quando há filtro (evita varrer 33k OPs)."""
    campos = (
        'estabelecimento', 'tipo', 'documento', 'produto', 'variante',
        'projeto', 'item_projeto', 'status', 'data_necessidade', 'q',
    )
    return any(request.GET.get(campo, '').strip() for campo in campos)


def _normalizar_registro_erp(registro):
    """Completa o registro do ERP com rótulos e campos já formatados."""
    registro['TipoLabel'] = TIPOS_OP.get(registro.get('Tipo'), '—')
    registro['StatusElaboracaoLabel'] = STATUS_ELABORACAO.get(
        registro.get('StatusElaboracao'), '—'
    )
    registro['StatusAtendimentoLabel'] = STATUS_ATENDIMENTO.get(
        registro.get('StatusAtendimento'), '—'
    )

    data_nec = registro.get('DataNecessidade')
    registro['DataNecessidade'] = data_nec.strftime('%d/%m/%Y') if data_nec else '—'

    partes = [
        registro.get('ObraTipoDocumento'),
        registro.get('ObraNumero'),
        registro.get('ObraCodigo'),
        registro.get('ObraDescricao'),
    ]
    registro['ProjetoObra'] = ' - '.join(
        str(parte) for parte in partes if parte not in (None, '')
    ) or '—'

    registro['fonte'] = 'faktory'
    registro['obra_op_id'] = None
    return registro


def _consultar_erp(clausula, params, order_by):
    """Consulta o ERP Faktory. Devolve ``(registros, erro)``.

    A consulta é limitada a ``LIMITE_ERP`` linhas: uma busca livre pode casar
    com centenas de OPs e trazer tudo para a memória derrubaria a página.
    """
    sql_dados = f"""
        SELECT TOP {LIMITE_ERP} {COLUNAS_ERP}
        {FROM_JOINS}
        LEFT JOIN dbo.DOCUMENTO DOCP ON PRJ.ID_DOCUMENTO = DOCP.ID_DOCUMENTO
        {clausula}
        ORDER BY {order_by}
    """
    try:
        with connections['faktory'].cursor() as cur:
            cur.execute(sql_dados, params)
            colunas = [descricao[0] for descricao in cur.description]
            return [
                _normalizar_registro_erp(dict(zip(colunas, linha)))
                for linha in cur.fetchall()
            ], None
    except Exception as exc:  # noqa: BLE001 — o ERP é opcional
        erro = str(exc)
        if 'available database backend' in erro or 'mssql' in erro.lower():
            erro = MSG_DRIVER_FAKTORY
        return [], erro


# ---------------------------------------------------------------------------
# Filtros das OPs locais (importadas do Excel)
# ---------------------------------------------------------------------------
def _filtrar_ops_locais(request):
    """Queryset das OPs importadas, com busca e ordenação já aplicadas."""
    consulta = ObraOP.objects.select_related('obra')

    q = request.GET.get('q', '').strip()
    if q:
        consulta = consulta.filter(
            models.Q(codigo_documento__icontains=q)
            | models.Q(codigo_esquadria__icontains=q)
            | models.Q(descricao__icontains=q)
            | models.Q(obra__codigo__icontains=q)
            | models.Q(obra__nome__icontains=q)
            | models.Q(obra__cliente__icontains=q)
        )

    projeto = request.GET.get('projeto', '').strip()
    if projeto:
        consulta = consulta.filter(
            models.Q(obra__codigo__icontains=projeto)
            | models.Q(obra__nome__icontains=projeto)
        )

    produto = request.GET.get('produto', '').strip()
    if produto:
        consulta = consulta.filter(
            models.Q(descricao__icontains=produto)
            | models.Q(codigo_esquadria__icontains=produto)
        )

    documento = request.GET.get('documento', '').strip()
    if documento:
        consulta = consulta.filter(codigo_documento__icontains=documento)

    participante = request.GET.get('participante', '').strip()
    if participante:
        consulta = consulta.filter(obra__cliente__icontains=participante)

    # Filtros de data removidos (campo data_importacao não existe mais)
    # Use data_op para filtrar por data da OP

    ordenar = request.GET.get('ordenar', '')
    ordenacoes = {
        'op_asc': ('codigo_documento', 'codigo_esquadria'),
        'op_desc': ('-codigo_documento', '-codigo_esquadria'),
        'produto_asc': ('descricao',),
        'produto_desc': ('-descricao',),
        'obra_asc': ('obra__codigo', 'codigo_documento'),
        'obra_desc': ('-obra__codigo', '-codigo_documento'),
    }
    return consulta.order_by(*ordenacoes.get(ordenar, ('-id',)))


def _converter_op_local(obra_op):
    """Converte uma ObraOP no mesmo dicionário usado pela grid do ERP."""
    # Verifica se a OP está no rastreio
    rastreio = RastreioOP.objects.filter(op_id=obra_op.pk).first()
    
    # Cores por setor do rastreio
    STATUS_COLORS = {
        'estoque': 'bg-secondary',
        'separacao': 'bg-info',
        'corte': 'bg-warning text-dark',
        'usinagem': 'bg-primary',
        'mesa': 'bg-success',
        'encaixilhamento': 'bg-danger',
        'expedicao': 'bg-dark',
    }
    rastreio_color = STATUS_COLORS.get(rastreio.setor_atual, 'bg-info') if rastreio else None
    
    return {
        'IdOrdemProducao': obra_op.pk,
        'obra_op_id': obra_op.pk,
        'Documento': obra_op.codigo_formatado,
        'CodigoFormatado': obra_op.codigo_formatado,
        'CodEsquadria': obra_op.codigo_esquadria,
        'Descricao': obra_op.itens_texto,
        'Itens': obra_op.itens_texto,
        'ObraCodigo': obra_op.obra_nome or obra_op.obra.codigo,
        'ObraNome': obra_op.obra.nome,
        'Cliente': obra_op.cliente or obra_op.obra.cliente or '—',
        'PersonAutovolume': obra_op.person_autovolume,
        'ObraNomeManual': obra_op.obra_nome,
        'Peso': obra_op.peso,
        'Area': obra_op.area,
        'Localizacao': obra_op.localizacao or obra_op.vidro_localizacao,
        'Tipologia': obra_op.tipologia,
        'Sistema': obra_op.sistema,
        'Linha': obra_op.linha,
        'Fabricante': obra_op.fabricante,
        'DataOP': obra_op.data_op,
                'DataLancamento': obra_op.data_lancamento,
                'Quantidade': obra_op.quantidade,
        'Pausada': obra_op.pausada_material,
        'Largura': obra_op.largura,
        'Altura': obra_op.altura,
        'Tratamento': obra_op.tratamento or '—',
        'fonte': 'importado',
        # Rastreio info
        'rastreio_setor': rastreio.setor_atual if rastreio else None,
        'rastreio_setor_nome': rastreio.setor_atual_nome if rastreio else None,
        'rastreio_status': rastreio.status if rastreio else None,
        'rastreio_color': rastreio_color,
    }


def _ordenar_combinado(registros, ordenar):
    """Reordena a lista combinada (ERP + local) conforme o critério escolhido."""
    if ordenar in ('produto_asc', 'produto_desc'):
        return sorted(
            registros,
            key=lambda r: (r.get('Descricao') or '').lower(),
            reverse=ordenar.endswith('desc'),
        )

    if ordenar == 'op_asc':
        return sorted(registros, key=lambda r: (r.get('Documento') or ''))
    if ordenar == 'op_desc':
        return sorted(
            registros, key=lambda r: (r.get('Documento') or ''), reverse=True
        )
    if ordenar == 'itens_asc':
        return sorted(registros, key=lambda r: int(r.get('Itens') or 0))
    if ordenar == 'itens_desc':
        return sorted(registros, key=lambda r: int(r.get('Itens') or 0), reverse=True)

    # Padrão: importadas primeiro (o queryset local já vem mais recente primeiro)
    return sorted(
        registros, key=lambda r: 0 if r.get('fonte') == 'importado' else 1
    )


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------
@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
def lista_ordem_producao(request):
    """Lista as Ordens de Produção importadas (e as do ERP quando há filtro)."""
    ordenar = request.GET.get('ordenar', '')
    erro_conexao = None

    # 1. OPs importadas do Excel (fonte principal)
    ordens = [_converter_op_local(op) for op in _filtrar_ops_locais(request)]

    # 2. OPs do ERP Faktory — somente quando há filtro
    erp_truncado = False
    if _tem_filtro(request):
        clausula, params = _montar_filtros(request)
        order_by = ORDENACAO_ERP.get(ordenar, 'OP.ID_ORDEMPRODUCAO DESC')
        registros_erp, erro_conexao = _consultar_erp(clausula, params, order_by)
        erp_truncado = len(registros_erp) >= LIMITE_ERP
        ordens.extend(registros_erp)

    ordens = _ordenar_combinado(ordens, ordenar)

    # Total de peso (kg) da lista filtrada (todas as OPs, não só a página)
    total_peso = sum((op.get('Peso') or 0) for op in ordens)

    paginator = Paginator(ordens, ITENS_POR_PAGINA)
    page_obj = paginator.get_page(request.GET.get('page'))

    params_qs = request.GET.copy()
    params_qs.pop('page', None)

    context = {
        'ordens': page_obj.object_list,
        'page_obj': page_obj,
        'querystring': params_qs.urlencode(),
        'ordenacao_atual': ordenar,
        'erro_conexao': erro_conexao,
        'erp_truncado': erp_truncado,
        'limite_erp': LIMITE_ERP,
        'filtros': request.GET,
        'total': paginator.count,
        'total_peso': total_peso,
        'query': request.GET.get('q', '').strip(),
        'participante': request.GET.get('participante', '').strip(),
        'projeto': request.GET.get('projeto', '').strip(),
        'produto': request.GET.get('produto', '').strip(),
        'data_de': request.GET.get('data_de', '').strip(),
        'data_ate': request.GET.get('data_ate', '').strip(),
        'tipos_op': TIPOS_OP,
        'status_atendimento': STATUS_ATENDIMENTO,
    }
    return render(request, 'core/industria/lista_op.html', context)


@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
def importar_op_excel(request):
    """Importa Ordens de Produção a partir do Excel gerado pelo Alumisoft."""
    if request.method == 'POST':
        arquivo = request.FILES.get('excel_file')
        if not arquivo:
            messages.error(request, 'Selecione um arquivo .xlsx ou .xls para importar.')
            return redirect('importar_op_excel')

        if not arquivo.name.lower().endswith(('.xlsx', '.xls')):
            messages.error(request, 'O arquivo deve ter a extensão .xlsx ou .xls.')
            return redirect('importar_op_excel')

        try:
            resumo = importar_ops(arquivo)
        except ErroImportacaoOP as exc:
            messages.error(request, str(exc))
            return redirect('importar_op_excel')
        except Exception as exc:  # noqa: BLE001 — arquivo corrompido/formato inesperado
            messages.error(request, f'Não foi possível processar o arquivo: {exc}')
            return redirect('importar_op_excel')

        messages.success(request, resumo.mensagem())
        return redirect('lista_ordem_producao')

    return render(request, 'core/industria/importar_op_excel.html')


def _finalizar_op_na_expedicao(obra_op, usuario):
    """Finaliza a OP direto na Expedição, sem passar por cada setor.

    1. Se não existe rastreio, cria já em Expedição/Concluída.
    2. Se existe, fecha a movimentação aberta do setor atual (saída agora,
       quantidade produzida = total da OP) e move a OP para a Expedição.
    3. Registra a passagem pela Expedição (entrada e saída no mesmo instante).

    Retorna (sucesso, mensagem).
    """
    from django.utils import timezone

    from core.models import MovimentacaoOP, RastreioOP, SetorProducao

    agora = timezone.now()
    quantidade = int(obra_op.quantidade or 0) or 1
    nome_exp = (SetorProducao.objects.filter(codigo='expedicao').first().nome
                if SetorProducao.objects.filter(codigo='expedicao').exists()
                else 'Expedição')

    rastreio = RastreioOP.objects.filter(op_id=obra_op.pk).first()
    if not rastreio:
        rastreio = RastreioOP.objects.create(
            op_id=obra_op.pk,
            op_numero=obra_op.codigo_formatado or '',
            obra=obra_op.obra.codigo if obra_op.obra else '',
            produto=obra_op.descricao or '',
            variante=obra_op.codigo_esquadria or '',
            tem_vidro=bool((obra_op.vidro_descricao or '').strip()),
            setor_atual='expedicao',
            status='CONCLUIDA',
            aguardando_saida=False,
            quantidade_total=quantidade,
        )
    else:
        mov_aberta = (MovimentacaoOP.objects
                      .filter(rastreio=rastreio, data_saida__isnull=True)
                      .order_by('-data_entrada').first())
        if mov_aberta:
            mov_aberta.data_saida = agora
            mov_aberta.quantidade_produzida = mov_aberta.quantidade_produzida or quantidade
            mov_aberta.usuario_saida = usuario
            mov_aberta.observacao_saida = (
                (mov_aberta.observacao_saida or '') + ' Finalizada direto na Expedição.'
            ).strip()
            mov_aberta.save()

        rastreio.setor_atual = 'expedicao'
        rastreio.status = 'CONCLUIDA'
        rastreio.aguardando_saida = False
        rastreio.save(update_fields=['setor_atual', 'status', 'aguardando_saida'])

    MovimentacaoOP.objects.create(
        rastreio=rastreio,
        setor='expedicao',
        setor_nome=nome_exp,
        data_entrada=agora,
        data_saida=agora,
        quantidade_produzida=quantidade,
        usuario_entrada=usuario,
        usuario_saida=usuario,
        observacao_entrada='Finalização direta pela tela da OP.',
    )

    return True, f'OP {obra_op.codigo_formatado} finalizada na Expedição.'


@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
def detalhe_obra_op(request, obra_op_id):
    """Detalhe de uma OP/Tipologia: perfis, componentes, vidros e resumo."""
    obra_op = get_object_or_404(
        ObraOP.objects.select_related('obra'),
        pk=obra_op_id,
    )
    from core.models import RastreioOP

    rastreio = RastreioOP.objects.filter(op_id=obra_op.pk).first()

    itens = list(obra_op.itens.all())
    componentes = list(obra_op.componentes.all())
    vidros = list(obra_op.vidros.all())

    # Agrupa os perfis por tipo, preservando a ordem de posição
    itens_por_tipo = {}
    for item in itens:
        itens_por_tipo.setdefault(item.get_tipo_perfil_display(), []).append(item)

    context = {
        'obra_op': obra_op,
        'itens': itens,
        'itens_por_tipo': itens_por_tipo,
        'componentes': componentes,
        'vidros': vidros,
        'total_perfis': len(itens),
        'total_pecas': sum(item.quantidade or 0 for item in itens),
        'total_peso': sum((item.peso or 0) for item in itens),
        'total_componentes': len(componentes),
        'total_vidros': len(vidros),
        'qtd_vidros': sum((vidro.quantidade or 0) for vidro in vidros),
        'rastreio': rastreio,
    }
    return render(request, 'core/industria/detalhe_obra_op.html', context)


@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
@require_POST
def excluir_op(request, obra_op_id):
    """Exclui uma OP/Tipologia importada (exclusão sempre via POST).

    Remove TAMBÉM o rastreio dessa OP. RastreioOP.op_id é um inteiro solto (não
    é ForeignKey), então apagar a ObraOP deixava o rastreio vivo apontando para
    uma OP inexistente. Depois disso o operador bipava o código e recebia
    "código não reconhecido", enquanto a OP continuava aparecendo na tela de
    Rastreio — mensagem enganosa, porque a OP existia na tela.

    Excluir a OP é intenção explícita de removê-la do fluxo, então o rastreio
    vai junto (com as movimentações, que caem por CASCADE).
    """
    from core.models import RastreioOP

    obra_op = get_object_or_404(ObraOP, pk=obra_op_id)
    identificacao = obra_op.identificacao

    with transaction.atomic():
        rastreios = RastreioOP.objects.filter(op_id=obra_op_id)
        if rastreios.exists():
            rastreios.delete()
            messages.info(
                request,
                f'O rastreio da OP {identificacao} também foi removido.',
            )
        obra_op.delete()

    messages.success(request, f'OP {identificacao} excluída com sucesso.')
    return redirect('lista_ordem_producao')


# ---------------------------------------------------------------------------
# Código de barras
# ---------------------------------------------------------------------------
def _buscar_op_por_id(op_id):
    """Busca os dados de uma OP no Faktory (usado pelo rastreio/código de barras)."""
    sql = f"""
        SELECT TOP 1 {COLUNAS_ERP}
        {FROM_JOINS}
        LEFT JOIN dbo.DOCUMENTO DOCP ON PRJ.ID_DOCUMENTO = DOCP.ID_DOCUMENTO
        WHERE OP.ID_ORDEMPRODUCAO = %s
    """
    try:
        with connections['faktory'].cursor() as cur:
            cur.execute(sql, [op_id])
            colunas = [descricao[0] for descricao in cur.description]
            linha = cur.fetchone()
            if not linha:
                return None
            return _normalizar_registro_erp(dict(zip(colunas, linha)))
    except Exception as exc:  # noqa: BLE001 — ERP é opcional
        erro = str(exc)
        if 'available database backend' in erro or 'mssql' in erro.lower():
            erro = MSG_DRIVER_FAKTORY
        # Loga o erro mas não quebra a tela — o rastreio continua funcionando
        import logging
        logging.getLogger(__name__).warning('Erro ao buscar OP %s no ERP: %s', op_id, erro)
        return None


def _conteudo_barcode(obra_op_id):
    """Conteúdo do QR Code: JSON com as informações completa da OP.

    O QR Code contém todos os dados da OP (ObraOP) para rastreio e identificação.
    O leitor escaneia e o sistema extrai o ID da OP do JSON.
    """
    import json

    from core.models import ObraOP

    def _sanitize(text):
        """Remove caracteres que dão problema em leitores industriais."""
        if not text:
            return ''
        # Substitui ° por 'graus' e remove outros chars problemáticos
        return (str(text)
                .replace('°', 'graus')
                .replace('º', 'graus')
                .replace('ª', 'a')
                .replace('§', '')
                .replace('±', '+/-')
                .replace('²', '2')
                .replace('³', '3'))

    # Busca dados da OP na rotina de ordem de produção
    obra_op = ObraOP.objects.filter(pk=obra_op_id).first()
    if obra_op:
        dados = {
            'id': obra_op.pk,
            'op': _sanitize(obra_op.codigo_formatado),
            'esquadria': _sanitize(obra_op.codigo_esquadria),
            'obra': _sanitize(obra_op.obra.codigo if obra_op.obra else ''),
            'descricao': _sanitize(obra_op.descricao or ''),
            'quantidade': obra_op.quantidade,
            'largura': obra_op.largura,
            'altura': obra_op.altura,
        }
        return json.dumps(dados, ensure_ascii=False)

    # Fallback: apenas o ID
    return json.dumps({'id': obra_op_id, 'op': str(obra_op_id)}, ensure_ascii=False)


def _conteudo_barcode_item(item_id):
    """Conteúdo do QR Code: JSON com as informações do item (ObraOPItem).

    O QR Code contém todos os dados do item para rastreio e identificação individual.
    """
    import json

    from core.models import ObraOPItem

    def _sanitize(text):
        """Remove caracteres que dão problema em leitores industriais."""
        if not text:
            return ''
        return (str(text)
                .replace('°', 'graus')
                .replace('º', 'graus')
                .replace('ª', 'a')
                .replace('§', '')
                .replace('±', '+/-')
                .replace('²', '2')
                .replace('³', '3'))

    item = ObraOPItem.objects.select_related('op', 'op__obra').filter(pk=item_id).first()
    if item:
        dados = {
            'id': item.pk,
            'tipo': 'item',
            'op_id': item.op.pk,
            'op': _sanitize(item.op.codigo_formatado),
            'esquadria': _sanitize(item.op.codigo_esquadria),
            'obra': _sanitize(item.op.obra.codigo if item.op.obra else ''),
            'item_codigo': _sanitize(item.codigo),
            'tipo_perfil': _sanitize(item.get_tipo_perfil_display()),
            'orientacao': _sanitize(item.orientacao),
            'corte': _sanitize(item.corte),
            'tamanho': item.tamanho,
            'quantidade': item.quantidade,
            'peso': str(item.peso),
            'peso_unitario': str(item.peso_unitario),
        }
        return json.dumps(dados, ensure_ascii=False)

    # Fallback: apenas o ID
    return json.dumps({'id': item_id, 'tipo': 'item', 'op': str(item_id)}, ensure_ascii=False)


def _gerar_barcode_svg(conteudo):
    """Gera um QR Code como SVG usando a biblioteca qrcode.

    O QR Code contém o ID da OP (ex: "65427"). O leitor de QR code escaneia
    e retorna o ID, que é usado no rastreio da produção.
    """
    import qrcode
    import qrcode.image.svg

    data = str(conteudo)

    # Gera o QR Code como SVG (vetorial, sem dependências externas)
    factory = qrcode.image.svg.SvgPathImage
    qr = qrcode.QRCode(
        version=None,  # Auto-dimensionar
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)

    img = qr.make_image(image_factory=factory)
    svg_string = img.to_string().decode('utf-8')

    # Remove os atributos width/height originais e define o tamanho para impressão
    import re
    svg_string = re.sub(r'width="[^"]*"\s*', '', svg_string, count=1)
    svg_string = re.sub(r'height="[^"]*"\s*', '', svg_string, count=1)
    svg_string = svg_string.replace(
        '<svg ',
        '<svg width="150mm" height="150mm" ',
        1
    )

    return svg_string


def _conteudo_codigo_barras(obra_op_id):
    """Conteúdo do código de barras (Code 128): 'OBRA-DOCUMENTO'.

    Ex.: '26-0053-02_PROD-J01'

    Antes o código levava só o ID numérico ('14'), o que dava dois problemas:

      1. TAMANHO — 2 dígitos geram 57 módulos (~17mm). O leitor laser não
         encontra início e fim do código com folga e a leitura falha.
      2. INFORMAÇÃO — '14' não diz nada a quem está com a peça na mão; se o
         scan falhar, não há como conferir ou digitar o código à mão.

    O par obra+documento identifica a OP sem ambiguidade — só o documento não
    basta, porque 'J01' se repete em obras diferentes. E é legível por uma
    pessoa.
    """
    from core.models import ObraOP

    def _sanitize(text):
        """Remove caracteres que dão problema em leitores industriais (Code 128).
        Code 128 só aceita ASCII 32-126. Substitui tudo fora disso.
        """
        if not text:
            return ''
        # 1. Substituições conhecidas
        text = (str(text)
                .replace('°', 'graus')
                .replace('º', 'graus')
                .replace('ª', 'a')
                .replace('§', '')
                .replace('±', '+/-')
                .replace('²', '2')
                .replace('³', '3')
                .replace('|', '-')
                .replace('}', '-')
                .replace('{', '-'))
        # 2. Remove QUALQUER char fora do ASCII 32-126 (Code 128 válido)
        # Mantém: letras, números, espaço, pontuação básica
        import re
        text = re.sub(r'[^\x20-\x7E]', '', text)
        return text

    obra_op = ObraOP.objects.filter(pk=obra_op_id).first()
    if not obra_op:
        return str(obra_op_id)

    obra = _sanitize((obra_op.obra.codigo if obra_op.obra else '') or '')
    doc = _sanitize(obra_op.codigo_documento or obra_op.codigo_esquadria or '')

    if obra and doc:
        # Separador '-' e NAO '|': o leitor laser emula teclado, e o pipe
        # depende do layout (no ABNT2 e Shift+\). Com o leitor em layout
        # diferente do Windows, '|' chega como '}' e o sistema nao acha a OP.
        # Letras, digitos, '-' e '_' passam intactos em qualquer layout.
        return f'{obra}-{doc}'
    return doc or obra or str(obra_op_id)


def _gerar_codigo_barras_svg(conteudo):
    """Gera um código de barras Code 128 como SVG, dimensionado para leitura.

    Dimensões pensadas para leitor laser em chão de fábrica:

      module_width  0.30mm — acima do mínimo de 0.25mm. Barra mais grossa
                             tolera impressão comum e iluminação ruim, que é
                             a realidade do galpão.
      module_height 12mm   — altura confortável para mira manual, sem exigir
                             que o operador acerte o ângulo.
      quiet_zone    4mm    — zona de silêncio nas laterais. O leitor precisa
                             dela para achar o começo e o fim do código; sem
                             isso ele não sincroniza.
      font_size     9      — número legível abaixo das barras, para digitar
                             à mão quando o scan falhar.

    O SVG é vetorial: o template o estica para a largura da etiqueta, então o
    tamanho impresso fica maior que o nativo e a leitura melhora ainda mais.
    """
    import io
    import re

    import barcode
    from barcode.writer import SVGWriter

    data = str(conteudo or '').strip() or '0'

    code128 = barcode.get_barcode_class('code128')
    barcode_obj = code128(data, writer=SVGWriter())

    buffer = io.BytesIO()
    barcode_obj.write(buffer, options={
        'module_width': 0.30,
        'module_height': 12.0,
        'quiet_zone': 4.0,
        'font_size': 9,
        'text_distance': 2.0,
        'background': 'white',
        'foreground': 'black',
        'write_text': True,
    })
    svg_string = buffer.getvalue().decode('utf-8')

    # Remove XML/DOCTYPE para o navegador renderizar o SVG inline sem reclamar
    svg_string = re.sub(r'<\?xml[^?]*\?>', '', svg_string)
    svg_string = re.sub(r'<!DOCTYPE[^>]*>', '', svg_string)

    # Normaliza as dimensões em mm com 2 casas
    svg_string = re.sub(
        r'width="([\d.]+)mm"',
        lambda m: f'width="{float(m.group(1)):.2f}mm"',
        svg_string,
    )
    svg_string = re.sub(
        r'height="([\d.]+)mm"',
        lambda m: f'height="{float(m.group(1)):.2f}mm"',
        svg_string,
    )

    # O SVG do python-barcode sai com width/height em mm mas SEM viewBox.
    # Sem viewBox o navegador NÃO escala o desenho quando o CSS muda a largura:
    # `width: 100%` só aumentaria a área do SVG e as barras continuariam no
    # tamanho nativo (~81mm), deixando a etiqueta cheia de espaço vazio.
    #
    # ATENÇÃO À CONVERSÃO (erro que já quebrou a etiqueta em produção):
    # o python-barcode posiciona as barras em MILÍMETROS
    # (x="4.000mm" width="0.60mm"), mas o viewBox trabalha em UNIDADES DE
    # USUÁRIO, onde 1mm = 96/25.4 = 3.7795 uu. Declarar o viewBox com o número
    # em mm (ex.: "0 0 81.20 17.59") faz o conteúdo de ~307uu ser espremido em
    # 81.20uu: o desenho sai cortado e NENHUM leitor consegue ler.
    # O viewBox tem de ser a medida em mm CONVERTIDA para unidades de usuário.
    m_larg = re.search(r'width="([\d.]+)mm"', svg_string)
    m_alt = re.search(r'height="([\d.]+)mm"', svg_string)
    if m_larg and m_alt and 'viewBox' not in svg_string:
        uu_por_mm = 96.0 / 25.4
        larg_uu = float(m_larg.group(1)) * uu_por_mm
        alt_uu = float(m_alt.group(1)) * uu_por_mm
        svg_string = svg_string.replace(
            '<svg ',
            f'<svg viewBox="0 0 {larg_uu:.2f} {alt_uu:.2f}" ',
            1,
        )

    return svg_string


@login_required(login_url='login')
@requer_rotina('etiqueta_esquadria')
def etiqueta_esquadria(request):
    """Rotina de Etiqueta de Esquadria — atalho de gestão do superusuário.

    Pesquisa a OP e imprime a MESMA etiqueta 104 x 50,8 mm que a mesa gera,
    sem precisar bipar a OP no rastreio. Acesso restrito ao superusuário.
    """
    import re

    from core.models import RastreioOP, SetorProducao

    q = (request.GET.get('q') or '').strip()
    cliente_sel = (request.GET.get('cliente') or '').strip()

    qs = ObraOP.objects.select_related('obra').order_by('-pk')
    if cliente_sel:
        qs = qs.filter(cliente=cliente_sel)
    if q:
        filtro = (
            models.Q(codigo_esquadria__icontains=q)
            | models.Q(cliente__icontains=q)
            | models.Q(obra_nome__icontains=q)
            | models.Q(descricao__icontains=q)
            | models.Q(tipologia__icontains=q)
            | models.Q(obra__codigo__icontains=q)
        )
        if q.isdigit():
            filtro |= models.Q(pk=int(q))
        else:
            achado = re.match(r'^\s*(\d+)\s*[-/ ]', q)
            if achado:
                filtro |= models.Q(pk=int(achado.group(1)))
        qs = qs.filter(filtro)

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('pagina') or 1)

    ids = [op.pk for op in page_obj]
    rastreios = {}
    if ids:
        rastreios = {r.op_id: r for r in RastreioOP.objects.filter(op_id__in=ids)}
    nomes_setor = {s.codigo: s.nome for s in SetorProducao.objects.all()}

    itens = []
    for op in page_obj:
        r = rastreios.get(op.pk)
        itens.append({
            'op': op,
            'rastreio': r,
            'setor_nome': nomes_setor.get(r.setor_atual, r.setor_atual) if r else '',
            'status': ('CONCLUIDA' if (r and r.status == 'CONCLUIDA')
                       else ('EM_PRODUCAO' if r else 'SEM_RASTREIO')),
        })

    clientes = sorted(
        {c.strip() for c in ObraOP.objects.values_list('cliente', flat=True) if c and c.strip()},
        key=lambda t: t.upper(),
    )

    return render(request, 'core/industria/etiqueta_esquadria.html', {
        'q': q,
        'cliente_sel': cliente_sel,
        'clientes': clientes,
        'page_obj': page_obj,
        'itens': itens,
        'total': paginator.count,
        'qtd_disponivel': ObraOP.objects.count(),
    })


@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
def etiqueta_caixilho(request, obra_op_id):
    """Etiqueta física do caixilho (104 x 50,8 mm) com o QR da OP."""
    from core.views.rastreio import _qr_svg_etiqueta

    obra_op = get_object_or_404(
        ObraOP.objects.select_related('obra'),
        pk=obra_op_id,
    )

    mesa = (request.GET.get('mesa') or '').strip() or '—'
    qr_svg = ''
    try:
        qr_svg = _qr_svg_etiqueta(_conteudo_barcode(obra_op.pk))
    except Exception:
        logger.exception('Falha ao gerar QR da etiqueta do caixilho (OP %s)', obra_op.pk)

    try:
        qtd_etiquetas = int(request.GET.get('qtd_etiquetas') or 1)
    except (TypeError, ValueError):
        qtd_etiquetas = 1
    qtd_etiquetas = max(1, min(qtd_etiquetas, 60))

    return render(request, 'core/industria/etiqueta_caixilho.html', {
        'obra_op': obra_op,
        'mesa': mesa,
        'qr_svg': qr_svg,
        'qtd_etiquetas': qtd_etiquetas,
        'voltar_url': request.GET.get('voltar') or '/industria/producao/',
    })


@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
def barcode_ordem_producao(request, op_id):
    """Gera o QR Code de uma OP em SVG com todas as informações."""
    svg = _gerar_barcode_svg(_conteudo_barcode(op_id))
    return HttpResponse(svg, content_type='image/svg+xml')


@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
def imprimir_barcode_ordem_producao(request, op_id):
    """Página de impressão do QR Code + Código de Barras em folha A4.

    Os dados vêm da OP (ObraOP) da rotina de ordem de produção.
    O funcionário pode escanear o QR Code (smartphone/tablet) ou o código
    de barras Code 128 (leitor laser) — ambos contêm o mesmo ID da OP.
    """
    from core.models import ObraOP

    obra_op = ObraOP.objects.filter(pk=op_id).first()
    if obra_op and obra_op.pausada_material:
        from django.contrib import messages
        from django.shortcuts import redirect
        messages.error(request, 'OP pausada por falta de material. Não é possível gerar QR Code.')
        return redirect('detalhe_obra_op', obra_op_id=op_id)
    if obra_op:
        dados = {
            'NumeroDocumento': obra_op.codigo_formatado,
            'ProjetoObra': obra_op.obra.codigo if obra_op.obra else '—',
            'ObraNome': (obra_op.obra.nome if obra_op.obra else '') or '',
            'Produto': obra_op.descricao or '—',
            'Variante': obra_op.codigo_esquadria or '—',
            'Largura': obra_op.largura,
            'Altura': obra_op.altura,
            'VidroDescricao': obra_op.vidro_descricao or '',
            'DataNecessidade': '—',
            'QtdProduzir': str(obra_op.quantidade),
        }
    else:
        dados = {
            'NumeroDocumento': str(op_id),
            'ProjetoObra': '—',
            'ObraNome': '',
            'Produto': '—',
            'Variante': '—',
            'Largura': None,
            'Altura': None,
            'VidroDescricao': '',
            'DataNecessidade': '—',
            'QtdProduzir': '—',
        }

    conteudo = _conteudo_barcode(op_id)

    context = {
        'dados': dados,
        'barcode_svg': _gerar_barcode_svg(conteudo),
        'codigo_barras_svg': _gerar_codigo_barras_svg(
            _conteudo_codigo_barras(op_id)
        ),
        'codigo': _conteudo_codigo_barras(op_id),
    }
    return render(request, 'core/industria/imprimir_barcode_op.html', context)


@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
def barcode_item(request, item_id):
    """Gera o QR Code de um item (ObraOPItem) em SVG."""
    svg = _gerar_barcode_svg(_conteudo_barcode_item(item_id))
    return HttpResponse(svg, content_type='image/svg+xml')


@login_required(login_url='login')
@requer_rotina('lista_ordem_producao')
def imprimir_barcode_item(request, item_id):
    """Página de impressão do QR Code de um item em folha A4."""
    from core.models import ObraOPItem

    item = ObraOPItem.objects.select_related('op', 'op__obra').filter(pk=item_id).first()
    if not item:
        from django.contrib import messages
        from django.shortcuts import redirect
        messages.error(request, 'Item não encontrado.')
        return redirect('lista_ordem_producao')

    if item.op.pausada_material:
        from django.contrib import messages
        from django.shortcuts import redirect
        messages.error(request, 'OP pausada por falta de material. Não é possível gerar QR Code.')
        return redirect('detalhe_obra_op', obra_op_id=item.op.pk)

    conteudo = _conteudo_barcode_item(item_id)

    context = {
        'item': item,
        'op': item.op,
        'barcode_svg': _gerar_barcode_svg(conteudo),
        'codigo': _conteudo_codigo_barras(item.op.pk),  # Código de barras da OP
    }
    return render(request, 'core/industria/imprimir_barcode_item.html', context)
