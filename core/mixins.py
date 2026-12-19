# core/mixins.py
import io
import os
import uuid
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import AccessMixin, PermissionRequiredMixin, LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.db import models
from django.db.models import Q, QuerySet
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from PIL import Image
from django.views import View
from core.magic_utils import get_mime_type

from core.utils import get_filial_ativa, usuario_ve_todas_filiais
from core.validators import SecureFileValidator
from usuario.models import Filial
from .forms import ChangeFilialForm
from django.core.exceptions import ObjectDoesNotExist
from core.exceptions import ForaDaFilialError



# =============================================================================
# == MIXINS DE PERMISSÃO E ESCOPO (ARQUITETURA DE 3 NÍVEIS)
# =============================================================================

def _redirect_seguro(request, fallback='/'):
    ref = request.META.get('HTTP_REFERER', '')
    if url_has_allowed_host_and_scheme(ref, {request.get_host()}, request.is_secure()):
        return redirect(ref)
    return redirect(fallback)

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

def escopo_filial(qs, request, field="filial", incluir_globais=False):
    """Fonte única de escopo por filial (CBV e FBV)."""
    from core.utils import get_filial_ativa, usuario_ve_todas_filiais
    filial = get_filial_ativa(request.user, request)
    if filial is not None:
        cond = Q(**{field: filial})
        if incluir_globais:
            cond |= Q(**{f"{field}__isnull": True})
        return qs.filter(cond)
    if usuario_ve_todas_filiais(request.user):
        return qs          # "Todas as filiais"
    return qs.none()


def get_object_filial(request, qs, field="filial", **lookup):
    """get_object_or_404 já respeitando a filial ativa."""
    from django.shortcuts import get_object_or_404
    if isinstance(qs, type):
        qs = qs.objects.all()
    return get_object_or_404(escopo_filial(qs, request, field), **lookup)

class AdminOrPermissionRequiredMixin(PermissionRequiredMixin):
    """Libera superusuário/administrador; senão exige permission_required."""

    def has_permission(self):
        user = self.request.user
        if user.is_authenticated and (
            user.is_superuser or getattr(user, 'is_administrador', False)
        ):
            return True
        return super().has_permission()

class SSTPermissionMixin(PermissionRequiredMixin):
    """
    NÍVEL 1 (Página):
    Mixin que herda do PermissionRequiredMixin do Django, customizando
    o comportamento em caso de falha de permissão (UX amigável).
    """

    def handle_no_permission(self):
        messages.error(self.request, "Você não tem permissão para acessar esta página.")
        return redirect('usuario:profile')


class AdminFilialScopedMixin:
    """
    NÍVEL 2 (Horizontal/Filial) - Para o Admin:
    Filtra o queryset chamando o método 'for_request(request)' 
    do manager do modelo, SE disponível.
    """

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if hasattr(qs, 'for_request'):
            return qs.for_request(request)
        return qs


