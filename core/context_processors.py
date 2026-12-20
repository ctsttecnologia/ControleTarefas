
# core/context_processors.py

from usuario.models import Filial
from django.db import close_old_connections

def filial_context(request):
    """
    Disponibiliza a lista de filiais e a filial ativa para todos os templates.
    """
    if request.user.is_authenticated:
        active_filial_id = request.session.get('active_filial_id')
        active_filial = None
        if active_filial_id:
            try:
                active_filial = Filial.objects.get(pk=active_filial_id)
            except Filial.DoesNotExist:
                pass
        
        return {
            'available_filiais': Filial.objects.all(),
            'active_filial': active_filial,
        }
    return {}

# core/context_processors.py
def funcionario_atual(request):
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {'funcionario_atual': None}

    from departamento_pessoal.models import Funcionario
    func = (
        Funcionario._base_manager
        .filter(usuario_id=user.pk)
        .only('pk', 'foto_3x4', 'nome_completo')
        .first()
    )

    return {'funcionario_atual': func}

