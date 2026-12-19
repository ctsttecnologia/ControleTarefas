# core/views.py
import mimetypes
from ntpath import join

from django.conf import settings
from django.db import close_old_connections
from django.shortcuts import redirect, render, get_object_or_404
from django.views import View
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden
from django.apps import apps
from django.views.generic import TemplateView
from prompt_toolkit.validation import ValidationError
from core.mixins import escopo_filial
from core.utils import get_filial_ativa, usuario_ve_todas_filiais
from usuario.models import Filial
import logging
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from django.db import transaction
from django.contrib.contenttypes.models import ContentType
from django.http import JsonResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.core.cache import cache
from .models import AssinavelMixin, TokenAssinaturaRemota
from django.db import close_old_connections, models
from django.core.exceptions import ValidationError 
from django.utils.http import url_has_allowed_host_and_scheme



logger = logging.getLogger(__name__)

def _redirect_seguro(request, fallback='/'):
    ref = request.META.get('HTTP_REFERER', '')
    if url_has_allowed_host_and_scheme(ref, {request.get_host()}, request.is_secure()):
        return redirect(ref)
    return redirect(fallback)

class HttpResponseTooManyRequests(HttpResponse):
    status_code = 429
class SecureFileDownloadView(LoginRequiredMixin, View):
    """
    Serve arquivos de FileFields de forma segura, passando sempre pelo storage
    do próprio campo (ex.: PrivateMediaStorage/Cloudinary authenticated).
    A URL do CDN nunca é exposta ao navegador.
    """

def _regra_documento(user, obj):
    return (
        user == obj.responsavel
        or user.is_staff
        or user.has_perm('documentos.pode_gerenciar_todos_documentos')
    )


# label_lower -> função(user, obj) -> bool
DOWNLOAD_RULES = {
    'documentos.documento': _regra_documento,
}

# label_lower -> permissão que remove o filtro de filial
GLOBAL_SCOPE_PERMS = {
    'documentos.documento': 'documentos.pode_gerenciar_todos_documentos',
}

INLINE_TYPES = {'application/pdf', 'image/jpeg', 'image/png', 'image/gif', 'image/webp'} # sem SVG

ALLOWED_MODELS = {'documentos.documento', 'departamento_pessoal.documento'}  # allowlist


class SecureFileDownloadView(LoginRequiredMixin, View):
    """
    Serve arquivos de FileFields pelo storage do próprio campo
    (ex.: PrivateMediaStorage/Cloudinary authenticated).
    A URL do CDN nunca é exposta ao navegador.
    """

    def _pode_baixar(self, user, obj, field):
        if user.is_superuser:
            return True

        if hasattr(obj, 'pode_baixar_arquivo'):
            return bool(obj.pode_baixar_arquivo(user, field))

        regra = DOWNLOAD_RULES.get(obj._meta.label_lower)
        if regra:
            return bool(regra(user, obj))

        m = obj._meta
        return user.has_perm(f'{m.app_label}.view_{m.model_name}')

    def _get_queryset(self, request, ModelClass):
        manager = ModelClass._default_manager
        perm = GLOBAL_SCOPE_PERMS.get(ModelClass._meta.label_lower)
        if request.user.is_superuser or (perm and request.user.has_perm(perm)):
            return manager.all_filiais() if hasattr(manager, 'all_filiais') else manager.all()
        if any(f.name == 'filial' for f in ModelClass._meta.fields):
            return escopo_filial(manager.all(), request)
        return manager.none()


    def get(self, request, app, model, pk, field):
        # 1. Model
        try:
            ModelClass = apps.get_model(app, model)
        except LookupError:
            raise Http404("Recurso não encontrado.")

        if ModelClass._meta.label_lower not in ALLOWED_MODELS:
            raise Http404

        # 2. Campo (só FileField de verdade)
        try:
            model_field = ModelClass._meta.get_field(field)
        except Exception:
            raise Http404("Campo não encontrado.")
        if not isinstance(model_field, models.FileField):
            raise Http404("Campo não encontrado.")

        # 3. Objeto (com escopo de filial)
        obj = get_object_or_404(self._get_queryset(request, ModelClass), pk=pk)

        file_field = getattr(obj, field)
        if not file_field:
            raise Http404("Nenhum arquivo associado.")

        # 4. Permissão
        if not self._pode_baixar(request.user, obj, field):
            logger.warning(
                "Download negado user_id=%s %s.%s pk=%s",
                request.user.pk, app, model, pk,
            )
            return HttpResponseForbidden("Você não tem permissão para acessar este arquivo.")

        # 5. Abre pelo storage do campo
        try:
            file_obj = file_field.open('rb')
        except FileNotFoundError:
            logger.warning("Arquivo ausente no storage: %s", file_field.name)
            raise Http404("Arquivo não encontrado no servidor.")
        except Exception:
            logger.exception("Falha ao abrir %s (%s.%s pk=%s)", file_field.name, app, model, pk)
            raise Http404("Erro ao acessar o arquivo.")

        # 6. Resposta
        filename = file_field.name.split('/')[-1]
        content_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
        response = FileResponse(
            file_obj, content_type=content_type,
            as_attachment=content_type not in INLINE_TYPES, filename=filename,
        )
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store'
        response['Content-Security-Policy'] = 'sandbox'
        return response