class ViewFilialScopedMixin:
    """
    Mixin que filtra o queryset da view pela filial ativa do usuário.
    Usa core.utils.get_filial_ativa() como fonte única de verdade,
    garantindo consistência com todas as outras views/mixins do sistema.
    """

    filial_field = 'filial'
    filial_incluir_globais = False 

    def get_filial_ativa(self, request=None):
        request = request or getattr(self, "request", None)
        return get_filial_ativa(request.user, request) if request else None


    def get_queryset(self):
        return escopo_filial(
            super().get_queryset(), self.request,
            self.filial_field, self.filial_incluir_globais,
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.setdefault("filial_ativa", self.get_filial_ativa())
        return ctx


class TecnicoScopeMixin:
    tecnico_scope_lookup = None
    permission_view_all = None  # ex: 'gestao_riscos.view_all_cartaotag'
    _TECNICO_CACHE_ATTR = '_tecnico_group_cache'

    def _is_tecnico(self) -> bool:
        user = self.request.user
        if not hasattr(user, self._TECNICO_CACHE_ATTR):
            setattr(
                user,
                self._TECNICO_CACHE_ATTR,
                user.groups.filter(name='TÉCNICO').exists()
            )
        return getattr(user, self._TECNICO_CACHE_ATTR)

    def _pode_ver_todos(self) -> bool:
        from core.scope import escopo_total
        return escopo_total(self.request.user, self.permission_view_all)

    def get_queryset(self) -> QuerySet:
        queryset = super().get_queryset()
        return self.scope_tecnico_queryset(queryset)

    def scope_tecnico_queryset(self, queryset: QuerySet) -> QuerySet:
        if self._pode_ver_todos():
            return queryset
        if self.tecnico_scope_lookup:
            filter_kwargs = {self.tecnico_scope_lookup: self.request.user}
            return queryset.filter(**filter_kwargs).distinct()
        return queryset.none()

class TarefaPermissionMixin(AccessMixin):
    """
    Mixin de permissão a nível de objeto.
    Garante que o usuário logado seja o criador ou o responsável pela tarefa.
    """

    def get_queryset(self):
        qs = super().get_queryset()
        return qs.filter(
            Q(usuario=self.request.user) | Q(responsavel=self.request.user)
        ).distinct()


# =============================================================================
# == MIXIN DE PERMISSÃO POR APP
# =============================================================================

class AppPermissionMixin(PermissionRequiredMixin):
    """
    Mixin que verifica se o usuário tem pelo menos UMA permissão
    do app especificado. Superusers passam direto.

    Tolerante à presença (ou ausência) de LoginRequiredMixin na cadeia.
       Se o usuário não estiver autenticado, o handle_no_permission delega
       para o fluxo padrão do Django (redireciona para LOGIN_URL).

    Uso nas views:
        class MinhaView(AppPermissionMixin, ListView):
            app_label_required = 'ata_reuniao'

    Padrão Django (granular) também é suportado:
        class MinhaView(AppPermissionMixin, ListView):
            permission_required = 'ata_reuniao.view_atareuniao'

    Compatibilidade retroativa:
        class MinhaView(LoginRequiredMixin, AppPermissionMixin, ListView):
            ...  # continua funcionando
    """
    app_label_required = None
    permission_required = None
    raise_exception = False  # False = redireciona pro login; True = 403

    def get_permission_required(self):
        if self.permission_required:
            if isinstance(self.permission_required, str):
                return (self.permission_required,)
            return self.permission_required
        return ()

    def has_permission(self):
        user = self.request.user

        # Guard: anônimo nunca passa
        if not user.is_authenticated:
            return False

        if user.is_superuser:
            return True

        # 1. Permissão do app
        if self.app_label_required and not user.has_module_perms(self.app_label_required):
            return False

        # 2. Permissão específica da view (se definida)
        if self.permission_required:
            perms = (
                (self.permission_required,)
                if isinstance(self.permission_required, str)
                else self.permission_required
            )
            return user.has_perms(perms)

        if self.app_label_required:
            all_perms = user.get_all_permissions()
            return any(
                perm.startswith(f'{self.app_label_required}.')
                for perm in all_perms
            )

        # Defensive: alerta dev sobre configuração incompleta
        raise ImproperlyConfigured(
            f"{self.__class__.__name__} precisa definir "
            f"'app_label_required' ou 'permission_required'."
        )

    def get_permission_required(self):
        # Evita ImproperlyConfigured quando a view não define permission_required
        return super().get_permission_required() if self.permission_required else ()

    def handle_no_permission(self):
        """
        Tratamento de acesso negado:
        - Não autenticado → redireciona pro login (com next=)
        - Autenticado sem permissão → página 403 customizada
        """
        # Se NÃO está autenticado → redireciona pro login (comportamento padrão)
        if not self.request.user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(
                self.request.get_full_path(),
                settings.LOGIN_URL,
            )

        # Autenticado mas sem permissão → página 403 customizada
        return render(self.request, 'errors/acesso_negado.html', {
            'titulo': 'Acesso Negado',
            'mensagem': (
                'Você não possui permissão para acessar este módulo. '
                'Solicite acesso ao administrador do sistema.'
            ),
        }, status=403)


# =============================================================================
# == MIXINS UTILITÁRIOS
# =============================================================================

class FilialCreateMixin:
    """Atribui a filial ativa (fonte única: get_filial_ativa) ao novo objeto."""

    def form_valid(self, form):
        from django.db import IntegrityError, transaction
        from core.utils import get_filial_ativa

        filial = get_filial_ativa(self.request.user, self.request)
        if filial is None:
            messages.error(
                self.request,
                "Nenhuma filial selecionada. Por favor, escolha uma filial no menu superior."
            )
            raise PermissionDenied("Nenhuma filial selecionada para criação de objeto.")

        if hasattr(form.instance, "filial_id"):
            form.instance.filial = filial
        try:
            with transaction.atomic():
                response = super().form_valid(form)
        except IntegrityError:
            form.add_error(None, "Já existe um registro com estes dados nesta filial.")
            return self.form_invalid(form)

        if not getattr(self, "success_message", None):
            messages.success(
                self.request,
                f"{self.model._meta.verbose_name.capitalize()} criado(a) com sucesso."
            )
        return response



class ChangeFilialAdminMixin:
    """
    Ação de Admin para trocar a filial de objetos em lote.
    """
    actions = ['change_filial_action']

    def change_filial_action(self, request, queryset):
        if not request.user.is_superuser:
            self.message_user(
                request,
                "Apenas superusuários podem mover itens entre filiais.",
                level=messages.ERROR
            )
            return None

        form = None
        if 'post' in request.POST:
            form = ChangeFilialForm(request.POST)

            if form.is_valid():
                nova_filial = form.cleaned_data['filial']
                ids_selecionados_str = form.cleaned_data['selected_ids']

                try:
                    ids_selecionados = [int(pk) for pk in ids_selecionados_str.split(',')]
                except (ValueError, TypeError):
                    self.message_user(request, "Erro: IDs de seleção inválidos.", messages.ERROR)
                    return None

                queryset_para_atualizar = self.model.objects.filter(pk__in=ids_selecionados)
                contador = 0
                for obj in queryset_para_atualizar:
                    obj.filial = nova_filial
                    obj.save()
                    contador += 1

                nome_filial = nova_filial.nome if nova_filial else "Global (Sem Filial)"
                self.message_user(
                    request,
                    f"{contador} item(ns) foram movidos com sucesso para a filial: {nome_filial}.",
                    messages.SUCCESS
                )
                return None

        if not form:
            ids_selecionados = ','.join(str(pk) for pk in queryset.values_list('pk', flat=True))
            form = ChangeFilialForm(initial={'selected_ids': ids_selecionados})

        contexto = {
            'opts': self.model._meta,
            'queryset': queryset,
            'form': form,
            'title': "Alterar Filial"
        }
        return render(request, 'admin/actions/change_filial_intermediate.html', contexto)

    change_filial_action.short_description = "Alterar filial dos itens selecionados"


class RequireActiveFilialMixin:
    """
    Garante que há uma filial ativa antes de executar a view,
    e disponibiliza a instância em `request.filial_ativa`.

    Delega para `core.utils.get_filial_ativa()` — a MESMA fonte de
    verdade usada por `ViewFilialScopedMixin` — evitando qualquer
    divergência de chave de sessão entre mixins.
    """
    active_filial_redirect_url = 'usuario:profile'
    active_filial_message = (
        "Selecione uma filial ativa no menu superior antes de continuar."
    )

    def dispatch(self, request, *args, **kwargs):
        from core.utils import get_filial_ativa, usuario_ve_todas_filiais

        filial = get_filial_ativa(request.user, request)
        request.filial_ativa = filial

        if filial is None and not usuario_ve_todas_filiais(request.user):
            messages.warning(request, self.active_filial_message)
            return redirect(self.active_filial_redirect_url)

        return super().dispatch(request, *args, **kwargs)

class AtividadeLogMixin:
    """
    Mixin para criar logs de atividade para Ferramentas ou Malas.
    """

    def _log_atividade(self, ferramenta=None, tipo=None, descricao="", mala=None):
        # Validação: precisa de ferramenta OU mala
        if ferramenta is None and mala is None:
            raise ValueError("_log_atividade requer 'ferramenta' ou 'mala'.")

        item = ferramenta if ferramenta is not None else mala

        # Validação: item precisa ter atributo 'filial' (proteção contra args trocados)
        if not hasattr(item, 'filial'):
            raise TypeError(
                f"_log_atividade recebeu item inválido: {item!r} "
                f"({type(item).__name__}). Esperado objeto com atributo 'filial'."
            )

        if tipo is None:
            raise ValueError("_log_atividade requer 'tipo'.")

        if not hasattr(self, 'request') or not hasattr(self.request, 'user'):
            raise TypeError(
                f"O {self.__class__.__name__} deve ter acesso ao 'request.user' para logar atividades."
            )

        # Import lazy — evita circular import
        from ferramentas.models import Atividade

        Atividade.objects.create(
            ferramenta=ferramenta,
            mala=mala,
            filial=item.filial,
            tipo_atividade=tipo,
            descricao=descricao,
            usuario=self.request.user,
        )


class HTMXModalFormMixin:
    """
    Mixin para adaptar CreateView e UpdateView para funcionar com modais HTMX.
    """

    def get_template_names(self):
        if self.request.htmx:
            templates = super().get_template_names()
            if templates:
                base, ext = templates[0].rsplit('.', 1)
                return [f"{base}_partial.{ext}"]
        return super().get_template_names()

    def form_valid(self, form):
        response = super().form_valid(form)

        if self.request.htmx:
            htmx_response = HttpResponse(status=204)
            htmx_response['HX-Redirect'] = response.url
            return htmx_response

        return response


# =============================================================================
# == MIXIN DE ACESSO A TAREFAS
# =============================================================================

class TarefaAccessMixin:
    """Acesso a tarefa: delega à regra única em tarefas/permissions.py."""

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        if not self.user_can_access(self.request.user, obj):
            raise PermissionDenied('Você não tem permissão para acessar esta tarefa.')
        return obj

    @staticmethod
    def user_can_access(user, tarefa):
        from tarefas import permissions as perms   # import lazy (evita circular)
        return perms.can_view(user, tarefa)

    @staticmethod
    def user_can_edit(user, tarefa):
        from tarefas import permissions as perms
        return perms.can_edit(user, tarefa)


# =============================================================================
# == MIXIN DE UPLOAD SEGURO PARA MODELS
# =============================================================================

class UploadPath:
    """
    Callable serializável para upload_to.
    O Django consegue serializar classes com deconstruct().
    """
    def __init__(self, app_name):
        self.app_name = app_name

    def __call__(self, instance, filename):
        ext = os.path.splitext(filename)[1].lower()
        safe_name = f"{uuid.uuid4().hex}{ext}"
        return f"{self.app_name}/{safe_name}"

    def deconstruct(self):
        return (
            'core.mixins.UploadPath',
            (self.app_name,),
            {},
        )


def make_upload_path(app_name):
    """
    Retorna um callable serializável para upload_to.

    Uso no model:
        arquivo = models.FileField(upload_to=make_upload_path('ltcat_anexos'))
    """
    return UploadPath(app_name)


def _sanitize_image(uploaded_file):
    """
    Re-salva a imagem para remover metadados (EXIF) e payloads maliciosos.
    Retorna o arquivo limpo ou o original se não for imagem válida.
    """
    try:
        # 1ª passada: verificar integridade
        img = Image.open(uploaded_file)
        img.verify()

        # verify() invalida o objeto — precisa reabrir
        uploaded_file.seek(0)
        img = Image.open(uploaded_file)

        img_format = img.format or "PNG"

        # JPEG não suporta RGBA/LA/P — converte pra RGB
        if img_format.upper() == "JPEG" and img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGB")

        # Re-salva SEM metadados
        output = io.BytesIO()
        img.save(output, format=img_format, exif=b'')  # força remoção
        output.seek(0)

        return InMemoryUploadedFile(
            file=output,
            field_name=getattr(uploaded_file, 'field_name', 'file'),
            name=uploaded_file.name,
            content_type=getattr(uploaded_file, 'content_type', f'image/{img_format.lower()}'),
            size=output.getbuffer().nbytes,
            charset=None,
        )
    except Exception:
        # Se não for imagem válida, retorna o original intacto
        try:
            uploaded_file.seek(0)
        except Exception:
            pass
        return uploaded_file


# Alias público
sanitize_image = _sanitize_image

def _sanitize_pdf(uploaded_file):
    """
    Re-escreve o PDF removendo:
    - Metadados (autor, software, histórico)
    - JavaScript embutido
    - Ações automáticas (OpenAction, AA)
    - Arquivos incorporados (EmbeddedFiles)
    - Formulários XFA

    Retorna o arquivo limpo ou o original se não for PDF válido.
    """
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import NameObject
    except ImportError:
        # pypdf não instalado — retorna original
        try:
            uploaded_file.seek(0)
        except Exception:
            pass
        return uploaded_file

    try:
        uploaded_file.seek(0)
        reader = PdfReader(uploaded_file, strict=False)

        # PDFs criptografados: tenta abrir com senha vazia
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):
                    # Não conseguiu descriptografar → retorna original
                    uploaded_file.seek(0)
                    return uploaded_file
            except Exception:
                uploaded_file.seek(0)
                return uploaded_file

        writer = PdfWriter()

        # Copia APENAS as páginas (sem estruturas do documento-raiz suspeitas)
        for page in reader.pages:
            # Remove ações de página (AA = Additional Actions)
            if NameObject("/AA") in page:
                del page[NameObject("/AA")]
            # Remove anotações de JavaScript
            if NameObject("/Annots") in page:
                seguras = []
                for ref in page[NameObject("/Annots")]:
                    try:
                        annot = ref.get_object()
                        tem_js = False
                        for chave in ("/A", "/AA"):
                            acao = annot.get(chave)
                            if acao is not None:
                                acao = acao.get_object()
                                if "/JavaScript" in str(acao):
                                    tem_js = True
                                    break
                        if not tem_js:
                            seguras.append(ref)
                    except Exception:
                        continue
                page[NameObject("/Annots")] = seguras

            writer.add_page(page)

        # Garante que o writer não herde catálogo malicioso
        # (OpenAction, Names/JavaScript, Names/EmbeddedFiles, AcroForm/XFA)
        root = writer._root_object
        for key in ("/OpenAction", "/AA", "/Names", "/AcroForm", "/JavaScript"):
            name = NameObject(key)
            if name in root:
                del root[name]

        output = io.BytesIO()
        writer.write(output)
        output.seek(0)

        return InMemoryUploadedFile(
            file=output,
            field_name=getattr(uploaded_file, 'field_name', 'file'),
            name=uploaded_file.name,
            content_type='application/pdf',
            size=output.getbuffer().nbytes,
            charset=None,
        )
    except Exception:
        # Se algo falhar na sanitização, retorna o original intacto
        # (o validator já validou que é PDF legítimo)
        try:
            uploaded_file.seek(0)
        except Exception:
            pass
        return uploaded_file


