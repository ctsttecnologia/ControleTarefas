
# ferramentas/models.py
from decimal import Decimal

from django.core.exceptions import ValidationError
from core.models import AssinavelMixin, TokenAssinaturaRemota
import departamento_pessoal
from suprimentos.models import PedidoCompra
#from suprimentos.PedidoCompra import PedidoCompra
from usuario.models import Filial
import qrcode
from io import BytesIO
from django.conf import settings
from django.core.files import File
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from core.managers import FilialQuerySet, FilialManager
from departamento_pessoal.models import Funcionario
from django.core.files.storage import default_storage



def raw_storage():
    if getattr(settings, "IS_DEVELOPMENT", False):
        return default_storage
    from cloudinary_storage.storage import RawMediaCloudinaryStorage
    return RawMediaCloudinaryStorage()


class QRCodeMixin(models.Model):
    """Gera o QR e o refaz se o código mudar."""
    QR_PREFIX = "qr_code"

    class Meta:
        abstract = True

    @classmethod
    def from_db(cls, db, field_names, values):
        inst = super().from_db(db, field_names, values)
        inst._codigo_original = inst.__dict__.get("codigo_identificacao")
        return inst

    def qr_payload(self):
        raise NotImplementedError

    def _atualizar_qr(self):
        mudou = getattr(self, "_codigo_original", None) not in (None, self.codigo_identificacao)
        if not self.codigo_identificacao or (self.qr_code and not mudou):
            return
        if self.qr_code and mudou:
            self.qr_code.delete(save=False)
        qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_L,
                           box_size=10, border=4)
        qr.add_data(self.qr_payload())
        qr.make(fit=True)
        buf = BytesIO()
        qr.make_image(fill_color="black", back_color="white").save(buf, "PNG")
        buf.seek(0)
        self.qr_code.save(f"{self.QR_PREFIX}-{self.codigo_identificacao}.png", File(buf), save=False)
        self._codigo_original = self.codigo_identificacao


class FerramentaQuerySet(FilialQuerySet):
    def ativas(self):
        return self.exclude(status__in=Ferramenta.STATUS_BAIXADOS)

    def disponiveis(self):
        return (self.filter(status=Ferramenta.Status.DISPONIVEL)
                .exclude(mala__status=MalaFerramentas.Status.EM_USO))

    def em_uso(self):
        return self.filter(Q(status=Ferramenta.Status.EM_USO) |
                           Q(mala__status=MalaFerramentas.Status.EM_USO))

    def com_qr_code(self):
        return self.exclude(Q(qr_code__isnull=True) | Q(qr_code=""))

    def sem_qr_code(self):
        return self.filter(Q(qr_code__isnull=True) | Q(qr_code=""))

    def ferramentas_disponiveis_para_mala(self, mala_instance_pk=None):
        q = Q(mala__isnull=True)
        if mala_instance_pk:
            q |= Q(mala__pk=mala_instance_pk)
        return self.filter(q).ativas()


class FerramentaManager(FilialManager.from_queryset(FerramentaQuerySet)):
    """Preserva o filtro de filial do FilialManager."""

# =============================================================================
# QUERYSETS E MANAGERS CUSTOMIZADOS
# =============================================================================

class FerramentaQuerySet(FilialQuerySet):
    """QuerySet customizado com métodos de negócio para Ferramentas."""

    def ativas(self):
        """Exclui ferramentas descartadas."""
        return self.exclude(status=Ferramenta.Status.DESCARTADA)

    def disponiveis(self):
        """Ferramentas prontas para retirada (considera status da mala)."""
        em_uso_ou_manutencao = (
            Q(status=Ferramenta.Status.EM_USO) |
            Q(status=Ferramenta.Status.EM_MANUTENCAO) |
            Q(status=Ferramenta.Status.DESCARTADA) |
            Q(mala__status=MalaFerramentas.Status.EM_USO)
        )
        return self.exclude(em_uso_ou_manutencao)

    def em_uso(self):
        """Ferramentas em uso direto ou via mala."""
        return self.filter(
            Q(status=Ferramenta.Status.EM_USO) |
            Q(mala__status=MalaFerramentas.Status.EM_USO)
        )

    def com_qr_code(self):
        """Ferramentas que possuem QR Code gerado."""
        return self.filter(qr_code__isnull=False).exclude(qr_code='')

    def sem_qr_code(self):
        """Ferramentas que ainda não possuem QR Code."""
        return self.filter(Q(qr_code__isnull=True) | Q(qr_code=''))

    def ferramentas_disponiveis_para_mala(self, mala_instance_pk=None):
        """Ferramentas sem mala ou da mala atual (para edição)."""
        sem_mala = Q(mala__isnull=True)
        if mala_instance_pk:
            return self.filter(sem_mala | Q(mala__pk=mala_instance_pk)).distinct()
        return self.filter(sem_mala).distinct()


