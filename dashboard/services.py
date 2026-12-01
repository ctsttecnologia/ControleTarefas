
# dashboard/services.py

# dashboard/services.py
"""
Camada de serviços do Dashboard.
Centraliza as queries de métricas (usadas por views.py e admin.py).
Cada função recebe `filial` (ou None para admin global) e retorna um dict para o context.
"""
import logging
from datetime import timedelta

from django.db.models import Avg, Case, Count, IntegerField, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

logger = logging.getLogger(__name__)

# =====================================================================
# CONSTANTES
# =====================================================================
STATUS_INATIVOS = ['RENOVADO', 'ARQUIVADO']

STATUS_CORES_TREINAMENTO = {
    'agendado': 'primary', 'vigente': 'success', 'concluido': 'success',
    'a_vencer': 'warning', 'vencido': 'danger', 'cancelado': 'dark',
}
STATUS_CORES_TAREFA = {
    'programada': 'secondary', 'pendente': 'warning', 'andamento': 'primary',
    'pausada': 'info', 'concluida': 'success', 'atrasada': 'danger', 'cancelada': 'dark',
}
PRIORIDADE_CORES_TAREFA = {'baixa': 'secondary', 'normal': 'info', 'media': 'warning', 'alta': 'danger'}
STATUS_CORES_DOCUMENTO = {'vigente': 'success', 'a_vencer': 'warning', 'vencido': 'danger'}
EPI_STATUS = {
    'critico': ('danger', 'Crítico', 'bi-x-circle'),
    'alerta': ('warning', 'Alerta', 'bi-exclamation-circle'),
    'ok': ('success', 'OK', 'bi-check-circle'),
}
PGR_CORES_CLASSIFICACAO = {'negligenciavel': '#1cc88a', 'marginal': '#36b9cc', 'moderado': '#f6c23e',
                           'muito_grave': '#fd7e14', 'critico': '#a71d2a'}
PGR_CORES_STATUS_RISCO = {'identificado': '#fd7e14', 'em_controle': '#f6c23e',
                          'controlado': '#1cc88a', 'eliminado': '#858796'}
PGR_DOC_CORES = {'vigente': 'success', 'ativo': 'success', 'aprovado': 'success',
                 'em_revisao': 'warning', 'vencido': 'danger'}
PGR_PLANO_CORES = {'concluido': 'success', 'em_andamento': 'primary',
                   'cancelado': 'secondary', 'pendente': 'warning'}

# =====================================================================
# MODELS (lazy import para evitar import circular)
# =====================================================================
def _get_treinamento_models():
    from treinamentos.models import Participante, Treinamento
    return Treinamento, Participante


def _get_tarefa_model():
    from tarefas.models import Tarefas
    return Tarefas


def _get_epi_models():
    from seguranca_trabalho.models import EntregaEPI, Equipamento, MovimentacaoEstoque
    return Equipamento, EntregaEPI, MovimentacaoEstoque


def _get_documento_model():
    from documentos.models import Documento
    return Documento


def _get_pgr_models():
    try:
        from pgr_gestao.models import GESGrupoExposicao, PGRDocumento, PlanoAcaoPGR, RiscoIdentificado
        return PGRDocumento, RiscoIdentificado, PlanoAcaoPGR, GESGrupoExposicao
    except ImportError:
        return None, None, None, None


def pgr_disponivel():
    return _get_pgr_models()[0] is not None

# =====================================================================
# HELPERS
# =====================================================================
def _hoje():
    return timezone.localdate()


def _labels(model, campo):
    return dict(model._meta.get_field(campo).flatchoices)


def _filial_filter(filial, campo='filial'):
    return {campo: filial} if filial else {}


def _sum_qty(qs, field='quantidade'):
    return qs.aggregate(t=Coalesce(Sum(field), Value(0, output_field=IntegerField())))['t']


