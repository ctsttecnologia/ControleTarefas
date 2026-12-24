
# relatorio_fotografico/views.py
"""
Views do app Relatório Fotográfico.

Fluxo de imagens:
- No upload (FotoRelatorio.save), a imagem é SANITIZADA (remoção de
  EXIF/metadados) e PADRONIZADA (800x600, JPEG q=80).
- Word/PDF usam diretamente `foto.imagem`, sem cópias temporárias.

Segurança (3 camadas):
1. Login + acesso ao app (LoginRequiredMixin / AppPermissionMixin).
2. Permissão por ação (AdminOrPermissionRequiredMixin).
3. Escopo de objeto (ViewFilialScopedMixin + RelatorioScopeMixin).
"""
import json
import logging
import uuid
from decimal import Decimal, InvalidOperation
from datetime import timedelta
from django.contrib.auth.decorators import login_required, permission_required
from django.db.models.functions import TruncMonth
from django.shortcuts import render
import cloudinary.uploader
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.generic import (
    CreateView, DeleteView, DetailView, ListView, UpdateView, View,
)
from django.views.generic.detail import SingleObjectMixin

from core.mixins import (
    AdminOrPermissionRequiredMixin,
    AppPermissionMixin,
    FilialCreateMixin,
    ViewFilialScopedMixin,
    escopo_filial,
)

from .forms import RelatorioFotograficoForm
from .models import FotoRelatorio, RelatorioFotografico, RelatorioVisao
from .services.analise_texto import analise_para_texto
from .services.docx_generator import gerar_docx_relatorio
from .services.pdf_generator import gerar_pdf_relatorio



logger = logging.getLogger(__name__)
User = get_user_model()

LIMITE_TEXTO_IA = 20000
APP_LABEL = 'relatorio_fotografico'

PERM_VIEW = f'{APP_LABEL}.view_relatoriofotografico'
PERM_ADD = f'{APP_LABEL}.add_relatoriofotografico'
PERM_CHANGE = f'{APP_LABEL}.change_relatoriofotografico'
PERM_DELETE = f'{APP_LABEL}.delete_relatoriofotografico'
PERM_VIEW_ALL = f'{APP_LABEL}.view_all_relatorios_filial'

PERM_FOTO_ADD = f'{APP_LABEL}.add_fotorelatorio'
PERM_FOTO_CHANGE = f'{APP_LABEL}.change_fotorelatorio'
PERM_FOTO_DELETE = f'{APP_LABEL}.delete_fotorelatorio'

MSG_FINALIZADO = 'Relatório finalizado não pode ser alterado.'


# -----------------------------------------------------------------------
# HELPERS
# -----------------------------------------------------------------------

def is_admin(user):
    return user.is_authenticated and (
        user.is_superuser or getattr(user, 'is_administrador', False)
    )


def _parse_data(valor):
    """Converte 'AAAA-MM-DD' em date; None se vazio ou inválido."""
    try:
        return parse_date((valor or '').strip())
    except ValueError:  # ex.: 2026-02-30
        return None


def _coord(lista, i):
    """Decimal da posição i ou None se ausente/inválido."""
    if i >= len(lista) or not lista[i]:
        return None
    try:
        return Decimal(str(lista[i]).strip().replace(',', '.'))
    except (InvalidOperation, ValueError):
        return None


def _user_tem_campo_filial():
    try:
        User._meta.get_field('filial')
        return True
    except FieldDoesNotExist:
        return False


USER_TEM_FILIAL = _user_tem_campo_filial()


def _destruir_cloudinary(public_id):
    try:
        cloudinary.uploader.destroy(public_id, resource_type='image')
    except Exception:  # falha externa não bloqueia a operação
        logger.exception('Falha ao remover imagem %s do Cloudinary', public_id)


def _fmt_dt(dt):
    return timezone.localtime(dt).strftime('%d/%m/%Y %H:%M') if dt else ''


def _nome(user):
    return (user.get_full_name() or user.username) if user else ''


def _texto_visao(visao):
    return visao.texto or analise_para_texto(visao.resultado or {})


# -----------------------------------------------------------------------
# MIXINS
# -----------------------------------------------------------------------

class RelatorioScopeMixin:
    """
    - Admin ou 'view_all_relatorios_filial': todos da filial ativa.
    - Demais: apenas onde é responsável ou criador.
    Sem .distinct(): incompatível com select_for_update no PostgreSQL.
    """

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if is_admin(user) or user.has_perm(PERM_VIEW_ALL):
            return qs
        return qs.filter(Q(responsavel=user) | Q(criado_por=user))