# ============================================================
# VIEWS DE SELEÇÃO DE FILIAL
# ============================================================

class SelecionarFilialView(LoginRequiredMixin, View):
    def post(self, request):
        fid = request.POST.get('filial_id')
        if fid == '0':
            if not usuario_ve_todas_filiais(request.user):
                return HttpResponseForbidden()
            request.session.pop('active_filial_id', None)
        else:
            permitidas = (Filial.objects.all() if usuario_ve_todas_filiais(request.user)
                          else request.user.filiais_permitidas.all())  # ajuste ao seu model
            filial = permitidas.filter(pk=fid).first()
            if not filial:
                messages.error(request, "Filial inválida.")
                return _redirect_seguro(request)
            request.session['active_filial_id'] = filial.id
        return _redirect_seguro(request)


# ============================================================
# VIEWS DE ERRO PERSONALIZADAS
# ============================================================

def error_400_view(request, exception=None):
    if not hasattr(request, 'user'):
        from django.contrib.auth.models import AnonymousUser
        request.user = AnonymousUser()
    return render(request, 'errors/400.html', status=400)


def error_403_view(request, exception=None):
    if not hasattr(request, 'user'):
        from django.contrib.auth.models import AnonymousUser
        request.user = AnonymousUser()
    return render(request, 'errors/403.html', status=403)


def error_404_view(request, exception=None):
    try:
        close_old_connections()
        return render(request, 'errors/404.html', status=404)
    except Exception:
        return HttpResponse(
            '<h1>404 - Página não encontrada</h1>',
            status=404,
            content_type='text/html',
        )


def error_500_view(request):
    try:
        close_old_connections()
        return render(request, 'errors/500.html', status=500)
    except Exception:
        # Fallback absoluto — sem template, sem DB
        return HttpResponse(
            '<h1>500 - Erro interno</h1>'
            '<p>O servidor encontrou um erro. Tente novamente em instantes.</p>',
            status=500,
            content_type='text/html',
        )


def error_503_view(request, exception=None):
    if not hasattr(request, 'user'):
        from django.contrib.auth.models import AnonymousUser
        request.user = AnonymousUser()
    return render(request, 'errors/503.html', status=503)

# ============================================================
#  VIEW MIXIN DE UPLOAD SEGURO
# ============================================================

class SecureUploadViewMixin(LoginRequiredMixin):
    """
    Mixin para views de upload.

    Uso:
        class LaudoCreateView(SecureUploadViewMixin, CreateView):
            UPLOAD_APP = 'ltcat'
            model = LaudoLTCAT
            form_class = LaudoForm
    """

    UPLOAD_APP = 'default'

    def form_valid(self, form):
        obj = form.save(commit=False)

        if hasattr(obj, 'uploaded_by'):
            obj.uploaded_by = self.request.user

        obj.save()
        form.save_m2m()

        logger.info(
            f'[UPLOAD][{self.UPLOAD_APP}] '
            f'Usuário: {self.request.user.username} | '
            f'Arquivo: {getattr(obj, "original_filename", "N/A")} | '
            f'Tamanho: {getattr(obj, "file_size", 0)} bytes'
        )

        messages.success(self.request, '✅ Arquivo enviado com sucesso!')
        return super().form_valid(form)

    def form_invalid(self, form):
        logger.warning(
            f'[UPLOAD FALHOU][{self.UPLOAD_APP}] '
            f'Usuário: {self.request.user.username} | '
            f'Erros: {form.errors.as_text()}'
        )
        messages.error(self.request, '❌ Erro no upload. Verifique o arquivo.')
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context.get('form')
        if form and hasattr(form, 'get_upload_config_display'):
            context['upload_config'] = form.get_upload_config_display()
        return context


@login_required
def sem_funcionario_view(request):
    """
    Tela amigável exibida quando o usuário autenticado tenta acessar
    um módulo que exige vínculo com Funcionario, mas não possui.
    """
    modulo = request.GET.get('modulo', '')
    return render(request, 'errors/sem_funcionario.html', {'modulo': modulo}, status=403)


class PoliticaPrivacidadeView(TemplateView):
    template_name = "core/politica_privacidade.html"

class PoliticaPrivacidadewebView(TemplateView):
    template_name = "core/politica_privacidade_web.html"


def _obter_token_valido(token):
    """Retorna o token_obj se existir e estiver válido, senão None."""
    token_obj = TokenAssinaturaRemota.objects.select_related('content_type').filter(token=token).first()
    if token_obj and token_obj.valido:
        return token_obj
    return None