def _distribuicao(qs, campo, labels, cores, total):
    rows = qs.values(campo).annotate(total=Count('id')).order_by('-total')
    return [{
        'chave': r[campo],
        'label': labels.get(r[campo], r[campo]),
        'total': r['total'],
        'pct': round(r['total'] / total * 100, 1) if total else 0,
        'cor': cores.get(r[campo], 'secondary'),
    } for r in rows]


def _kpi(valor, label, icone, cor, sufixo='', sub=None, sub_cor='muted', barra=None):
    return {'valor': valor, 'label': label, 'icone': icone, 'cor': cor,
            'sufixo': sufixo, 'sub': sub, 'sub_cor': sub_cor, 'barra': barra}


def _chart(rows, campo, labels, cores):
    return {
        'labels': [labels.get(r[campo], str(r[campo]).replace('_', ' ').title()) for r in rows],
        'data': [r['total'] for r in rows],
        'cores': [cores.get(r[campo], '#858796') for r in rows],
    }

# =====================================================================
# TREINAMENTOS
# =====================================================================
def get_metricas_treinamentos(filial=None, dias_alerta=15):
    Treinamento, Participante = _get_treinamento_models()
    hoje = _hoje()
    limite = hoje + timedelta(days=dias_alerta)
    qs = Treinamento.objects.filter(**_filial_filter(filial))

    agg = qs.aggregate(
        total=Count('id'),
        vencidos=Count('id', filter=Q(data_vencimento__lt=hoje)),
        proximos=Count('id', filter=Q(data_vencimento__gte=hoje, data_vencimento__lte=limite)),
    )
    total = agg['total']

    part = Participante.objects.filter(**_filial_filter(filial, 'funcionario__filial_ativa')).aggregate(
        total=Count('id'), presentes=Count('id', filter=Q(presente=True)),
    )
    taxa_presenca = round(part['presentes'] / part['total'] * 100, 1) if part['total'] else 0

    return {
        'total_treinamentos': total,
        'vencidos': agg['vencidos'],
        'vencimento_proximo': agg['proximos'],
        'status_data': _distribuicao(qs, 'status', _labels(Treinamento, 'status'),
                                     STATUS_CORES_TREINAMENTO, total),
        'total_participantes': part['total'],
        'taxa_presenca': taxa_presenca,
        'proximos_treinamentos': qs.filter(data_inicio__gte=hoje).order_by('data_inicio')[:5],
        'dias_alerta': dias_alerta,
        'kpis': [
            _kpi(total, 'Total Cadastrado', 'bi-journal-bookmark', 'primary',
                 sub=f"{part['total']} participantes"),
            _kpi(taxa_presenca, 'Taxa de Presença', 'bi-person-check', 'success',
                 sufixo='%', barra=taxa_presenca),
            _kpi(agg['proximos'], f'A Vencer ({dias_alerta}d)', 'bi-clock-history', 'warning'),
            _kpi(agg['vencidos'], 'Vencidos', 'bi-x-octagon', 'danger'),
        ],
    }