class BaseRelatorioMixin(
    LoginRequiredMixin,
    AppPermissionMixin,
    AdminOrPermissionRequiredMixin,
    ViewFilialScopedMixin,
    RelatorioScopeMixin,
):
    """Base para views que operam sobre um relatório existente."""
    app_label_required = APP_LABEL
    model = RelatorioFotografico
    raise_exception = True


class BloqueiaFinalizadoMixin:
    """Impede alterações em relatórios finalizados (admin pode)."""

    def relatorio_bloqueado(self, relatorio):
        return relatorio.status == RelatorioFotografico.STATUS_FINALIZADO

    def bloqueado_para_usuario(self, relatorio):
        return self.relatorio_bloqueado(relatorio) and not is_admin(self.request.user)


class FotoBaseView(BaseRelatorioMixin, BloqueiaFinalizadoMixin,
                   SingleObjectMixin, View):
    """Base das views AJAX de fotos (sempre via relatório escopado)."""
    http_method_names = ['post']

    def get_relatorio(self, pk, lock=False):
        qs = self.get_queryset()
        if lock:
            qs = qs.select_for_update()
        return get_object_or_404(qs, pk=pk)

    def get_foto(self, foto_pk):
        return get_object_or_404(
            FotoRelatorio.objects.select_related('relatorio'),
            pk=foto_pk,
            relatorio__in=self.get_queryset(),
        )

    @staticmethod
    def erro(msg, status=400):
        return JsonResponse({'ok': False, 'erro': msg}, status=status)


# -----------------------------------------------------------------------
# CRUD DO RELATÓRIO
# -----------------------------------------------------------------------

class RelatorioListView(BaseRelatorioMixin, ListView):
    permission_required = PERM_VIEW
    template_name = 'relatorio_fotografico/relatorio_list.html'
    context_object_name = 'relatorios'
    paginate_by = 20

    def get_scoped_queryset(self):
        return super().get_queryset()

    def get_queryset(self):
        qs = (
            self.get_scoped_queryset()
            .select_related('responsavel', 'filial')
            .annotate(total_fotos_qtd=Count('fotos'))
        )
        g = self.request.GET

        busca = g.get('q', '').strip()
        status = g.get('status', '').strip()
        responsavel_id = g.get('responsavel', '').strip()
        data_ini = _parse_data(g.get('data_inicio'))
        data_fim = _parse_data(g.get('data_fim'))

        if busca:
            qs = qs.filter(Q(titulo__icontains=busca) | Q(obra_contrato__icontains=busca))
        if status in dict(RelatorioFotografico.STATUS_CHOICES):
            qs = qs.filter(status=status)
        if responsavel_id.isdigit():
            qs = qs.filter(responsavel_id=responsavel_id)
        if data_ini:
            qs = qs.filter(data__gte=data_ini)
        if data_fim:
            qs = qs.filter(data__lte=data_fim)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        g = self.request.GET
        ctx.update({
            'status_choices': RelatorioFotografico.STATUS_CHOICES,
            'q': g.get('q', ''),
            'status_filtro': g.get('status', ''),
            'responsavel_filtro': g.get('responsavel', ''),
            'data_inicio': g.get('data_inicio', ''),
            'data_fim': g.get('data_fim', ''),
            'responsaveis': User.objects.filter(
                pk__in=self.get_scoped_queryset().values('responsavel_id')
            ).order_by('first_name', 'username'),
        })
        return ctx


class RelatorioDetailView(BaseRelatorioMixin, BloqueiaFinalizadoMixin, DetailView):
    permission_required = PERM_VIEW
    template_name = 'relatorio_fotografico/relatorio_detail.html'
    context_object_name = 'relatorio'

    def get_queryset(self):
        return super().get_queryset().select_related('responsavel', 'filial')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        ctx['paginas'] = self.object.paginas
        ctx['total_folhas'] = self.object.total_folhas
        ctx['pode_editar_observacoes'] = (
            (is_admin(user) or user.has_perm(PERM_CHANGE))
            and not self.bloqueado_para_usuario(self.object)
        )
        return ctx