class FerramentaManager(FilialManager.from_queryset(FerramentaQuerySet)):
    """Manager que usa o FerramentaQuerySet."""
    pass
    def get_queryset(self):
        return FerramentaQuerySet(self.model, using=self._db)

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")
        return getattr(self.get_queryset(), name)


# =============================================================================
# MALA DE FERRAMENTAS
# =============================================================================

class MalaFerramentas(models.Model):
    QR_PREFIX = "qr_code_mala"

    class Status(models.TextChoices):
        DISPONIVEL = 'disponivel', 'Disponível'
        EM_USO = 'em_uso', 'Em Uso'

    nome = models.CharField(max_length=100, verbose_name="Nome da Mala/Kit")
    codigo_identificacao = models.CharField(
        max_length=50, unique=True,
        verbose_name="Código de Identificação"
    )
    localizacao_padrao = models.CharField(max_length=100, verbose_name="Localização Padrão")
    status = models.CharField(
        max_length=20, choices=Status.choices,
        default=Status.DISPONIVEL, db_index=True
    )
    qr_code = models.ImageField(
        upload_to='qrcodes/malas/', blank=True,
        verbose_name="QR Code da Mala"
    )
    filial = models.ForeignKey(
        Filial, on_delete=models.PROTECT,
        related_name='malas_ferramentas'
    )

    objects = FilialManager()

    class Meta:
        verbose_name = "Mala de Ferramentas"
        verbose_name_plural = "Malas de Ferramentas"
        ordering = ['nome']
        permissions = [
            ("retirar_mala", "Pode realizar retirada de mala"),
            ("devolver_mala", "Pode realizar devolução de mala"),
        ]

    def __str__(self):
        return f"{self.nome} ({self.codigo_identificacao})"

    def get_absolute_url(self):
        return reverse('ferramentas:mala_detail', kwargs={'pk': self.pk})

    @property
    def esta_disponivel(self):
        return self.status == self.Status.DISPONIVEL

    def qr_payload(self):
        return f"MALA_ID:{self.codigo_identificacao}"

    @property
    def quantidade(self):
        return self.itens.count()

    def save(self, *args, **kwargs):
        self._atualizar_qr()
        super().save(*args, **kwargs)

    def _gerar_qr_code(self, data, prefix='qr_code'):
        """Gera QR Code e salva no campo qr_code."""
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10, border=4
        )
        qr.add_data(data)
        qr.make(fit=True)
        qr_img = qr.make_image(fill_color="black", back_color="white")

        buffer = BytesIO()
        qr_img.save(buffer, 'PNG')
        buffer.seek(0)

        fname = f'{prefix}-{self.codigo_identificacao}.png'
        self.qr_code.save(fname, File(buffer), save=False)


# =============================================================================
# FERRAMENTA
# =============================================================================