# =====================================================================
# TAREFAS
# =====================================================================
def get_metricas_tarefas(filial=None):
    Tarefas = _get_tarefa_model()
    agora = timezone.now()
    qs = Tarefas.objects.filter(**_filial_filter(filial))
    abertos = Tarefas.STATUS_ABERTOS

    q_atrasada = Q(status='atrasada') | Q(prazo__lt=agora, status__in=abertos)
    agg = qs.aggregate(
        total=Count('id'),
        atrasadas=Count('id', filter=q_atrasada),
        concluidas=Count('id', filter=Q(status='concluida')),
        canceladas=Count('id', filter=Q(status='cancelada')),
        em_aberto=Count('id', filter=Q(status__in=abertos)),
    )
    total = agg['total']

    progresso_expr = Case(
        *[When(status=s, then=Value(v)) for s, v in Tarefas.PROGRESSO_POR_STATUS.items()],
        default=Value(0), output_field=IntegerField(),
    )
    progresso = round(qs.exclude(status='cancelada').aggregate(p=Avg(progresso_expr))['p'] or 0, 1)

    validas = total - agg['canceladas']
    taxa_conclusao = round(agg['concluidas'] / validas * 100, 1) if validas else 0

    abertos_sem_atraso = [s for s in abertos if s != 'atrasada']
    base_rel = qs.select_related('responsavel')

    return {
        'total_tarefas': total,
        'tarefas_atrasadas': agg['atrasadas'],
        'tarefas_concluidas': agg['concluidas'],
        'tarefas_em_aberto': agg['em_aberto'],
        'taxa_conclusao': taxa_conclusao,
        'progresso_medio': progresso,
        'status_data': _distribuicao(qs, 'status', dict(Tarefas.STATUS_CHOICES), STATUS_CORES_TAREFA, total),
        'prioridade_data': _distribuicao(qs, 'prioridade', dict(Tarefas.PRIORIDADE_CHOICES),
                                         PRIORIDADE_CORES_TAREFA, total),
        'tarefas_proximas': base_rel.filter(prazo__gte=agora, status__in=abertos_sem_atraso).order_by('prazo')[:6],
        'tarefas_atrasadas_lista': base_rel.filter(q_atrasada).order_by('prazo')[:5],
        'prioridade_cores': PRIORIDADE_CORES_TAREFA,
        'status_cores': STATUS_CORES_TAREFA,
        'kpis': [
            _kpi(total, 'Total Geral', 'bi-list-task', 'primary', sub=f"{agg['em_aberto']} em aberto"),
            _kpi(agg['atrasadas'], 'Atrasadas', 'bi-exclamation-octagon', 'danger'),
            _kpi(taxa_conclusao, 'Taxa de Conclusão', 'bi-check-circle', 'success',
                 sufixo='%', barra=taxa_conclusao),
            _kpi(progresso, 'Progresso Global', 'bi-graph-up', 'info', sufixo='%', barra=progresso),
        ],
    }

# =====================================================================
# EPI
# =====================================================================
def get_metricas_epi(filial=None):
    Equipamento, EntregaEPI, MovimentacaoEstoque = _get_epi_models()
    filtro = _filial_filter(filial)
    hoje = _hoje()
    limite_aviso = hoje + timedelta(days=30)

    # ── Entregas ──
    entregas = EntregaEPI.objects.filter(**filtro)
    total_entregas = entregas.count()
    entregas_sem_assinatura = entregas.filter(
        Q(assinatura_imagem__isnull=True) | Q(assinatura_imagem='')
    ).count()

    entregas_vencimento_proximo = 0
    for data_entrega, vida_util in entregas.filter(
        data_entrega__isnull=False, equipamento__vida_util_dias__isnull=False,
    ).values_list('data_entrega', 'equipamento__vida_util_dias'):
        d = data_entrega.date() if hasattr(data_entrega, 'date') else data_entrega
        if hoje <= d + timedelta(days=vida_util) <= limite_aviso:
            entregas_vencimento_proximo += 1

    # ── Movimentações ──
    mov_qs = MovimentacaoEstoque.objects.filter(**filtro)
    total_entradas = _sum_qty(mov_qs.filter(tipo='ENTRADA'))
    total_saidas = _sum_qty(mov_qs.filter(tipo='SAIDA'))

    estoque_lookup = {}
    for row in mov_qs.values('equipamento_id', 'tipo').annotate(
        total=Coalesce(Sum('quantidade'), Value(0, output_field=IntegerField()))
    ):
        estoque_lookup.setdefault(row['equipamento_id'], {'ENTRADA': 0, 'SAIDA': 0})[row['tipo']] = row['total']

    # ── Estoque por equipamento ──
    resumo_equipamentos, baixo_estoque = [], []
    for eq in Equipamento.objects.filter(ativo=True, **filtro):
        dados = estoque_lookup.get(eq.pk, {})
        entradas, saidas = dados.get('ENTRADA', 0), dados.get('SAIDA', 0)
        atual = entradas - saidas
        status = ('critico' if atual <= eq.estoque_minimo
                  else 'alerta' if atual <= eq.estoque_minimo + 10 else 'ok')
        cor, rotulo, icone = EPI_STATUS[status]
        item = {'nome': eq.nome, 'entradas': entradas, 'saidas': saidas, 'atual': atual,
                'min': eq.estoque_minimo, 'status': status, 'cor': cor,
                'status_label': rotulo, 'status_icone': icone}
        resumo_equipamentos.append(item)
        if status == 'critico':
            baixo_estoque.append(item)

    return {
        'total_entregas': total_entregas,
        'entregas_sem_assinatura': entregas_sem_assinatura,
        'entregas_vencimento_proximo': entregas_vencimento_proximo,
        'total_entradas': total_entradas,
        'total_saidas': total_saidas,
        'saldo_estoque': total_entradas - total_saidas,
        'movimentacoes_recentes': mov_qs.select_related('equipamento', 'responsavel').order_by('-data')[:10],
        'equipamentos_estoque_baixo': baixo_estoque,
        'resumo_equipamentos': resumo_equipamentos,
        'kpis': [
            _kpi(total_entregas, 'Entregas', 'bi-box-seam', 'primary'),
            _kpi(entregas_sem_assinatura, 'Sem Assinatura', 'bi-pen', 'warning'),
            _kpi(entregas_vencimento_proximo, 'Vencendo (30d)', 'bi-clock', 'danger'),
            _kpi(len(baixo_estoque), 'Estoque Crítico', 'bi-exclamation-triangle', 'danger',
                 sub=f'{len(resumo_equipamentos)} equipamentos ativos'),
        ],
    }