class RelatorioCreateView(
    LoginRequiredMixin, AppPermissionMixin, AdminOrPermissionRequiredMixin,
    FilialCreateMixin, CreateView,
):
    app_label_required = APP_LABEL
    permission_required = PERM_ADD
    raise_exception = True
    model = RelatorioFotografico
    form_class = RelatorioFotograficoForm
    template_name = 'relatorio_fotografico/relatorio_form.html'

    def form_valid(self, form):
        form.instance.criado_por = self.request.user
        response = super().form_valid(form)
        messages.success(self.request, 'Relatório criado. Adicione as fotos.')
        return response

    def get_success_url(self):
        return reverse_lazy('relatorio_fotografico:detail', args=[self.object.pk])


class RelatorioUpdateView(BaseRelatorioMixin, BloqueiaFinalizadoMixin, UpdateView):
    permission_required = PERM_CHANGE
    form_class = RelatorioFotograficoForm
    template_name = 'relatorio_fotografico/relatorio_form.html'

    def dispatch(self, request, *args, **kwargs):
        # Autenticação/permissão rodam no super().dispatch;
        # o bloqueio é checado em get/post, após o objeto ser carregado.
        return super().dispatch(request, *args, **kwargs)

    def _checar_bloqueio(self):
        self.object = self.get_object()
        if self.bloqueado_para_usuario(self.object):
            messages.warning(self.request, 'Relatório finalizado não pode ser editado.')
            return redirect('relatorio_fotografico:detail', pk=self.object.pk)
        return None

    def get(self, request, *args, **kwargs):
        return self._checar_bloqueio() or super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        return self._checar_bloqueio() or super().post(request, *args, **kwargs)

    def get_success_url(self):
        return reverse_lazy('relatorio_fotografico:detail', args=[self.object.pk])


class RelatorioObservacoesUpdateView(
    BaseRelatorioMixin, BloqueiaFinalizadoMixin, SingleObjectMixin, View
):
    """Atualiza a descrição diretamente na página de detalhe."""
    permission_required = PERM_CHANGE
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        relatorio = self.get_object()
        destino = redirect('relatorio_fotografico:detail', pk=relatorio.pk)

        if self.bloqueado_para_usuario(relatorio):
            messages.warning(request, 'Relatório finalizado não pode ser editado.')
            return destino

        observacoes = request.POST.get('observacoes', '').strip()
        max_len = RelatorioFotografico._meta.get_field('observacoes').max_length
        if max_len and len(observacoes) > max_len:
            messages.error(request, f'Descrição excede {max_len} caracteres.')
            return destino

        relatorio.observacoes = observacoes
        relatorio.save(update_fields=['observacoes', 'updated_at'])
        messages.success(request, 'Descrição do relatório atualizada.')
        return destino


class RelatorioDeleteView(BaseRelatorioMixin, DeleteView):
    permission_required = PERM_DELETE
    template_name = 'relatorio_fotografico/relatorio_confirm_delete.html'
    success_url = reverse_lazy('relatorio_fotografico:list')

    def form_valid(self, form):
        public_ids = [
            f.imagem.public_id for f in self.object.fotos.all()
            if getattr(f.imagem, 'public_id', None)
        ]
        with transaction.atomic():
            response = super().form_valid(form)
            for pid in public_ids:
                transaction.on_commit(lambda p=pid: _destruir_cloudinary(p))
        messages.success(self.request, 'Relatório excluído com sucesso.')
        return response


class RelatorioFinalizarView(BaseRelatorioMixin, SingleObjectMixin, View):
    permission_required = PERM_CHANGE
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        relatorio = self.get_object()

        if relatorio.status == RelatorioFotografico.STATUS_FINALIZADO:
            messages.info(request, 'Este relatório já está finalizado.')
        else:
            relatorio.status = RelatorioFotografico.STATUS_FINALIZADO
            relatorio.save(update_fields=['status', 'updated_at'])
            messages.success(request, f'Relatório "{relatorio.titulo}" finalizado.')

        next_url = request.POST.get('next')
        if next_url and url_has_allowed_host_and_scheme(
            next_url, {request.get_host()}, require_https=request.is_secure()
        ):
            return redirect(next_url)
        return redirect('relatorio_fotografico:detail', pk=relatorio.pk)


# -----------------------------------------------------------------------
# ANÁLISE IA
# -----------------------------------------------------------------------