class Ferramenta(QRCodeMixin):
    class Status(models.TextChoices):
        DISPONIVEL = "disponivel", "Disponível"
        EM_USO = "em_uso", "Em Uso"
        EM_MANUTENCAO = "em_manutencao", "Em Manutenção"
        PENDENTE_PATRIMONIO = "pendente_patrimonio", "Pendente de Patrimônio"
        AVARIADA = "avariada", "Avariada"
        EXTRAVIADA = "extraviada", "Extraviada"
        DESCARTADA = "descartada", "Descartada"

    STATUS_BAIXADOS = (Status.DESCARTADA, Status.EXTRAVIADA)

    # Identificação
    nome = models.CharField(max_length=100, verbose_name="Nome da Ferramenta")
    patrimonio = models.CharField(
        max_length=50, unique=True, blank=True, null=True,
        verbose_name="Nº de Patrimônio"
    )
    codigo_identificacao = models.CharField(
        max_length=50, unique=True,
        verbose_name="Código de Identificação (Série/QR)"
    )
    # Especificações técnicas
    fabricante_marca = models.CharField(max_length=50, blank=True, null=True, verbose_name="Fabricante/Marca")
    modelo = models.CharField(max_length=50, blank=True, null=True, verbose_name="Modelo")
    serie = models.CharField(max_length=50, blank=True, null=True, verbose_name="Série")
    tamanho_polegadas = models.CharField(max_length=20, blank=True, null=True, verbose_name="Tamanho/Polegada")
    numero_laudo_tecnico = models.CharField(max_length=20, blank=True, null=True, verbose_name="Nº Laudo Técnico")

    localizacao_padrao = models.CharField(
        max_length=100, verbose_name="Localização Padrão",
        help_text="Ex: Armário A, Gaveta 3"
    )
    status = models.CharField(
        max_length=20, choices=Status.choices,
        default=Status.DISPONIVEL, verbose_name="Status Interno",
        db_index=True
    )

    # Datas
    data_aquisicao = models.DateField(verbose_name="Data de Aquisição")
    data_descarte = models.DateField(blank=True, null=True, verbose_name="Data de Descarte")

    # Texto livre
    observacoes = models.TextField(blank=True, null=True)

    # Arquivos
    qr_code = models.ImageField(upload_to='qrcodes/ferramentas/', blank=True, verbose_name="QR Code")

    # Relacionamentos
    filial = models.ForeignKey(
        Filial, on_delete=models.PROTECT,
        related_name='ferramentas', null=True
    )
    pedido_compra_origem = models.ForeignKey(PedidoCompra, on_delete=models.SET_NULL, null=True, blank=True)
    
    fornecedor = models.ForeignKey(
        'suprimentos.Parceiro', on_delete=models.SET_NULL,
        related_name='ferramentas_fornecidas',
        null=True, blank=True,
        verbose_name="Fornecedor Principal"
    )
    mala = models.ForeignKey(
        MalaFerramentas, on_delete=models.SET_NULL,
        related_name='itens',
        null=True, blank=True,
        verbose_name="Mala de Ferramentas"
    )
    quantidade = models.PositiveIntegerField(default=0, verbose_name="Quantidade (obsoleto)")
    material = models.ForeignKey("suprimentos.Material", on_delete=models.PROTECT,
                                 null=True, blank=True, related_name="ferramentas",
                                 limit_choices_to={"classificacao": "FERRAMENTA",
                                                   "controle": "PATRIMONIO"})
    item_pedido_compra = models.ForeignKey("suprimentos.ItemPedidoCompra",
                                           on_delete=models.PROTECT, null=True, blank=True,
                                           related_name="ferramentas_geradas")
    valor_aquisicao = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    pedido_compra_origem = models.ForeignKey("suprimentos.PedidoCompra",
                                             on_delete=models.SET_NULL, null=True, blank=True)

    objects = FerramentaManager()

    class Meta:
        verbose_name = "Ferramenta"
        verbose_name_plural = "Ferramentas"
        ordering = ['nome']
        indexes = [
            models.Index(fields=['status', 'filial'], name='idx_ferramenta_status_filial'),
            models.Index(fields=['codigo_identificacao'], name='idx_ferramenta_codigo'),
        ]
        permissions = [
            ("retirar_ferramenta", "Pode realizar retirada de ferramenta"),
            ("devolver_ferramenta", "Pode realizar devolução de ferramenta"),
        ]
        
    def __str__(self):
        identificador = self.patrimonio or self.codigo_identificacao
        return f"{self.nome} ({identificador})"

    def get_absolute_url(self):
        return reverse('ferramentas:ferramenta_detail', kwargs={'pk': self.pk})

    def get_scan_url(self):
        return reverse('ferramentas:resultado_scan', kwargs={'codigo_identificacao': self.codigo_identificacao})

    # --- Properties de status ---

    @property
    def status_efetivo(self):
        """Calcula o status real considerando mala e manutenção."""
        if self.status in (self.Status.DESCARTADA, self.Status.EM_MANUTENCAO):
            return self.status
        if self.mala and self.mala.status == MalaFerramentas.Status.EM_USO:
            return self.Status.EM_USO
        return self.status

    @property
    def get_status_efetivo_display(self):
        return dict(self.Status.choices).get(self.status_efetivo, self.status_efetivo)

    @property
    def esta_disponivel_para_retirada(self):
        return self.status_efetivo == self.Status.DISPONIVEL

    @property
    def esta_emprestada(self):
        return self.status_efetivo == self.Status.EM_USO

    @property
    def termo_ativo(self):
        """Retorna o termo de responsabilidade ativo, se houver."""
        if self.esta_emprestada:
            mov = self.movimentacoes.filter(data_devolucao__isnull=True).select_related('termo_responsabilidade').first()
            if mov and mov.termo_responsabilidade:
                return mov.termo_responsabilidade
        return None

    # --- Save com geração de QR Code ---

    def qr_payload(self):
        url = self.get_scan_url()
        return f"{getattr(settings, 'SITE_URL', '')}{url}"

    def save(self, *args, **kwargs):
        self._atualizar_qr()
        super().save(*args, **kwargs)

    
