# Modelos para Segurança do Trabalho - Controle de EPIs, Fichas de EPI, Entregas e Movimentações de Estoque
from datetime import date, timedelta
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_cryptography.fields import encrypt
from core.managers import FilialManager
from departamento_pessoal.models import Cargo

from usuario.models import Filial
from core.models import AssinavelMixin


# =====================================================================
# Modelos de Catálogo e Estrutura
# =====================================================================
# NOTA: Os modelos Fabricante e Fornecedor foram REMOVIDOS para completar
# a refatoração para a aplicação 'suprimentos' e o modelo 'Parceiro'.

class Funcao(models.Model):
    registro = models.PositiveIntegerField(default=0, verbose_name=_("Registro da Função"))
    nome = models.CharField(max_length=100, verbose_name=_("Nome da Função"))
    descricao = models.TextField(blank=True, verbose_name=_("Descrição das Atividades"))
    ativo = models.BooleanField(default=True, verbose_name=_("Ativo"))
    filial = models.ForeignKey(
        Filial,
        on_delete=models.PROTECT,
        related_name='funcoes',
        verbose_name=_("Filial"),
        null=True,
        blank=False,
    )

    objects = FilialManager()

    class Meta:
        verbose_name = _("Função")
        verbose_name_plural = _("Funções")
        ordering = ['nome']
        constraints = [
            models.UniqueConstraint(fields=['nome', 'filial'], name='unique_funcao_por_filial'),
        ]

    def __str__(self):
        return self.nome


class CargoFuncao(models.Model):
    cargo = models.ForeignKey(
        Cargo,
        on_delete=models.CASCADE,
        related_name='cargo_funcoes',
        verbose_name=_("Cargo"),
    )
    funcao = models.ForeignKey(
        Funcao,
        on_delete=models.CASCADE,
        related_name='funcoes_cargo',
        verbose_name=_("Função"),
    )
    filial = models.ForeignKey(
        Filial,
        on_delete=models.PROTECT,
        related_name='cargo_funcoes',
        verbose_name=_("Filial"),
        null=True,
        blank=False,
    )

    objects = FilialManager()

    class Meta:
        verbose_name = _("Cargo e Função Associados")
        verbose_name_plural = _("Cargos e Funções Associados")
        unique_together = ('cargo', 'funcao', 'filial')

    def __str__(self):
        return f"{self.cargo.nome} - {self.funcao.nome}"

    @property
    def cargo_nome(self):
        return self.cargo.nome

    @property
    def funcao_nome(self):
        return self.funcao


class Equipamento(models.Model):
    nome = models.CharField(max_length=150, verbose_name=_("Descrição EPI"))
    modelo = models.CharField(max_length=100, blank=True, verbose_name=_("Modelo"))
    fabricante = models.ForeignKey(
        'suprimentos.Parceiro',
        on_delete=models.PROTECT,
        limit_choices_to={'eh_fabricante': True},
        related_name='equipamentos_fabricados',
        verbose_name=_("Fabricante"),
    )
    certificado_aprovacao = models.CharField(
        max_length=50,
        blank=True,
        verbose_name=_("Certificado de Aprovação (CA)"),
        help_text=_("Deixe em branco se não aplicável."),
    )
    data_cadastro = models.DateField(
        auto_now_add=True,
        null=True,
        verbose_name=_("Data de Cadastro"),
        help_text=_("Data em que o equipamento foi cadastrado."),
    )
    data_validade_ca = models.DateField(null=True, blank=True, verbose_name=_("Data de Validade do CA"))
    vida_util_dias = models.PositiveIntegerField(
        verbose_name=_("Vida Útil (dias)"),
        help_text=_("Vida útil em dias após a entrega, conforme fabricante."),
    )
    estoque_minimo = models.PositiveIntegerField(default=5, verbose_name=_("Estoque Mínimo"))
    estoque_atual = models.IntegerField(
        default=0,
        editable=False,
        verbose_name=_("Estoque Atual"),
        help_text=_("Atualizado automaticamente pelas movimentações."),
    )
    requer_numero_serie = models.BooleanField(
        default=False,
        verbose_name=_("Requer Rastreamento por Nº de Série?"),
        help_text=_("Marque se cada item individual precisa ser rastreado."),
    )
    foto = models.ImageField(upload_to='epi_fotos/', null=True, blank=True, verbose_name=_("Foto do Equipamento"))
    observacoes = models.TextField(blank=True, verbose_name=_("Observações"))
    ativo = models.BooleanField(default=True, verbose_name=_("Ativo"))
    filial = models.ForeignKey(
        Filial,
        on_delete=models.PROTECT,
        related_name='equipamentos',
        verbose_name=_("Filial"),
        null=True,
        blank=False,
    )

    objects = FilialManager()

    class Meta:
        verbose_name = _("Equipamento (EPI)")
        verbose_name_plural = _("Equipamentos (EPIs)")
        ordering = ['nome']
        constraints = [
            models.UniqueConstraint(
                fields=['fabricante', 'modelo', 'certificado_aprovacao'],
                name='equipamento_unico_constraint',
            ),
            models.CheckConstraint(
                condition=models.Q(estoque_atual__gte=0),
                name='equipamento_estoque_atual_nao_negativo',
            ),
        ]
        indexes = [
            models.Index(fields=['filial', 'ativo']),
            models.Index(fields=['nome']),
        ]
        permissions = [
            ("view_dashboard", _("Pode visualizar o Dashboard de SST")),
            ("download_relatorio", _("Pode baixar relatórios de SST")),
            ("view_all_seguranca_trabalho", _("Pode ver todos os dados de SST (todas as filiais/técnicos)")),
        ]

    def __str__(self):
        ca_text = f"CA: {self.certificado_aprovacao}" if self.certificado_aprovacao else 'N/A'
        return f"{self.nome} {self.modelo or ''} ({ca_text})"

    def get_absolute_url(self):
        return reverse('seguranca_trabalho:equipamento_detail', args=[self.pk])

    @property
    def estoque_critico(self):
        return self.estoque_atual <= self.estoque_minimo

    @property
    def abaixo_do_minimo(self):
        return self.estoque_atual < self.estoque_minimo

    @property
    def estoque_status(self):
        if self.estoque_atual <= 0:
            return 'sem_estoque'
        if self.estoque_atual <= self.estoque_minimo:
            return 'critico'
        return 'ok'