class RelatorioAnaliseIACreateView(BaseRelatorioMixin, SingleObjectMixin, View):
    """Solicita análise de relatório finalizado. Reaproveita a que estiver em andamento."""
    permission_required = PERM_CHANGE
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        relatorio = self.get_object()

        if relatorio.status != RelatorioFotografico.STATUS_FINALIZADO:
            return JsonResponse({
                'ok': False,
                'erro': 'Somente relatórios finalizados podem ser analisados.',
            }, status=400)

        with transaction.atomic():
            # Lock impede solicitações simultâneas.
            relatorio = self.get_queryset().select_for_update().get(pk=relatorio.pk)

            existente = (
                RelatorioVisao.objects
                .filter(
                    relatorio=relatorio,
                    foto__isnull=True,
                    status__in=[
                        RelatorioVisao.STATUS_AGUARDANDO,
                        RelatorioVisao.STATUS_PROCESSANDO,
                    ],
                )
                .order_by('-created_at')
                .first()
            )
            if existente:
                return JsonResponse({
                    'ok': True,
                    'analise_id': existente.pk,
                    'status': existente.status,
                    'mensagem': 'Já existe uma análise em andamento.',
                })

            analise = RelatorioVisao.objects.create(
                relatorio=relatorio,
                foto=None,
                execucao_id=str(uuid.uuid4()),
                modelo=settings.AI_MODEL,
                status=RelatorioVisao.STATUS_AGUARDANDO,
                solicitado_por=request.user,
                versao_prompt='v1',
            )

            from .tasks import analisar_relatorio_ia
            transaction.on_commit(
                lambda analise_pk=analise.pk: analisar_relatorio_ia.delay(analise_pk)
            )

        return JsonResponse({
            'ok': True,
            'analise_id': analise.pk,
            'status': analise.status,
            'mensagem': 'Análise solicitada com sucesso.',
        }, status=202)


class RelatorioAnaliseIAStatusView(BaseRelatorioMixin, SingleObjectMixin, View):
    """Retorna a análise mais recente do relatório (escopado)."""
    permission_required = PERM_VIEW
    http_method_names = ['get']

    def get(self, request, *args, **kwargs):
        relatorio = self.get_object()
        analise = (
            RelatorioVisao.objects
            .select_related('editado_por')
            .filter(relatorio=relatorio, foto__isnull=True)
            .order_by('-created_at')
            .first()
        )
        if not analise:
            return JsonResponse({'ok': True, 'existe_analise': False})

        resposta = {
            'ok': True,
            'existe_analise': True,
            'analise_id': analise.pk,
            'status': analise.status,
            'resultado': analise.resultado,
            'erro': analise.erro if analise.status == RelatorioVisao.STATUS_ERRO else '',
            'modelo': analise.modelo_utilizado,
            'solicitado_em': analise.created_at.isoformat() if analise.created_at else None,
            'concluido_em': analise.concluido_em.isoformat() if analise.concluido_em else None,
        }
        if analise.status == RelatorioVisao.STATUS_CONCLUIDO:
            resposta.update({
                'texto': _texto_visao(analise),
                'foi_editado': analise.foi_editado,
                'editado_por': _nome(analise.editado_por),
                'editado_em': _fmt_dt(analise.editado_em),
            })
        return JsonResponse(resposta)


class RelatorioAnaliseIAEditarView(BaseRelatorioMixin, SingleObjectMixin, View):
    """POST JSON: {'texto': '...'} salva | {'restaurar': true} volta ao texto da IA."""
    permission_required = PERM_CHANGE
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        relatorio = self.get_object()
        visao = relatorio.analise_ia
        if not visao:
            return JsonResponse({'ok': False, 'erro': 'Nenhuma análise concluída.'}, status=404)

        try:
            dados = json.loads(request.body or '{}')
            if not isinstance(dados, dict):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'ok': False, 'erro': 'JSON inválido.'}, status=400)

        if dados.get('restaurar'):
            visao.regenerar_texto()
        else:
            texto = str(dados.get('texto') or '').strip()
            if not texto:
                return JsonResponse({'ok': False, 'erro': 'O texto não pode ficar vazio.'}, status=400)
            if len(texto) > LIMITE_TEXTO_IA:
                return JsonResponse(
                    {'ok': False, 'erro': f'Máximo de {LIMITE_TEXTO_IA} caracteres.'}, status=400
                )
            visao.texto = texto
            visao.marcar_editado(request.user)
            visao.save(update_fields=['texto', 'editado_por', 'editado_em', 'updated_at'])

        return JsonResponse({
            'ok': True,
            'texto': visao.texto,
            'modelo': visao.modelo_utilizado,
            'foi_editado': visao.foi_editado,
            'editado_por': _nome(visao.editado_por),
            'editado_em': _fmt_dt(visao.editado_em),
        })


# -----------------------------------------------------------------------
# FOTOS (AJAX)
# -----------------------------------------------------------------------

