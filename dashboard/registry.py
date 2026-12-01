# dashboard/registry.py
from .services import pgr_disponivel

DASHBOARDS = [
    {'key': 'geral',        'url': 'dashboard:dashboard_geral',        'perm': 'dashboard.view_dashboard_geral',        'label': 'Dashboard Geral',           'curto': 'Geral',        'icon': 'bi-pie-chart-fill',         'cor': 'primary'},
    {'key': 'treinamentos', 'url': 'dashboard:dashboard_treinamentos', 'perm': 'dashboard.view_dashboard_treinamentos', 'label': 'Dashboard de Treinamentos', 'curto': 'Treinamentos', 'icon': 'bi-mortarboard',            'cor': 'primary'},
    {'key': 'tarefas',      'url': 'dashboard:dashboard_tarefas',      'perm': 'dashboard.view_dashboard_tarefas',      'label': 'Dashboard de Tarefas',      'curto': 'Tarefas',      'icon': 'bi-check2-square',          'cor': 'success'},
    {'key': 'epi',          'url': 'dashboard:dashboard_epi',          'perm': 'dashboard.view_dashboard_epi',          'label': 'Dashboard de EPI',          'curto': 'EPI',          'icon': 'bi-shield-check',           'cor': 'warning'},
    {'key': 'documentos',   'url': 'dashboard:dashboard_documentos',   'perm': 'dashboard.view_dashboard_documentos',   'label': 'Dashboard de Documentos',   'curto': 'Documentos',   'icon': 'bi-folder-fill',            'cor': 'danger'},
    {'key': 'pgr',          'url': 'dashboard:dashboard_pgr',          'perm': 'dashboard.view_dashboard_pgr',          'label': 'Dashboard de PGR',          'curto': 'PGR',          'icon': 'bi-file-earmark-bar-graph', 'cor': 'info'},
]

DASHBOARDS_BY_KEY = {d['key']: d for d in DASHBOARDS}
INTERVALO_PADRAO_S = 15


def dashboards_permitidos(user):
    """Painéis que o usuário pode ver (respeita permissões e disponibilidade do PGR)."""
    pgr_ok = pgr_disponivel()
    return [
        d for d in DASHBOARDS
        if user.has_perm(d['perm']) and (d['key'] != 'pgr' or pgr_ok)
    ]


def get_config_tv(user):
    """Retorna (sequencia_de_paineis, intervalo_ms) do usuário."""
    from .models import PreferenciaPainelTV
    permitidos = dashboards_permitidos(user)
    pref = PreferenciaPainelTV.objects.filter(usuario=user).first()
    if pref and pref.paineis:
        chaves = set(pref.paineis)
        seq = [d for d in permitidos if d['key'] in chaves] or permitidos
        intervalo = pref.intervalo_segundos
    else:
        seq, intervalo = permitidos, INTERVALO_PADRAO_S
    return seq, intervalo * 1000