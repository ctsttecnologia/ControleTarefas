
# usuario/cards.py

import copy

"""
Definição centralizada dos cards do dashboard do usuário.
`permission` do card aceita str ou lista (basta UMA para liberar).
"""

ALL_CARDS = [
    {
        'id': 'clientes',
        'title': 'Clientes',
        'permission': 'cliente.view_cliente',
        'icon': 'images/cliente.gif',
        'links': [
            {'url': 'cliente:cliente_create', 'text': 'Cadastrar', 'permission': 'cliente.add_cliente', 'title': 'Cadastrar Cliente'},
            {'url': 'cliente:lista_clientes', 'text': 'Lista de Clientes', 'permission': 'cliente.view_cliente', 'title': 'Lista de Clientes'},
        ],
    },
    {
        'id': 'dp',
        'title': 'Departamento Pessoal',
        'permission': ['departamento_pessoal.view_funcionario', 'treinamentos.view_treinamento'],
        'icon': 'images/dp.gif',
        'links': [
            {'url': 'departamento_pessoal:painel_dp', 'text': 'Painel', 'permission': 'departamento_pessoal.view_funcionario', 'title': 'Painel do Departamento Pessoal'},
            {'url': 'treinamentos:dashboard', 'text': 'Treinamentos', 'permission': 'treinamentos.view_treinamento', 'title': 'Dashboard de Treinamentos'},
        ],
    },
    {
        'id': 'sst',
        'title': 'Segurança do Trabalho',
        'permission': [
            'seguranca_trabalho.view_fichaepi',
            'gestao_riscos.view_tiporisco',
            'gestao_riscos.view_incidente',
            'gestao_riscos.view_inspecao',
            'gestao_riscos.view_cartaotag',
        ],
        'icon': 'images/tst.gif',
        'links': [
            {'url': 'seguranca_trabalho:dashboard', 'text': 'Painel', 'permission': 'seguranca_trabalho.view_fichaepi', 'title': 'Painel de Segurança do Trabalho'},
            {'url': 'seguranca_trabalho:acesso_rapido', 'text': 'Acesso Rápido', 'permission': 'seguranca_trabalho.view_fichaepi', 'title': 'Acesso Rápido à Ficha de EPI'},
            {'url': 'gestao_riscos:lista_riscos', 'text': 'Gestão de Riscos', 'permission': 'gestao_riscos.view_tiporisco', 'title': 'Gestão de Riscos'},
        ],
    },

    {
        'id': 'endereco',
        'title': 'Logradouro',
        'permission': 'logradouro.view_logradouro',
        'icon': 'images/cadastro.gif',
        'links': [
            {'url': 'logradouro:cadastrar_logradouro', 'text': 'Cadastrar', 'permission': 'logradouro.add_logradouro', 'title': 'Cadastrar Logradouro'},
            {'url': 'logradouro:listar_logradouros', 'text': 'Lista de Logradouros', 'permission': 'logradouro.view_logradouro', 'title': 'Lista de Logradouros'},
        ],
    },
    {
        'id': 'ata_reuniao',
        'title': 'Atas de Reunião',
        'permission': 'ata_reuniao.view_atareuniao',
        'icon': 'images/reuniao.png',
        'links': [
            {'url': 'ata_reuniao:ata_reuniao_dashboard', 'text': 'Painel', 'permission': 'ata_reuniao.view_atareuniao', 'title': 'Painel de Atas de Reunião'},
            {'url': 'ata_reuniao:ata_reuniao_list', 'text': 'Lista de Atas', 'permission': 'ata_reuniao.view_atareuniao', 'title': 'Lista de Atas de Reunião'},
        ],
    },
    {
        'id': 'suprimentos',
        'title': 'Suprimentos',
        'permission': 'suprimentos.view_pedidocompra',
        'icon': 'images/suprimentos.gif',
        'links': [
            {'url': 'suprimentos:dashboard', 'text': 'Painel', 'permission': 'suprimentos.view_pedidocompra', 'title': 'Painel de Suprimentos'},
            {'url': 'suprimentos:pedido_list', 'text': 'Pedidos', 'permission': 'suprimentos.view_pedidocompra', 'title': 'Gerenciamento de Pedidos de Suprimentos'},
            {'url': 'suprimentos:pc_list', 'text': 'Pedidos de Compra', 'permission': 'suprimentos.view_pedidocompra', 'title': 'Gerenciamento de Pedidos de Compra'},
            {'url': 'suprimentos:material_list', 'text': 'Materiais', 'permission': 'suprimentos.view_material', 'title': 'Gerenciamento de Materiais'},

        ],
    },
    {
        'id': 'documentos',
        'title': 'Documentos',
        'permission': 'documentos.view_documento',
        'icon': 'images/documentos.gif',
        'links': [
            {'url': 'documentos:lista', 'text': 'Gestão de Documentos', 'permission': 'documentos.view_documento', 'title': 'Gestão de Documentos'},
        ],
    },
    {
        'id': 'estoque',
        'title': 'Estoque',
        'permission': ['seguranca_trabalho.view_equipamento', 'estoque.view_saldoestoque'],
        'icon': 'images/estoque.gif',
        'links': [
            {'url': 'estoque:relatorios', 'text': 'Estoque Geral', 'permission': 'estoque.view_saldoestoque', 'title': 'Estoque Geral'},
        ],
    },
    {
        'id': 'veiculos',
        'title': 'Veículos',
        'permission': [
            'automovel.view_carro',
            'automovel.view_carro_agendamento',
            'automovel.view_carro_manutencao',
            'automovel.view_relatorio',
        ],
        'icon': 'images/carro.gif',
        'links': [
            {'url': 'automovel:carro_list', 'text': 'Frota', 'permission': 'automovel.view_carro', 'title': 'Frota de Veículos'},
            {'url': 'automovel:agendamento_list', 'text': 'Agendamentos', 'permission': 'automovel.view_carro_agendamento', 'title': 'Agendamentos de Veículos'},
            {'url': 'automovel:dashboard', 'text': 'Relatórios', 'permission': 'automovel.view_carro_agendamento', 'title': 'Relatórios de Veículos'},
        ],
    },
    {
        'id': 'operacao',
        'title': 'Operação',
        'permission': [
            'tarefas.view_dashboard',
            'ferramentas.view_ferramenta',
            'ferramentas.view_malaferramentas',
            'ferramentas.view_termoderesponsabilidade',
            'relatorio_fotografico.view_relatoriofotografico',
        ],
        'icon': 'images/serviço.gif',
        'links': [
            {'url': 'tarefas:dashboard', 'text': 'Tarefas', 'permission': 'tarefas.view_dashboard', 'title': 'Tarefas Abertas'},
            {'url': 'ferramentas:dashboard', 'text': 'Ferramentas', 'permission': 'ferramentas.view_ferramenta', 'title': 'Ferramentas Cadastradas'},
            {'url': 'ferramentas:mala_list', 'text': 'Malas/Kits', 'permission': 'ferramentas.view_malaferramentas', 'title': 'Malas/Kits Cadastrados'},
            {'url': 'relatorio_fotografico:list', 'text': 'Relatórios Fotográficos', 'permission': 'relatorio_fotografico.view_relatoriofotografico', 'title': 'Relatórios Fotográficos Cadastrados'},
        ],
    },

    {
        'id': 'main_dashboard',
        'title': 'Dashboard Integrado',
        'permission': ['usuario.pode_ver_dashboard_geral', 'dashboard.view_dashboard_geral'],
        'icon': 'images/favicon.ico',
        'links': [
            {'url': 'dashboard:dashboard_geral', 'text': 'Visão Geral', 'permission': 'dashboard.view_dashboard_geral', 'title': 'Visão Geral do Dashboard'},
        ],
    },
]