class FotoUploadView(FotoBaseView):
    permission_required = PERM_FOTO_ADD

    def post(self, request, pk):
        arquivos = request.FILES.getlist('imagens')
        if not arquivos:
            return self.erro('Nenhuma imagem enviada.')

        legendas = request.POST.getlist('legendas')
        latitudes = request.POST.getlist('latitudes')
        longitudes = request.POST.getlist('longitudes')

        with transaction.atomic():
            relatorio = self.get_relatorio(pk, lock=True)
            if self.relatorio_bloqueado(relatorio):
                return self.erro('Relatório finalizado não aceita novas fotos.', 403)

            self._atualizar_dados_relatorio(request, relatorio)

            ultima_ordem = relatorio.fotos.aggregate(m=Max('ordem'))['m'] or 0
            criadas = []
            for i, arquivo in enumerate(arquivos):
                foto = FotoRelatorio.objects.create(
                    relatorio=relatorio,
                    imagem=arquivo,
                    legenda=legendas[i] if i < len(legendas) else '',
                    ordem=ultima_ordem + i + 1,
                    latitude=_coord(latitudes, i),
                    longitude=_coord(longitudes, i),
                )
                criadas.append({
                    'id': foto.id,
                    'url': foto.imagem.url,
                    'legenda': foto.legenda,
                    'ordem': foto.ordem,
                    'coordenadas': foto.coordenadas_formatadas,
                })

        return JsonResponse({'ok': True, 'fotos': criadas})

    def _atualizar_dados_relatorio(self, request, relatorio):
        user = request.user
        if not (is_admin(user) or user.has_perm(PERM_CHANGE)):
            return  # quem só adiciona fotos não altera o cabeçalho

        campos = []
        obra = request.POST.get('obra', '').strip()
        if obra:
            relatorio.obra_contrato = obra
            campos.append('obra_contrato')

        data_convertida = _parse_data(request.POST.get('data'))
        if data_convertida:
            relatorio.data = data_convertida
            campos.append('data')

        assunto = request.POST.get('assunto')
        if assunto is not None:
            relatorio.assunto = assunto.strip()
            campos.append('assunto')

        responsavel_id = request.POST.get('responsavel', '')
        if responsavel_id.isdigit():
            usuarios = User.objects.filter(pk=responsavel_id, is_active=True)
            if USER_TEM_FILIAL:
                usuarios = usuarios.filter(filial=relatorio.filial)
            usuario = usuarios.first()
            if usuario:
                relatorio.responsavel = usuario
                campos.append('responsavel')

        if campos:
            relatorio.save(update_fields=campos + ['updated_at'])


class FotoUpdateView(FotoBaseView):
    permission_required = PERM_FOTO_CHANGE

    def post(self, request, pk):
        foto = self.get_foto(pk)
        if self.relatorio_bloqueado(foto.relatorio):
            return self.erro(MSG_FINALIZADO, 403)

        campos = []
        if 'legenda' in request.POST:
            foto.legenda = request.POST['legenda'].strip()
            campos.append('legenda')
        try:
            foto.ordem = int(request.POST['ordem'])
            campos.append('ordem')
        except (KeyError, TypeError, ValueError):
            pass

        if campos:
            foto.save(update_fields=campos)
        return JsonResponse({'ok': True})


class FotoDeleteView(FotoBaseView):
    permission_required = PERM_FOTO_DELETE

    def post(self, request, pk):
        foto = self.get_foto(pk)
        if self.relatorio_bloqueado(foto.relatorio):
            return self.erro(MSG_FINALIZADO, 403)

        relatorio_pk = foto.relatorio_id
        public_id = getattr(foto.imagem, 'public_id', None)
        with transaction.atomic():
            foto.delete()
            if public_id:
                transaction.on_commit(lambda: _destruir_cloudinary(public_id))
        return JsonResponse({'ok': True, 'relatorio': relatorio_pk})


class FotoReorderView(FotoBaseView):
    """Recebe {'ordem': [3, 1, 2, ...]}."""
    permission_required = PERM_FOTO_CHANGE

    def post(self, request, pk):
        try:
            ids = [int(x) for x in json.loads(request.body).get('ordem', [])]
        except (ValueError, TypeError, AttributeError):
            return self.erro('Payload inválido.')

        with transaction.atomic():
            relatorio = self.get_relatorio(pk, lock=True)
            if self.relatorio_bloqueado(relatorio):
                return self.erro(MSG_FINALIZADO, 403)
            for i, foto_id in enumerate(ids, start=1):
                FotoRelatorio.objects.filter(pk=foto_id, relatorio=relatorio).update(ordem=i)
        return JsonResponse({'ok': True})


