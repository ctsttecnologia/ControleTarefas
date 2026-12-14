from decimal import Decimal
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase

from estoque import services
from estoque.models import LocalEstoque
from suprimentos.models import Material, CategoriaMaterial
from usuario.models import Filial
from estoque.models import LocalEstoque, SaldoEstoque


class EstoqueServicesTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("teste", password="x")
        cls.filial = Filial.objects.create(nome="Matriz")
        cls.mat = Material.objects.create(descricao="Luva", classificacao=CategoriaMaterial.CONSUMO,
                                          filial=cls.filial)
        cls.local = LocalEstoque.obter(cls.filial)

    def saldo(self):
        s = SaldoEstoque.objects.filter(material=self.mat, local=self.local).first()
        return s.quantidade if s else Decimal("0")

    def ent(self, q, **kw):
        return services.entrada(material=self.mat, local=self.local, quantidade=q,
                                usuario=self.user, custo_unitario=1, **kw)

    def test_entrada(self):
        self.ent(10)
        self.assertEqual(self.saldo(), 10)

    def test_saida(self):
        self.ent(10)
        services.saida(material=self.mat, local=self.local, quantidade=4, usuario=self.user)
        self.assertEqual(self.saldo(), 6)

    def test_saida_sem_saldo(self):
        with self.assertRaises(ValidationError):
            services.saida(material=self.mat, local=self.local, quantidade=1, usuario=self.user)

    def test_idempotencia(self):
        self.ent(5, chave="NF-1")
        _, criado = self.ent(5, chave="NF-1")
        self.assertFalse(criado)
        self.assertEqual(self.saldo(), 5)

    def test_estorno(self):
        mov, _ = self.ent(5)
        services.estornar(movimento=mov, usuario=self.user, motivo="Erro")
        self.assertEqual(self.saldo(), 0)