class MatrizEPI(models.Model):
    funcao = models.ForeignKey(Funcao, on_delete=models.CASCADE, related_name='matriz_epis')
    equipamento = models.ForeignKey(Equipamento, on_delete=models.CASCADE, related_name='matriz_funcoes')
    quantidade_padrao = models.PositiveIntegerField(default=1, verbose_name=_("Quantidade Padrão"))
    frequencia_troca_meses = models.PositiveIntegerField(
        null=True, blank=True,
        verbose_name=_("Frequência de Troca (Meses)"),
        help_text=_("Deixe em branco para 'Quando Necessário' (QN)."),
    )
    filial = models.ForeignKey(
        Filial,
        on_delete=models.PROTECT,
        related_name='matrizepis',
        verbose_name=_("Filial"),
        null=True,
        blank=False,
    )

    objects = FilialManager()

    class Meta:
        verbose_name = _("Matriz de EPI por Função")
        verbose_name_plural = _("Matrizes de EPI por Função")
        unique_together = ('funcao', 'equipamento')

    def __str__(self):
        freq = f"({self.frequencia_troca_meses} meses)" if self.frequencia_troca_meses else "(QN)"
        return f"{self.funcao.nome} -> {self.equipamento.nome} {freq}"


# =====================================================================
# Modelos Operacionais
# =====================================================================

class FichaEPI(models.Model):
    funcionario = models.OneToOneField(
        'departamento_pessoal.Funcionario',
        on_delete=models.PROTECT,
        related_name='ficha_epi',
        verbose_name=_("Funcionário"),
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)
    assinatura_funcionario = encrypt(
        models.TextField(blank=True, null=True,
            verbose_name=_("Assinatura do Funcionário"))
    )
    data_assinatura_termo = models.DateTimeField(
        blank=True, null=True,
        verbose_name=_("Data da Assinatura do Termo"),
    )

    # models.py — adicionar ao EntregaEPI (e FichaEPI, se aplicável)
    consentimento_lgpd_em = models.DateTimeField(null=True, blank=True, verbose_name="Consentimento registrado em")
    consentimento_lgpd_ip = models.GenericIPAddressField(null=True, blank=True, verbose_name="IP do consentimento")

    filial = models.ForeignKey(
        Filial,
        on_delete=models.PROTECT,
        related_name='fichaepis',
        verbose_name=_("Filial"),
        null=True,
        blank=False,
    )

    objects = FilialManager()

    class Meta:
        verbose_name = _("Ficha de EPI")
        verbose_name_plural = _("Fichas de EPI")
        ordering = ['funcionario__nome_completo']
        permissions = [
            ("view_dados_sensiveis_ficha", _("Pode visualizar assinaturas e dados sensíveis")),
        ]

    def __str__(self):
        return f"Ficha de {self.funcionario.nome_completo}"

    def get_absolute_url(self):
        return reverse('seguranca_trabalho:ficha_detail', args=[self.pk])

    def pode_ser_assinado(self):
        # ajuste a regra conforme sua necessidade
        return self.data_assinatura_termo is None

    def assinar_remotamente(self, post_data, files_data, ip=None):
        assinatura_base64 = post_data.get('assinatura_base64')
        if not assinatura_base64:
            raise ValueError("Nenhuma assinatura foi enviada.")

        self.assinatura_funcionario = assinatura_base64
        self.data_assinatura_termo = timezone.now()
        self.consentimento_lgpd_em = timezone.now()
        self.consentimento_lgpd_ip = ip
        self.save(update_fields=[
            'assinatura_funcionario',
            'data_assinatura_termo',
            'consentimento_lgpd_em',
            'consentimento_lgpd_ip',
        ])

    @property
    def funcao(self):
        if self.funcionario and hasattr(self.funcionario, 'funcao'):
            return self.funcionario.funcao
        return None

    @property
    def data_admissao(self):
        if self.funcionario:
            return self.funcionario.data_admissao
        return None