# Alias público
sanitize_pdf = _sanitize_pdf


class SecureUploadMixin(models.Model):
    """
    Mixin abstrato para upload seguro com sanitização automática de imagens.

    Uso para models NOVOS que precisam de upload como funcionalidade principal:
        class MaterialTreinamento(SecureUploadMixin):
            UPLOAD_APP = 'treinamentos'
            titulo = models.CharField(max_length=200)

    ⚠️ NÃO use se o model já herda de BaseModel ou outro abstract.
       Nesses casos, use diretamente nos campos:
        arquivo = models.FileField(
            upload_to=make_upload_path('app_name'),
            validators=[SecureFileValidator('app_name')],
        )
    """

    UPLOAD_APP = 'default'

    original_filename = models.CharField(
        max_length=255,
        verbose_name='Nome original',
        editable=False,
        default='',
    )
    file = models.FileField(
        upload_to='uploads/',
        verbose_name='Arquivo',
    )
    file_size = models.PositiveIntegerField(
        verbose_name='Tamanho (bytes)',
        editable=False,
        default=0,
    )
    mime_type = models.CharField(
        max_length=100,
        verbose_name='Tipo MIME',
        editable=False,
        default='',
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name='Enviado por',
        related_name='%(app_label)s_%(class)s_uploads',
    )
    uploaded_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Data de envio',
    )

    class Meta:
        abstract = True
        ordering = ['-uploaded_at']

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        app = getattr(cls, 'UPLOAD_APP', 'default')

        for field in cls._meta.local_fields:
            if field.name == 'file' and isinstance(field, models.FileField):
                field.upload_to = make_upload_path(app)
                field.validators = [SecureFileValidator(app)]

    def _is_new_upload(self):
        """Upload novo, em memória ou em arquivo temporário (> 20 MB)."""
        return bool(self.file) and not getattr(self.file, '_committed', True)
    
    def save(self, *args, **kwargs):
        if self.file and self._is_new_upload():
            uploaded = self.file.file
            content_type = getattr(uploaded, 'content_type', '') or ''

            # ✅ Sanitização por tipo de arquivo
            try:
                if content_type.startswith('image/'):
                    self.file.file = _sanitize_image(uploaded)
                elif content_type == 'application/pdf':
                    self.file.file = _sanitize_pdf(uploaded)
            except Exception:
                # Se sanitização falhar, deixa passar (validator já checou)
                pass

            # Captura nome original
            if not self.original_filename:
                self.original_filename = os.path.basename(
                    getattr(self.file, 'name', '') or ''
                )

            # Captura tamanho (pode ter mudado após sanitização)
            try:
                self.file_size = self.file.size
            except Exception:
                self.file_size = 0

            # Captura MIME type
            if not self.mime_type:
                try:
                    self.mime_type = get_mime_type(self.file)
                except Exception:
                    self.mime_type = content_type or 'application/octet-stream'

        super().save(*args, **kwargs)


    def __str__(self):
        return f"{self.original_filename} ({self.get_size_display()})"

    def get_size_display(self):
        if self.file_size < 1024:
            return f"{self.file_size} B"
        elif self.file_size < 1024 * 1024:
            return f"{self.file_size / 1024:.1f} KB"
        return f"{self.file_size / (1024 * 1024):.1f} MB"

    @property
    def is_image(self):
        return self.mime_type.startswith('image/')

    @property
    def is_pdf(self):
        return self.mime_type == 'application/pdf'


