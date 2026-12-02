import itertools
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models
from django.test import TestCase, override_settings

from estoque.models import MovimentoEstoque, SaldoEstoque
from seguranca_trabalho.helpers import registrar_movimentacao_estoque
from seguranca_trabalho.models import Equipamento
from suprimentos.models import Material

_seq = itertools.count(1)


def auto(model, **kw):
    """Cria a instância preenchendo campos obrigatórios não informados (inclusive FKs)."""
    for f in model._meta.concrete_fields:
        if f.primary_key or f.name in kw or f.null or f.has_default() or getattr(f, "auto_now", False) or getattr(f, "auto_now_add", False):
            continue
        n = next(_seq)
        if f.choices:
            kw[f.name] = f.choices[0][0]
        elif isinstance(f, models.ForeignKey):
            kw[f.name] = auto(f.related_model)
        elif isinstance(f, (models.IntegerField, models.PositiveIntegerField)):
            kw[f.name] = 1
        elif isinstance(f, models.DecimalField):
            kw[f.name] = Decimal("1")
        elif isinstance(f, models.DateTimeField):
            from django.utils import timezone
            kw[f.name] = timezone.now()
        elif isinstance(f, models.DateField):
            kw[f.name] = date.today()
        elif isinstance(f, models.BooleanField):
            kw[f.name] = False
        elif isinstance(f, models.EmailField):
            kw[f.name] = f"t{n}@x.com"
        elif isinstance(f, (models.CharField, models.TextField)):
            kw[f.name] = f"T{n}"[: f.max_length or 50]
    return model.objects.create(**kw)


@override_settings(ESTOQUE_V2=True)
class HelperEstoqueV2Test(TestCase):
    @classmethod
    def setUpTestData(cls):
        Filial = Equipamento._meta.get_field("filial").related_model
        cls.filial = auto(Filial)
        cls.user = get_user_model().objects.create_user("t", password="x")
        cls.eq = auto(Equipamento, nome="Óculos", estoque_minimo=5,
                      estoque_atual=0, filial=cls.filial)
        cls.mat = auto(Material, descricao="Óculos", classificacao="EPI",
                       equipamento_epi=cls.eq, filial=cls.filial)



    def _mov(self, tipo, qtd, chave):
        return registrar_movimentacao_estoque(
            equipamento=self.eq, tipo=tipo, quantidade=qtd,
            responsavel=self.user, justificativa="teste", chave=chave)

    def _saldo(self):
        self.eq.refresh_from_db()
        total = sum(s.quantidade for s in SaldoEstoque.objects.filter(material=self.mat))
        return int(total), self.eq.estoque_atual

    def test_entrada_e_saida_sincronizam(self):
        self._mov("ENTRADA", 10, "E1")
        self._mov("SAIDA", 3, "S1")
        self.assertEqual(self._saldo(), (7, 7))

    def test_idempotencia(self):
        self._mov("ENTRADA", 10, "E1")
        self._mov("ENTRADA", 10, "E1")  # reenvio
        self.assertEqual(self._saldo(), (10, 10))
        self.assertEqual(MovimentoEstoque.objects.filter(chave_idempotencia="E1").count(), 1)

    def test_sem_filial_bloqueia(self):
        eq3 = auto(Equipamento, nome="Sem filial", estoque_minimo=1, estoque_atual=0)
        auto(Material, descricao="Sem filial", classificacao="EPI",
             equipamento_epi=eq3, filial=self.filial)
        with self.assertRaises(ValidationError):
            registrar_movimentacao_estoque(eq3, "ENTRADA", 1, self.user, "x")


    def test_sem_material_vinculado(self):
        eq2 = auto(Equipamento, nome="Sem vínculo", estoque_minimo=1, estoque_atual=0, filial=self.eq.filial)
        with self.assertRaises(ValidationError):
            registrar_movimentacao_estoque(eq2, "ENTRADA", 1, self.user, "x")

    def test_saida_sem_saldo_bloqueia(self):
        self._mov("ENTRADA", 2, "E1")
        with self.assertRaises(ValidationError):
            self._mov("SAIDA", 3, "S1")
        self.assertEqual(self._saldo(), (2, 2))