CARD_SUMMARY = [{'id': c['id'], 'title': c['title']} for c in ALL_CARDS]

def validar_permissoes():
    """Retorna permissões declaradas que não existem no banco."""
    from django.contrib.auth.models import Permission
    existentes = {
        f"{a}.{c}" for a, c in
        Permission.objects.values_list('content_type__app_label', 'codename')
    }
    return sorted(all_declared_perms() - existentes)

def validar_urls():
    """Retorna nomes de URL dos cards que não existem."""
    from django.urls import reverse, NoReverseMatch
    invalidas = []
    for c in ALL_CARDS:
        for l in c['links']:
            url = l.get('url')
            if url and '/' not in url:
                try:
                    reverse(url)
                except NoReverseMatch:
                    invalidas.append(f"{c['id']}: {url}")
    return invalidas

def get_all_cards():
    return ALL_CARDS


def get_card_ids():
    return {c['id'] for c in ALL_CARDS}


def card_perms(card):
    """Normaliza a permissão do card para lista."""
    p = card.get('permission') or []
    return [p] if isinstance(p, str) else list(p)


def all_declared_perms():
    perms = set()
    for c in ALL_CARDS:
        perms.update(card_perms(c))
        for l in c['links']:
            perms.update(link_perms(l))
    return perms


def link_perms(link):
    """Normaliza a permissão do link para lista (vazia = livre)."""
    p = link.get('permission') or []
    return [p] if isinstance(p, str) else list(p)


def _has_any(user, perms):
    """True se não houver restrição ou se o usuário tiver ao menos UMA."""
    return not perms or any(user.has_perm(p) for p in perms)


def get_allowed_cards(user):
    """
    Retorna cópias dos cards visíveis para o usuário, apenas com os links permitidos.
    Card sem nenhum link permitido é ocultado.
    """
    if not user.is_authenticated:
        return []

    allowed = []
    for card in ALL_CARDS:
        if not _has_any(user, card_perms(card)):
            continue

        links = [l for l in card['links'] if _has_any(user, link_perms(l))]
        if not links:
            continue

        c = copy.copy(card)          # não altera ALL_CARDS (global)
        c['links'] = links
        allowed.append(c)
    return allowed