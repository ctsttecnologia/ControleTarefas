from django import forms

try:
    from .registry import dashboards_permitidos
except ImportError:
    dashboards_permitidos = None

# Fallback caso o registry retorne vazio ou falhe
PAINEIS_PADRAO = [
    ('geral',        'Dashboard Geral',        'dashboard.view_dashboard_geral'),
    ('treinamentos', 'Dashboard Treinamentos', 'dashboard.view_dashboard_treinamentos'),
    ('tarefas',      'Dashboard Tarefas',      'dashboard.view_dashboard_tarefas'),
    ('epi',          'Dashboard EPI',          'dashboard.view_dashboard_epi'),
    ('documentos',   'Dashboard Documentos',   'dashboard.view_dashboard_documentos'),
    ('pgr',          'Dashboard PGR',          'dashboard.view_dashboard_pgr'),
]


def _get(item, *nomes):
    """Lê o atributo de dict ou objeto, testando nomes alternativos."""
    for n in nomes:
        v = item.get(n) if isinstance(item, dict) else getattr(item, n, None)
        if v:
            return v
    return None


def opcoes_paineis(user):
    opcoes = []
    if dashboards_permitidos and user is not None:
        try:
            for d in dashboards_permitidos(user) or []:
                key = _get(d, 'key', 'slug', 'codigo', 'id')
                label = _get(d, 'label', 'titulo', 'nome', 'name')
                if key:
                    opcoes.append((str(key), label or str(key)))
        except Exception:
            opcoes = []

    if not opcoes and user is not None and user.is_authenticated:
        opcoes = [
            (k, l) for k, l, perm in PAINEIS_PADRAO
            if user.is_superuser or user.has_perm(perm)
        ]
    return opcoes


class PreferenciaPainelTVForm(forms.Form):
    paineis = forms.MultipleChoiceField(
        label='Painéis exibidos no Modo TV',
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'form-check-input'}),
        error_messages={'required': 'Selecione ao menos um painel.'},
    )
    intervalo_segundos = forms.IntegerField(
        label='Tempo por painel (segundos)', min_value=5, max_value=300, initial=15,
        widget=forms.NumberInput(attrs={'class': 'form-control', 'style': 'max-width:440px'}),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['paineis'].choices = opcoes_paineis(user)

