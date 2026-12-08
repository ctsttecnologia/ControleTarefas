from django import template
from django.urls import reverse

register = template.Library()

# (url_name, texto, ícone, permissão, url_names que deixam a aba ativa)
NAV = [
    ('ferramentas:dashboard', 'Painel', 'bi-speedometer2', 'ferramentas.view_ferramenta',
     {'dashboard'}),
    ('ferramentas:ferramenta_list', 'Ferramentas', 'bi-tools', 'ferramentas.view_ferramenta',
     {'ferramenta_list', 'ferramenta_detail', 'ferramenta_create', 'ferramenta_update',
      'retirar_ferramenta', 'resultado_scan', 'imprimir_qrcodes', 'importar_ferramentas'}),
    ('ferramentas:mala_list', 'Malas/Kits', 'bi-box-seam', 'ferramentas.view_malaferramentas',
     {'mala_list', 'mala_detail', 'mala_create', 'mala_update', 'retirar_mala'}),
    ('ferramentas:termoderesponsabilidade_list', 'Termos', 'bi-file-text',
     'ferramentas.view_termoderesponsabilidade',
     {'termoderesponsabilidade_list', 'termo_detail', 'criar_termo_responsabilidade'}),
]

# (url_name, texto, ícone, permissão)
ACOES = [
    ('ferramentas:ferramenta_create', 'Nova Ferramenta', 'bi-plus-circle', 'ferramentas.add_ferramenta'),
    ('ferramentas:mala_create', 'Nova Mala', 'bi-briefcase', 'ferramentas.add_malaferramentas'),
    ('ferramentas:criar_termo_responsabilidade', 'Novo Termo', 'bi-file-earmark-plus',
     'ferramentas.add_termoderesponsabilidade'),
    None,  # divisor
    ('ferramentas:importar_ferramentas', 'Importar Planilha', 'bi-upload', 'ferramentas.importar_ferramenta'),
    ('ferramentas:download_template', 'Baixar Modelo', 'bi-file-earmark-spreadsheet',
     'ferramentas.importar_ferramenta'),
    None,  # divisor
    ('ferramentas:imprimir_qrcodes', 'Imprimir QR Codes', 'bi-qr-code',
     'ferramentas.view_qrcode_ferramenta'),
]


@register.simple_tag(takes_context=True)
def ferramentas_menu(context):
    request = context['request']
    user = request.user
    atual = getattr(request.resolver_match, 'url_name', '')

    nav = [
        {'url': reverse(u), 'texto': t, 'icone': i, 'ativo': atual in ativos}
        for u, t, i, p, ativos in NAV if user.has_perm(p)
    ]

    acoes, pendente_divisor = [], False
    for a in ACOES:
        if a is None:
            pendente_divisor = bool(acoes)
            continue
        u, t, i, p = a
        if user.has_perm(p):
            if pendente_divisor:
                acoes.append({'divisor': True})
                pendente_divisor = False
            acoes.append({'url': reverse(u), 'texto': t, 'icone': i})

    return {
        'nav': nav,
        'acoes': acoes,
        'pode_gerar_qr': user.has_perm('ferramentas.gerar_qrcode_ferramenta'),
    }