class EntregaEPI(AssinavelMixin, models.Model):
    ficha = models.ForeignKey(FichaEPI, on_delete=models.PROTECT, related_name='entregas')
    equipamento = models.ForeignKey(Equipamento, on_delete=models.PROTECT, verbose_name=_("Equipamento"))
    quantidade = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    lote = models.CharField(max_length=100, blank=True, verbose_name=_("Lote de Fabricação"))
    numero_serie = models.CharField(max_length=100, blank=True, verbose_name=_("Número de Série"))
    data_entrega = models.DateField(default=date.today, verbose_name=_("Data de Recebimento"))
    data_devolucao = models.DateField(null=True, blank=True, verbose_name=_("Data de Devolução"))
    recebedor_devolucao = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='epis_recebidos',
        verbose_name=_("Recebedor"),
    )
    criado_em = models.DateTimeField(default=timezone.now, verbose_name=_("Data do Registro"))
    consentimento_lgpd_em = models.DateTimeField(null=True, blank=True, verbose_name="Consentimento registrado em")
    consentimento_lgpd_ip = models.GenericIPAddressField(null=True, blank=True, verbose_name="IP do consentimento")
    ca_entregue = models.CharField(_("CA na Entrega"), max_length=50, blank=True, editable=False)
    filial = models.ForeignKey(
        Filial,
        on_delete=models.PROTECT,
        related_name='entregaepis',
        verbose_name=_("Filial"),
        null=True,
        blank=False,
    )

    objects = FilialManager()

    class Meta:
        verbose_name = _("Entrega de EPI")
        verbose_name_plural = _("Entregas de EPI")
        ordering = ['-criado_em']
        permissions = [
            ("assinar_entregaepi", "Pode assinar entrega de EPI"),
            ("registrar_devolucao_entregaepi", "Pode registrar devolução de EPI"),
        ]
        indexes = [
            models.Index(fields=['ficha', '-criado_em']),
            models.Index(fields=['equipamento', '-data_entrega']),
            models.Index(fields=['filial', '-criado_em']),
        ]

    def __str__(self):
        funcionario = self.ficha.funcionario.nome_completo if self.ficha else "Sem ficha"
        equipamento = self.equipamento.nome if self.equipamento else "Sem equipamento"
        data = self.data_entrega.strftime('%d/%m/%Y') if self.data_entrega else "S/D"
        return f"{equipamento} → {funcionario} ({data})"

    def pode_ser_assinado(self):
        return super().pode_ser_assinado() and self.data_devolucao is None

    def salvar_assinatura(self, assinatura_base64=None, imagem_upload=None, ip=None):
        super().salvar_assinatura(assinatura_base64, imagem_upload, ip)
        self.consentimento_lgpd_em = timezone.now()
        self.consentimento_lgpd_ip = ip
        self.save(update_fields=['consentimento_lgpd_em', 'consentimento_lgpd_ip'])

    def clean(self):
        super().clean()
        eq = self.equipamento if self.equipamento_id else None
        if not eq:
            return
        if not eq.ativo:
            raise ValidationError({"equipamento": _("Equipamento inativo.")})
        ref = self.data_entrega or timezone.localdate()
        if eq.data_validade_ca and eq.data_validade_ca < ref:
            raise ValidationError({"equipamento": _(
                f"CA {eq.certificado_aprovacao} vencido em {eq.data_validade_ca:%d/%m/%Y} (NR-6)."
            )})

    def save(self, *args, **kwargs):
        if not self.pk and self.equipamento_id:
            self.ca_entregue = self.equipamento.certificado_aprovacao
        super().save(*args, **kwargs)

    @property
    def data_vencimento_uso(self):
        if self.data_entrega and self.equipamento.vida_util_dias:
            return self.data_entrega + timedelta(days=self.equipamento.vida_util_dias)
        return None

    @property
    def status(self):
        if self.data_devolucao:
            return "Devolvido"
        if not self.assinatura_imagem:
            return "Pendente Assinatura"
        vencimento = self.data_vencimento_uso
        if vencimento and timezone.now().date() > vencimento:
            return "Vencido"
        return "Ativo"