class FuncionarioRequiredMixin(LoginRequiredMixin):
    """
    Garante que o usuário autenticado possua um Funcionario vinculado.

    Exceções (não precisam de Funcionario):
        - Superusers
        - Usuários com permissão 'departamento_pessoal.view_all_departamento_pessoal' (RH),
          pois precisam acessar o módulo justamente para fazer vínculos de outros usuários.

    - Usuários comuns sem Funcionario → tela amigável (usuario:pendente_vinculo)
    - Salva o funcionario em request.funcionario para uso posterior
    """

    modulo_nome = ''

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)

        user = request.user

        # Superuser ou RH global → bypass
        if user.is_superuser or user.has_perm('departamento_pessoal.view_all_departamento_pessoal'):
            request.funcionario = getattr(user, 'funcionario', None)
            return super().dispatch(request, *args, **kwargs)

        try:
            request.funcionario = user.funcionario
        except ObjectDoesNotExist:
            return self._redirect_sem_funcionario(request)

        return super().dispatch(request, *args, **kwargs)

    def _redirect_sem_funcionario(self, request):
        messages.warning(
            request,
            "Seu usuário ainda não possui funcionário vinculado. "
            "Entre em contato com o Departamento Pessoal."
        )
        return redirect('usuario:pendente_vinculo')