# =====================================================================
# DOCUMENTOS
# =====================================================================
def get_documentos_atualizados(filial=None, dias=7, limite=8):
    Documento = _get_documento_model()
    desde = timezone.now() - timedelta(days=dias)
    return (Documento.objects.filter(**_filial_filter(filial), data_atualizacao__gte=desde)
            .select_related('responsavel').order_by('-data_atualizacao')[:limite])


def get_metricas_documentos(filial=None, dias_alerta=30, incluir_atualizados=True):
    Documento = _get_documento_model()
    hoje = _hoje()
    limite = hoje + timedelta(days=dias_alerta)
    qs = Documento.objects.filter(**_filial_filter(filial)).exclude(status__in=STATUS_INATIVOS)

    agg = qs.aggregate(
        total=Count('id'),
        vencidos=Count('id', filter=Q(data_vencimento__lt=hoje)),
        a_vencer=Count('id', filter=Q(data_vencimento__gte=hoje, data_vencimento__lte=limite)),
    )
    total, vencidos, a_vencer = agg['total'], agg['vencidos'], agg['a_vencer']
    em_dia = round((total - vencidos) / total * 100, 1) if total else 0

    dados = {
        'total_documentos': total,
        'documentos_vencidos': vencidos,
        'documentos_a_vencer': a_vencer,
        'status_data': _distribuicao(qs, 'status', _labels(Documento, 'status'),
                                     STATUS_CORES_DOCUMENTO, total),
        'proximos_vencimentos': qs.filter(data_vencimento__gte=hoje)
                                  .select_related('responsavel').order_by('data_vencimento')[:6],
        'kpis': [
            _kpi(total, 'Documentos Ativos', 'bi-archive', 'primary'),
            _kpi(vencidos, 'Vencidos', 'bi-x-octagon', 'danger'),
            _kpi(a_vencer, f'A Vencer ({dias_alerta}d)', 'bi-clock-history', 'warning'),
            _kpi(em_dia, 'Em Dia', 'bi-check-circle', 'success', sufixo='%', barra=em_dia),
        ],
    }
    if incluir_atualizados:
        dados['documentos_atualizados'] = get_documentos_atualizados(filial)
    return dados