class MovimentacaoEstoque(models.Model):
    class Tipo(models.TextChoices):
        ENTRADA = "ENTRADA", _("Entrada")
        SAIDA = "SAIDA", _("Saída")
        AJUSTE_ENTRADA = "AJUSTE_ENTRADA", _("Ajuste (+)")
        AJUSTE_SAIDA = "AJUSTE_SAIDA", _("Ajuste (−)")

    SINAL = {Tipo.ENTRADA: 1, Tipo.AJUSTE_ENTRADA: 1, Tipo.SAIDA: -1, Tipo.AJUSTE_SAIDA: -1}
    CAMPOS_IMUTAVEIS = ("equipamento_id", "tipo", "quantidade", "data", "custo_unitario", "lote")
    MOVIMENTACAO = Tipo.choices  # retrocompatível

    equipamento = models.ForeignKey(Equipamento, on_delete=models.PROTECT,
                                    related_name="movimentacoes_estoque")
    tipo = models.CharField(max_length=15, choices=Tipo.choices)
    quantidade = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    pedido_compra_origem = models.ForeignKey("suprimentos.PedidoCompra",
                                             on_delete=models.SET_NULL, null=True, blank=True)
    item_pedido_compra = models.ForeignKey(
        "suprimentos.ItemPedidoCompra", on_delete=models.PROTECT,
        null=True, blank=True, related_name="movimentos_epi",
    )
    chave_idempotencia = models.CharField(max_length=80, unique=True, null=True,
                                          blank=True, editable=False)
    fornecedor = models.ForeignKey("suprimentos.Parceiro", on_delete=models.PROTECT,
                                   limit_choices_to={"eh_fornecedor": True},
                                   related_name="movimentacoes_por_fornecedor",
                                   null=True, blank=True)
    lote = models.CharField(max_length=100, blank=True)
    data_validade_fabricante = models.DateField(null=True, blank=True)
    custo_unitario = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal("0"))
    data = models.DateTimeField(default=timezone.now)
    responsavel = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    justificativa = models.CharField(max_length=255, blank=True)
    entrega_associada = models.ForeignKey("EntregaEPI", on_delete=models.SET_NULL,
                                          null=True, blank=True, related_name="movimentacoes")
    filial = models.ForeignKey(Filial, on_delete=models.PROTECT,
                               related_name="movimentacaoestoques", null=True, blank=False)

    objects = FilialManager()

    class Meta:
        verbose_name = _("Movimentação de Estoque")
        verbose_name_plural = _("Movimentações de Estoque")
        ordering = ["-data"]
        indexes = [
            models.Index(fields=["equipamento", "-data"]),
            models.Index(fields=["filial", "-data"]),
            models.Index(fields=["tipo", "-data"]),
            models.Index(fields=["equipamento", "data_validade_fabricante"]),  # FEFO
        ]

    def __str__(self):
        return f"{self.get_tipo_display()} - {self.equipamento} ({self.quantidade})"

    @property
    def delta(self):
        return self.SINAL[self.tipo] * self.quantidade

    def clean(self):
        super().clean()
        if self.tipo in (self.Tipo.AJUSTE_ENTRADA, self.Tipo.AJUSTE_SAIDA) and not self.justificativa:
            raise ValidationError({"justificativa": _("Ajuste exige justificativa.")})
        if self.pk:
            original = type(self)._base_manager.filter(pk=self.pk).first()
            if original:
                alterados = [c for c in self.CAMPOS_IMUTAVEIS
                             if getattr(original, c) != getattr(self, c)]
                if alterados:
                    raise ValidationError(
                        f"Movimentação imutável ({', '.join(alterados)}). Registre um AJUSTE."
                    )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Movimentação não pode ser excluída."))


class LogAcessoDadosSensiveis(models.Model):
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    ficha = models.ForeignKey(FichaEPI, on_delete=models.SET_NULL, null=True)
    filial = models.ForeignKey(Filial, on_delete=models.PROTECT, null=True)
    acao = models.CharField(max_length=100)
    criado_em = models.DateTimeField(auto_now_add=True)
    ip_origem = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        default_permissions = ("add", "view")
        indexes = [models.Index(fields=["ficha", "-criado_em"]),
                   models.Index(fields=["usuario", "-criado_em"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Log de acesso é imutável.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Exclusão apenas pela rotina de retenção.")



        