# =============================================================================
# ATIVIDADE (LOG)
# =============================================================================

class Atividade(models.Model):
    """Registro de atividades/eventos sobre ferramentas e malas."""

    class TipoAtividade(models.TextChoices):
        CRIACAO = 'criacao', 'Criação do Registro'
        ALTERACAO = 'alteracao', 'Alteração de Dados'
        RETIRADA = 'retirada', 'Retirada'
        DEVOLUCAO = 'devolucao', 'Devolução'
        MANUTENCAO_INICIO = 'manutencao_inicio', 'Início da Manutenção'
        MANUTENCAO_FIM = 'manutencao_fim', 'Fim da Manutenção'
        DESCARTE = 'descarte', 'Descarte/Inativação'

    ferramenta = models.ForeignKey(
        Ferramenta, on_delete=models.CASCADE,
        related_name='atividades', null=True, blank=True
    )
    mala = models.ForeignKey(
        MalaFerramentas, on_delete=models.CASCADE,
        related_name='atividades', null=True, blank=True
    )
    tipo_atividade = models.CharField(max_length=20, choices=TipoAtividade.choices, db_index=True)
    descricao = models.CharField(max_length=255, help_text="Detalhes do evento.")
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Usuário Responsável"
    )
    timestamp = models.DateTimeField(auto_now_add=True, verbose_name="Data e Hora", db_index=True)
    filial = models.ForeignKey(
        Filial, on_delete=models.PROTECT,
        related_name='atividades_ferramentas', null=True
    )

    objects = FilialManager()

    class Meta:
        verbose_name = "Registro de Atividade"
        verbose_name_plural = "Registros de Atividades"
        ordering = ['-timestamp']

    def __str__(self):
        item = self.ferramenta or self.mala or "Sistema"
        return f"{self.get_tipo_atividade_display()} em {item}"

    @property
    def item_afetado(self):
        return self.ferramenta or self.mala


# =============================================================================
# MOVIMENTAÇÃO
# =============================================================================

