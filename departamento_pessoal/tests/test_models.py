
# departamento_pessoal/tests.py
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase

from logradouro.models import Logradouro
from seguranca_trabalho.models import Funcao
from usuario.models import Filial
from cliente.models import Cliente
from departamento_pessoal.models import AlocacaoContrato, Cargo, Departamento, Documento, Funcionario
from departamento_pessoal.services.contratos import trocar_contrato


User = get_user_model()


def _idade(nasc, hoje=None):
    hoje = hoje or date.today()
    return hoje.year - nasc.year - ((hoje.month, hoje.day) < (nasc.month, nasc.day))


class BaseDPTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.filial = Filial.objects.create(nome='Matriz')
        cls.funcao = Funcao.objects.create(filial=cls.filial, nome='Desenvolvedor')
        cls.cargo = Cargo.objects.create(filial=cls.filial, nome='Analista')
        cls.depto = Departamento.objects.create(filial=cls.filial, nome='TI')
        cls.user = User.objects.create_user(username='rh', password='x')
        cls.funcionario = cls.criar_funcionario('001', 'João da Silva Teste')

    @classmethod
    def criar_funcionario(cls, matricula, nome, **extra):
        return Funcionario.objects.create(
            filial=cls.filial, matricula=matricula, nome_completo=nome,
            funcao=cls.funcao, cargo=cls.cargo, departamento=cls.depto,
            data_nascimento=date(1990, 1, 1), data_admissao=date.today(),
            status='ATIVO', **extra,
        )


class FuncionarioModelTests(BaseDPTestCase):
    def test_criacao_funcionario(self):
        self.assertEqual(self.funcionario.funcao.nome, 'Desenvolvedor')
        self.assertEqual(self.funcionario.filial, self.filial)

    def test_idade_funcionario(self):
        self.assertEqual(self.funcionario.idade, _idade(date(1990, 1, 1)))

    def test_rg_numero_propriedade(self):
        Documento.objects.create(
            funcionario=self.funcionario, tipo_documento='RG', numero='MG-12.345.678')
        self.assertEqual(self.funcionario.rg_numero, 'MG-12.345.678')

        sem_rg = self.criar_funcionario('002', 'Maria Oliveira')
        self.assertEqual(sem_rg.rg_numero, 'N/A')

    def test_numero_hash_preenchido(self):
        doc = Documento.objects.create(
            funcionario=self.funcionario, tipo_documento='RG', numero='MG-12.345.678')
        self.assertTrue(doc.numero_hash)
        self.assertNotIn('12345678', doc.numero_hash)


class TrocarContratoTests(BaseDPTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.logradouro = Logradouro.objects.create(
            filial=cls.filial,
            endereco='Rua Teste', numero=1, cep='01001000',
            bairro='Centro', cidade='São Paulo', estado='SP',
        )
        cls.cli_a = cls.criar_cliente('Cliente A', 'A-1', '11222333000181')
        cls.cli_b = cls.criar_cliente('Cliente B', 'B-1', '11444777000161')


    @classmethod
    def criar_cliente(cls, nome, contrato, cnpj):
        return Cliente.objects.create(
            nome=nome, razao_social=f'{nome} LTDA', cnpj=cnpj, contrato=contrato,
            logradouro=cls.logradouro, filial=cls.filial,
            data_de_inicio=date.today(),
        )

    def _abertas(self):
        return AlocacaoContrato.objects.filter(funcionario=self.funcionario, data_fim__isnull=True)

    def test_troca_fecha_anterior_e_abre_nova(self):
        trocar_contrato(self.funcionario, self.cli_a, usuario=self.user)
        trocar_contrato(self.funcionario, self.cli_b, usuario=self.user)
        self.assertEqual(self._abertas().count(), 1)
        self.assertEqual(self._abertas().get().cliente, self.cli_b)
        self.assertEqual(self.funcionario.transferencias.count(), 1)

    def test_mesmo_cliente_nao_duplica(self):
        trocar_contrato(self.funcionario, self.cli_a)
        trocar_contrato(self.funcionario, self.cli_a)
        self.assertEqual(self._abertas().count(), 1)

    def test_data_retroativa_rejeitada(self):
        trocar_contrato(self.funcionario, self.cli_a, data_inicio=date.today())
        with self.assertRaises(ValidationError):
            trocar_contrato(self.funcionario, self.cli_b,
                            data_inicio=date.today() - timedelta(days=10))

    def test_remover_cliente(self):
        trocar_contrato(self.funcionario, self.cli_a)
        self.assertIsNone(trocar_contrato(self.funcionario, None))
        self.assertFalse(self._abertas().exists())
        self.funcionario.refresh_from_db()
        self.assertIsNone(self.funcionario.cliente)
  