@method_decorator(login_required, name='dispatch')
class GerarLinkAssinaturaView(LoginRequiredMixin, View):
    """
    Gera (ou reaproveita) um token de assinatura remota para qualquer objeto.
    Uso via URL: /core/assinatura-remota/gerar/<app_label>/<model_name>/<object_id>/
    """

    def post(self, request, app_label, model_name, object_id):
        content_type = get_object_or_404(ContentType, app_label=app_label, model=model_name)
        modelo = content_type.model_class()
        if not (hasattr(modelo, 'assinar_remotamente') and hasattr(modelo, 'dados_publicos_assinatura')):
            raise Http404
        if not request.user.has_perm(f'{app_label}.change_{model_name}'):
            return JsonResponse({'ok': False, 'erro': 'Sem permissão.'}, status=403)
        qs = modelo.objects.all()
        if not usuario_ve_todas_filiais(request.user) and hasattr(modelo, 'filial'):
            qs = qs.filter(filial=get_filial_ativa(request.user, request))
        objeto = get_object_or_404(escopo_filial(modelo._default_manager.all(), request)
                           if hasattr(modelo, 'filial') else modelo._default_manager.all(),
                           pk=object_id)

        TokenAssinaturaRemota.objects.filter(
            content_type=content_type, object_id=object_id,
            usado_em__isnull=True, revogado_em__isnull=True,
        ).update(revogado_em=timezone.now())

        token_obj = TokenAssinaturaRemota.gerar(objeto, usuario=request.user) 

        link = request.build_absolute_uri(
            reverse('core:assinatura_remota', kwargs={'token': str(token_obj.token)})
        )

        logger.info(
            f'[ASSINATURA REMOTA] Token gerado para {app_label}.{model_name} '
            f'(id={object_id}) por {request.user.username}'
        )

        return JsonResponse({
            'ok': True,
            'link': link,
            'expira_em': token_obj.expira_em.isoformat(),
            'dados': objeto.dados_publicos_assinatura(),
        })

def _client_ip(request):
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    return xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR', '')

def _rate_limit_excedido(request, prefixo, limite=15, janela=600):
    key = f'{prefixo}:{_client_ip(request)}'
    cache.add(key, 0, janela)
    try:
        return cache.incr(key) > limite
    except ValueError:
        return False


def _ctx(token, token_obj, objeto, erro=None):
    return {'token': token, 'dados': objeto.dados_publicos_assinatura(),
            'tipo_objeto': token_obj.content_type.model, 'erro': erro}

def _sem_cache(resp):
    resp['Referrer-Policy'] = 'no-referrer'
    resp['Cache-Control'] = 'no-store'
    return resp


class AssinaturaRemotaView(View):
    def get(self, request, token):
        if _rate_limit_excedido(request, 'assinatura_remota_get', limite=30):
            return HttpResponseTooManyRequests("Muitas tentativas. Aguarde.")
        token_obj = _obter_token_valido(token)
        if not token_obj or token_obj.conteudo is None:
            return render(request, 'core/assinatura_remota_erro.html', status=404)
        return _sem_cache(render(request, 'core/assinatura_remota_form.html',
                                 _ctx(token, token_obj, token_obj.conteudo)))

    def post(self, request, token):
        if _rate_limit_excedido(request, 'assinatura_remota_post', limite=10):
            return HttpResponseTooManyRequests("Muitas tentativas. Aguarde.")
        ip = _client_ip(request)
        form = 'core/assinatura_remota_form.html'

        try:
            with transaction.atomic():
                token_obj = (TokenAssinaturaRemota.objects.select_for_update()
                             .select_related('content_type').filter(token=token).first())
                if not token_obj or not token_obj.valido or token_obj.conteudo is None:
                    return render(request, 'core/assinatura_remota_erro.html', status=404)
                objeto = token_obj.conteudo

                if request.POST.get('consentimento_lgpd') != 'on':
                    return render(request, form, _ctx(token, token_obj, objeto,
                        'É necessário concordar com o tratamento dos dados (LGPD).'), status=400)
                if not objeto.pode_ser_assinado():
                    return render(request, form, _ctx(token, token_obj, objeto,
                        'Este registro já foi assinado.'), status=409)

                objeto.assinar_remotamente(post_data=request.POST,
                                           files_data=request.FILES, ip=ip)
                token_obj.marcar_utilizado(ip=ip)
        except ValidationError as e:
            return render(request, form, _ctx(token, token_obj, objeto,
                                              ' '.join(e.messages)), status=400)
        except Exception:
            logger.exception('[ASSINATURA REMOTA] Falha token_id=%s',
                             getattr(token_obj, 'pk', None))
            return render(request, 'core/assinatura_remota_erro.html', {
                'titulo': 'Erro ao processar assinatura',
                'mensagem': 'Ocorreu um erro inesperado. Tente novamente.',
            }, status=500)

        logger.info('[ASSINATURA REMOTA] Concluída token_id=%s ip=%s', token_obj.pk, ip)
        return _sem_cache(render(request, 'core/assinatura_remota_sucesso.html'))