class Movimentacao(models.Model):
    """Registro de retirada/devolução de ferramentas e malas."""

    class TipoUso(models.TextChoices):
        VOLANTE = 'volante', 'Volante/Diária'
        PERMANENTE = 'permanente', 'Permanente'

    # Item movimentado (um ou outro)
    ferramenta = models.ForeignKey(
        Ferramenta, on_delete=models.PROTECT,
        related_name="movimentacoes", null=True, blank=True
    )
    mala = models.ForeignKey(
        MalaFerramentas, on_delete=models.PROTECT,
        related_name="movimentacoes", null=True, blank=True
    )
    termo_responsabilidade = models.ForeignKey(
        'TermoDeResponsabilidade', on_delete=models.SET_NULL,
        related_name="movimentacoes_geradas",
        null=True, blank=True,
        verbose_name="Termo Associado"
    )

    # Retirada
    retirado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="ferramentas_retiradas",
        verbose_name="Retirado por"
    )
    tipo_uso = models.CharField(
        max_length=30, choices=TipoUso.choices,
        default=TipoUso.VOLANTE, verbose_name="Tipo de Uso"
    )
    data_retirada = models.DateTimeField(auto_now_add=True, db_index=True)
    data_devolucao_prevista = models.DateTimeField(verbose_name="Devolução Prevista")
    condicoes_retirada = models.TextField(
        verbose_name="Condições na Retirada",
        help_text="Descreva o estado do item."
    )
    
    # Devolução
    data_devolucao = models.DateTimeField(
        blank=True, null=True,
        verbose_name="Data de Devolução", db_index=True
    )
    recebido_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="ferramentas_recebidas",
        blank=True, null=True, verbose_name="Recebido por"
    )
    condicoes_devolucao = models.TextField(blank=True, null=True, verbose_name="Condições na Devolução")

    funcionario = models.ForeignKey(
        "departamento_pessoal.Funcionario", on_delete=models.PROTECT,
        null=True, blank=True,  # tornar obrigatório após migrar dados
        related_name="movimentacoes_ferramentas", verbose_name="Funcionário Responsável",
    )
    retirado_por = models.ForeignKey(  # usuário que REGISTROU
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="ferramentas_retiradas", verbose_name="Registrado por",
    )
    chave_ativa = models.CharField(max_length=30, null=True, blank=True,
                                   unique=True, editable=False)
    
    # Controle
    filial = models.ForeignKey(
        Filial, on_delete=models.PROTECT,
        related_name='movimentacoes', null=True
    )

    objects = FilialManager()

    class Meta:
        verbose_name = "Movimentação"
        verbose_name_plural = "Movimentações"
        ordering = ['-data_retirada']
        indexes = [
            models.Index(fields=['data_devolucao', 'ferramenta'], name='idx_mov_dev_ferramenta'),
            models.Index(fields=['data_devolucao', 'mala'], name='idx_mov_dev_mala'),
        ]
        permissions = [
            ("add_retirada", "Pode registrar retirada (movimentação)"),
            ("add_devolucao", "Pode registrar devolução (movimentação)"),
        ]
        constraints = [
            # XOR: a movimentação deve pertencer a UMA ferramenta OU UMA mala, nunca ambas/nenhuma
            # Suportado pelo MySQL via CheckConstraint.
            models.CheckConstraint(
                condition=(
                    Q(ferramenta__isnull=False, mala__isnull=True) |
                    Q(ferramenta__isnull=True, mala__isnull=False)
                ),
                name='mov_ferramenta_xor_mala',
            ),
        ]
        # NOTA: a proteção contra duas movimentações ATIVAS simultâneas para o mesmo
        # item NÃO pode ser um UniqueConstraint condicional aqui — MySQL/MariaDB não
        # suporta índice único parcial (o Django faz um no-op silencioso).
        # Essa proteção foi movida para a camada de aplicação: ver
        # MovimentacaoCreateView.form_valid, que usa select_for_update() dentro de
        # uma transaction.atomic() para serializar retiradas concorrentes do mesmo item.

    def __str__(self):
        item = self.item_movimentado
        if item:
            return f"Retirada de '{item}' por {self.retirado_por.get_username()}"
        return f"Movimentação #{self.pk}"

    def save(self, *args, **kwargs):
        if self.data_devolucao is None:
            self.chave_ativa = f"F{self.ferramenta_id}" if self.ferramenta_id else f"M{self.mala_id}"
        else:
            self.chave_ativa = None
        super().save(*args, **kwargs)

    @property
    def item_movimentado(self):
        return self.ferramenta or self.mala

    @property
    def esta_ativa(self):
        return self.data_devolucao is None

    @property
    def esta_atrasada(self):
        """Verifica se a devolução está atrasada."""
        if self.esta_ativa and self.data_devolucao_prevista:
            return timezone.now() > self.data_devolucao_prevista
        return False

    @property
    def dias_atraso(self):
        """Retorna dias de atraso (0 se não atrasado)."""
        if self.esta_atrasada:
            return (timezone.now() - self.data_devolucao_prevista).days
        return 0

    @property
    def assinatura_retirada(self):
        return self.assinaturas.filter(tipo=AssinaturaMovimentacao.Tipo.RETIRADA).first()

    @property
    def assinatura_devolucao(self):
        return self.assinaturas.filter(tipo=AssinaturaMovimentacao.Tipo.DEVOLUCAO).first()