# =============================================================================
# == MIXIN DE ACESSO AO MONITORAMENTO
# =============================================================================

class MonitoramentoAccessMixin(UserPassesTestMixin):
    """
    Mixin que garante acesso ao painel de monitoramento.
    Acesso: superuser ou membros do grupo 'Administrador'.
    """

    raise_exception = False  # redireciona para login em vez de 403

    def test_func(self):
        return self.user_can_monitor(self.request.user)

    @staticmethod
    def user_can_monitor(user):
        if not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return user.groups.filter(name='Administrador').exists()



class SolicitacaoFilialGuardMixin:
    """
    Captura SolicitacaoForaDaFilialError levantada por _get_sol_seguro()
    e redireciona o usuário com uma mensagem amigável, em vez de
    estourar erro 500.

    ⚠️ Importante:
    - Deve vir ANTES de View na ordem de herança (MRO), para que o
      dispatch deste mixin envolva o dispatch real da view.
    - Funciona tanto para GET quanto POST, pois envolve o dispatch().

    Uso:
        class SolicitacaoCotacaoView(
            LoginRequiredMixin, AppPermissionMixin,
            SolicitacaoFilialGuardMixin, View,
        ):
            ...
    """

    redirect_url_name = 'suprimentos:solicitacao_list'

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except ForaDaFilialError:
            messages.warning(request, "Este registro pertence a outra filial. "
                                      "Troque de filial na barra superior.")
            return redirect(self.redirect_url_name)