# =====================================================================
# PGR
# =====================================================================
def get_metricas_pgr(filial=None):
    PGRDocumento, RiscoIdentificado, PlanoAcaoPGR, GESGrupoExposicao = _get_pgr_models()
    if PGRDocumento is None:
        return None
    hoje = _hoje()

    documentos = PGRDocumento.objects.filter(**_filial_filter(filial, 'empresa__filial'))
    doc_agg = documentos.aggregate(
        total=Count('id'),
        vigentes=Count('id', filter=Q(data_vencimento__gte=hoje)),
        vencidos=Count('id', filter=Q(data_vencimento__lt=hoje)),
    )
    docs_a_vencer = list(documentos.filter(
        data_vencimento__gte=hoje, data_vencimento__lte=hoje + timedelta(days=30)
    ).select_related('empresa').order_by('data_vencimento'))
    for d in docs_a_vencer:
        d.dias_restantes = (d.data_vencimento - hoje).days

    riscos = RiscoIdentificado.objects.filter(**_filial_filter(filial, 'pgr_documento__empresa__filial'))
    riscos_criticos = riscos.filter(classificacao_risco__in=['critico', 'muito_grave'],
                                    status_controle__in=['identificado', 'em_controle'])
    total_riscos = riscos.count()
    total_criticos = riscos_criticos.count()
    rows_cls = list(riscos.values('classificacao_risco').annotate(total=Count('id')).order_by('classificacao_risco'))
    rows_st = list(riscos.values('status_controle').annotate(total=Count('id')))

    planos = PlanoAcaoPGR.objects.filter(
        **_filial_filter(filial, 'risco_identificado__pgr_documento__empresa__filial'))
    abertos = planos.filter(status__in=['pendente', 'em_andamento'])
    planos_pendentes = abertos.count()
    planos_atrasados = abertos.filter(data_prevista__lt=hoje).count()
    total_ges = GESGrupoExposicao.objects.filter(**_filial_filter(filial)).count()

    return {
        'total_documentos': doc_agg['total'],
        'documentos_vigentes': doc_agg['vigentes'],
        'documentos_vencidos': doc_agg['vencidos'],
        'documentos_proximo_vencimento': docs_a_vencer,
        'riscos_criticos': riscos_criticos,
        'total_riscos_criticos': total_criticos,
        'total_riscos': total_riscos,
        'planos_pendentes': planos_pendentes,
        'planos_atrasados': planos_atrasados,
        'total_ges': total_ges,
        'chart_classificacao': _chart(rows_cls, 'classificacao_risco',
                                      _labels(RiscoIdentificado, 'classificacao_risco'), PGR_CORES_CLASSIFICACAO),
        'chart_status': _chart(rows_st, 'status_controle',
                               _labels(RiscoIdentificado, 'status_controle'), PGR_CORES_STATUS_RISCO),
        'ultimas_revisoes': documentos.select_related('empresa').order_by('-atualizado_em')[:5],
        'ultimos_planos': planos.order_by('-criado_em')[:5],
        'pgr_doc_cores': PGR_DOC_CORES,
        'pgr_plano_cores': PGR_PLANO_CORES,
        'kpis': [
            _kpi(doc_agg['total'], 'Documentos', 'bi-file-earmark-text', 'primary',
                 sub=f"{doc_agg['vigentes']} vigentes · {doc_agg['vencidos']} vencidos",
                 sub_cor='danger' if doc_agg['vencidos'] else 'success'),
            _kpi(total_criticos, 'Riscos Críticos', 'bi-exclamation-triangle', 'danger',
                 sub=f'Não controlados · {total_riscos} total'),
            _kpi(planos_pendentes, 'Planos Pendentes', 'bi-list-task', 'warning',
                 sub=f'{planos_atrasados} atrasado(s)' if planos_atrasados else 'Nenhum atrasado',
                 sub_cor='danger' if planos_atrasados else 'success'),
            _kpi(total_ges, 'GES Ativos', 'bi-people', 'success', sub='Grupos de Exposição Similar'),
        ],
    }