# =============================================================================
# TERMO DE RESPONSABILIDADE
# =============================================================================
class TermoDeResponsabilidade(AssinavelMixin, models.Model):
    """Documento formal de responsabilidade sobre ferramentas/malas."""

    class TipoUso(models.TextChoices):
        FERRAMENTAL = 'FER', 'Ferramental'
        MALA = 'MAL', 'Mala'

    class StatusTermo(models.TextChoices):
        ATIVO = 'ativo', 'Ativo'
        DEVOLVIDO = 'devolvido', 'Devolvido'
        ESTORNADO = 'estornado', 'Estornado'

    contrato = models.CharField(max_length=200, blank=True, verbose_name="Contrato (obsoleto)")
    contrato_ref = models.ForeignKey("suprimentos.Contrato", on_delete=models.PROTECT,
                                     null=True, blank=True, related_name="termos_ferramentas",
                                     verbose_name="Contrato")
    responsavel = models.ForeignKey("departamento_pessoal.Funcionario", on_delete=models.PROTECT,
                                    related_name="termos_responsabilidade")
    separado_por = models.ForeignKey("departamento_pessoal.Funcionario", on_delete=models.SET_NULL,
                                     null=True, blank=True, related_name="termos_separados")
    data_emissao = models.DateField(default=timezone.localdate)
    tipo_uso = models.CharField(max_length=30, choices=TipoUso.choices, verbose_name="Tipo de Uso")
    status = models.CharField(
        max_length=20, choices=StatusTermo.choices,
        default=StatusTermo.ATIVO, db_index=True
    )
    movimentado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        verbose_name="Movimentado por"
    )
    filial = models.ForeignKey(
        Filial, on_delete=models.PROTECT,
        related_name='termos_responsabilidade'
    )
    # 🆕 Persiste o PDF gerado no Cloudinary (storage "raw", pois não é imagem)
    pdf_arquivo = models.FileField(
        upload_to='termos/pdf/',
        storage=raw_storage,
        blank=True, null=True,
        verbose_name="PDF do Termo",
    )


    objects = FilialManager()

    class Meta:
        verbose_name = "Termo de Responsabilidade"
        verbose_name_plural = "Termos de Responsabilidade"
        ordering = ['-data_emissao']
        permissions = [
            ("reverter_termo", "Pode estornar termo de responsabilidade"),
            ("download_termo_pdf", "Pode baixar PDF do termo"),
            ("enviar_link_assinatura", "Pode enviar link de assinatura remota"),
            ("view_ip_completo", "Pode ver IP completo de assinatura (auditoria)"),
        ]

    def __str__(self):
        return f"Termo #{self.pk} - {self.get_tipo_uso_display()} — {self.responsavel}"

    def salvar_pdf(self, pdf_bytes):
        """Salva/atualiza o PDF gerado no Cloudinary."""
        from django.core.files.base import ContentFile
        fname = f'termo_{self.pk}.pdf'
        self.pdf_arquivo.save(fname, ContentFile(pdf_bytes), save=True)

    @property
    def pode_reverter(self):
        if self.status != self.StatusTermo.ATIVO:
            return False
        return not self.movimentacoes_geradas.filter(data_devolucao__isnull=False).exists()

    @property
    def total_itens(self):
        return self.itens.count()


class ItemTermo(models.Model):
    """Linha individual na tabela do Termo de Responsabilidade."""

    termo = models.ForeignKey(
        TermoDeResponsabilidade, on_delete=models.CASCADE,
        related_name='itens', verbose_name="Termo"
    )
    quantidade = models.PositiveIntegerField(verbose_name="Quantidade")
    unidade = models.CharField(max_length=10, verbose_name="Unidade")
    item = models.CharField(max_length=255, verbose_name="Descrição do Item")
    ferramenta = models.ForeignKey(
        Ferramenta, on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Ferramenta"
    )
    mala = models.ForeignKey(
        MalaFerramentas, on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Mala"
    )
    data_separacao = models.DateField(
        null=True, blank=True, verbose_name="Data de Separação"
    )
    separado_por = models.ForeignKey(
        Funcionario, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='itens_separados',
        verbose_name="Separado por"
    )

    class Meta:
        verbose_name = "Item do Termo"
        verbose_name_plural = "Itens do Termo"
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(ferramenta__isnull=False, mala__isnull=True) |
                    Q(ferramenta__isnull=True, mala__isnull=False) |
                    Q(ferramenta__isnull=True, mala__isnull=True)
                ),
                name='itemtermo_ferramenta_xor_mala', 
            ),
        ]

    def __str__(self):
        return f"{self.item} ({self.quantidade} {self.unidade})"

    @property
    def item_vinculado(self):
        return self.ferramenta or self.mala

class AssinaturaMovimentacao(AssinavelMixin):
    """
    Uma linha por assinatura (retirada OU devolução) de uma Movimentacao.
    Reaproveita 100% da lógica de validação/segurança do core.
    """

    class Tipo(models.TextChoices):
        RETIRADA = 'retirada', 'Retirada'
        DEVOLUCAO = 'devolucao', 'Devolução'

    movimentacao = models.ForeignKey(
        'Movimentacao', on_delete=models.CASCADE,
        related_name='assinaturas'
    )
    tipo = models.CharField(max_length=10, choices=Tipo.choices)

    class Meta:
        verbose_name = "Assinatura de Movimentação"
        verbose_name_plural = "Assinaturas de Movimentação"
        constraints = [
            models.UniqueConstraint(
                fields=['movimentacao', 'tipo'],
                name='uniq_assinatura_por_tipo_movimentacao'
            )
        ]

    def __str__(self):
        return f"Assinatura ({self.get_tipo_display()}) - Mov #{self.movimentacao_id}"

    