# -----------------------------------------------------------------------
# EXPORTAÇÃO — WORD e PDF
# -----------------------------------------------------------------------

class RelatorioExportDocxView(BaseRelatorioMixin, SingleObjectMixin, View):
    permission_required = PERM_VIEW
    http_method_names = ['get']

    def get(self, request, *args, **kwargs):
        relatorio = self.get_object()
        buffer = gerar_docx_relatorio(relatorio)
        response = HttpResponse(
            buffer.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        )
        response['Content-Disposition'] = (
            f'attachment; filename="relatorio_fotografico_{relatorio.pk}.docx"'
        )
        return response


class RelatorioExportPdfView(BaseRelatorioMixin, SingleObjectMixin, View):
    permission_required = PERM_VIEW
    http_method_names = ['get']

    def get(self, request, *args, **kwargs):
        relatorio = self.get_object()
        pdf_bytes = gerar_pdf_relatorio(relatorio, request=request)
        disposition = 'inline' if request.GET.get('inline') == '1' else 'attachment'
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = (
            f'{disposition}; filename="relatorio_fotografico_{relatorio.pk}.pdf"'
        )
        return response


def _filial_ativa_id(request):
    """Mesma lógica do ViewFilialScopedMixin: sessão primeiro, depois o usuário."""
    return (request.session.get('active_filial_id')   # ajuste para a chave real
            or getattr(request.user, 'filial_id', None))


@login_required
@permission_required(PERM_VIEW, raise_exception=True)
def dashboard(request):
    hoje = timezone.localdate()
    inicio_mes = hoje.replace(day=1)
    inicio_12m = (inicio_mes - timedelta(days=365)).replace(day=1)

    relatorios = escopo_filial(RelatorioFotografico.objects.all(), request)
    user = request.user
    if not (is_admin(user) or user.has_perm(PERM_VIEW_ALL)):
        relatorios = relatorios.filter(Q(responsavel=user) | Q(criado_por=user))
    fotos = FotoRelatorio.objects.filter(relatorio__in=relatorios)

    total_rel = relatorios.count()
    total_fotos = fotos.count()

    kpis = {
        'total_relatorios': total_rel,
        'relatorios_mes': relatorios.filter(created_at__date__gte=inicio_mes).count(),
        'total_fotos': total_fotos,
        'media_fotos': round(total_fotos / total_rel, 1) if total_rel else 0,
        'fotos_sem_descricao': fotos.filter(Q(legenda='') | Q(legenda__isnull=True)).count(),
        'relatorios_sem_foto': relatorios.annotate(n=Count('fotos')).filter(n=0).count(),
    }

    def _por_mes(qs, campo):
        rows = (qs.filter(**{f'{campo}__date__gte': inicio_12m})
                  .annotate(m=TruncMonth(campo)).values('m')
                  .annotate(n=Count('id')).order_by().values_list('m', 'n'))
        return {(m.date() if hasattr(m, 'date') else m): n for m, n in rows if m}

    por_mes = _por_mes(relatorios, 'created_at')
    fotos_mes = _por_mes(fotos, 'relatorio__created_at')

    meses, d = [], inicio_12m
    while d <= inicio_mes:
        meses.append(d)
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)

    por_resp = (relatorios.values('responsavel__first_name', 'responsavel__username')
                .annotate(n=Count('id')).order_by('-n')[:10])

    status_nomes = dict(RelatorioFotografico.STATUS_CHOICES)
    por_status = relatorios.values('status').annotate(n=Count('id')).order_by('status')

    graficos = {
        'meses': [m.strftime('%m/%Y') for m in meses],
        'rel_mes': [por_mes.get(m, 0) for m in meses],
        'fotos_mes': [fotos_mes.get(m, 0) for m in meses],
        'resp_labels': [r['responsavel__first_name'] or r['responsavel__username'] or '—'
                        for r in por_resp],
        'resp_dados': [r['n'] for r in por_resp],
        'status_labels': [status_nomes.get(s['status'], 'Sem status') for s in por_status],
        'status_dados': [s['n'] for s in por_status],
    }

    ultimos = (relatorios.select_related('responsavel')
               .annotate(qtd_fotos=Count('fotos'))
               .order_by('-created_at')[:5])

    return render(request, 'relatorio_fotografico/dashboard.html', {
        'kpis': kpis,
        'graficos_json': json.dumps(graficos),
        'ultimos': ultimos,
    })