# =====================================================================
# DASHBOARD GERAL
# =====================================================================
def get_metricas_geral(filial=None):
    treinamentos = get_metricas_treinamentos(filial, dias_alerta=15)
    tarefas = get_metricas_tarefas(filial)
    epi = get_metricas_epi(filial)
    documentos = get_metricas_documentos(filial, dias_alerta=30, incluir_atualizados=False)

    # ── PGR (opcional) ──
    total_pgr = pgr_atrasadas = 0
    tem_pgr = pgr_disponivel()
    if tem_pgr:
        try:
            pgr = get_metricas_pgr(filial) or {}
            total_pgr = pgr.get('total_documentos', 0)
            pgr_atrasadas = pgr.get('planos_atrasados', 0)
        except Exception:
            logger.exception('Erro ao calcular métricas do PGR')

    t_venc = treinamentos['vencimento_proximo']
    t_atr = tarefas['tarefas_atrasadas']
    e_ass = epi['entregas_sem_assinatura']
    d_venc = documentos['documentos_a_vencer']

    alertas = []

    def _alerta(cond, tipo, msg, icon, url):
        if cond:
            alertas.append({'tipo': tipo, 'msg': msg, 'icon': icon, 'url': url})

    _alerta(t_venc, 'danger', f'{t_venc} treinamento(s) vencendo em 15 dias',
            'bi-mortarboard', 'dashboard:dashboard_treinamentos')
    _alerta(t_atr, 'danger', f'{t_atr} tarefa(s) atrasada(s)',
            'bi-check2-square', 'dashboard:dashboard_tarefas')
    _alerta(e_ass, 'warning', f'{e_ass} EPI(s) sem assinatura',
            'bi-pen', 'dashboard:dashboard_epi')
    _alerta(d_venc, 'warning', f'{d_venc} documento(s) vencendo em 30 dias',
            'bi-file-earmark-text', 'dashboard:dashboard_documentos')
    if tem_pgr:
        _alerta(pgr_atrasadas, 'warning', f'{pgr_atrasadas} plano(s) PGR atrasado(s)',
                'bi-file-earmark-bar-graph', 'dashboard:dashboard_pgr')

    kpis = [
        _kpi(treinamentos['total_treinamentos'], 'Treinamentos', 'bi-mortarboard', 'primary',
             sub=f'{t_venc} vencendo' if t_venc else None, sub_cor='danger'),
        _kpi(tarefas['total_tarefas'], 'Tarefas', 'bi-check2-square', 'success',
             sub=f'{t_atr} atrasadas' if t_atr else None, sub_cor='danger'),
        _kpi(epi['total_entregas'], 'Entregas EPI', 'bi-shield-check', 'warning',
             sub=f'{e_ass} sem assinatura' if e_ass else None, sub_cor='warning'),
        _kpi(documentos['total_documentos'], 'Documentos', 'bi-file-earmark-text', 'danger',
             sub=f'{d_venc} a vencer' if d_venc else None, sub_cor='warning'),
    ]
    if tem_pgr:
        kpis.append(_kpi(total_pgr, 'PGR', 'bi-file-earmark-bar-graph', 'info',
                         sub=f'{pgr_atrasadas} planos atrasados' if pgr_atrasadas else None,
                         sub_cor='warning'))

    return {
        'total_treinamentos': treinamentos['total_treinamentos'],
        'total_tarefas': tarefas['total_tarefas'],
        'total_entregas_epi': epi['total_entregas'],
        'total_documentos': documentos['total_documentos'],
        'total_pgr_gestao': total_pgr,
        'pgr_gestao_atrasadas': pgr_atrasadas,
        'treinamentos_vencimento_proximo': t_venc,
        'tarefas_atrasadas': t_atr,
        'entregas_sem_assinatura': e_ass,
        'documentos_a_vencer': d_venc,
        'alertas_criticos': alertas,
        'progresso_medio': tarefas['progresso_medio'],
        'taxa_presenca': treinamentos['taxa_presenca'],
        'kpis': kpis,
    }

