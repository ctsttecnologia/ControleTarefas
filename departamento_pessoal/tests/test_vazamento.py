
# departamento_pessoal/tests/test_vazamento.py
import io
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from core.constants import SESSION_FILIAL_ATIVA
from departamento_pessoal.models import Cargo, Departamento, Documento, Funcionario
from usuario.models import Filial
import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse

User = get_user_model()
CPF = '12345678909'


def _uid():
    return uuid.uuid4().hex[:8]


class VazamentoDadosTests(TestCase):

    @classmethod
    def _cargo_depto(cls, filial):
        cargo = Cargo.objects.create(nome=f'Cargo_{_uid()}', filial=filial)
        depto = Departamento.objects.create(nome=f'Depto_{_uid()}', filial=filial)
        return cargo, depto

    @classmethod
    def _novo_user(cls, username, filial):
        u = User.objects.create_user(
            f'{username}_{_uid()}',
            email=f'{_uid()}{_uid()}@teste.com',
            password='x',
            filial_ativa=filial,
        )
        u.filiais_permitidas.add(filial)
        # Vínculo exigido pelo middleware (evita /contas/pendente-vinculo/)
        cargo, depto = cls._cargo_depto(filial)
        Funcionario.objects.create(
            nome_completo=f'Func {username}', filial=filial, cargo=cargo,
            departamento=depto, matricula=f'M{_uid()}', usuario=u,
            data_admissao='2025-01-02', data_nascimento='1990-01-01',
        )
        return u

    @classmethod
    def setUpTestData(cls):
        cls.filial_a = Filial.objects.create(nome='A')
        cls.filial_b = Filial.objects.create(nome='B')

        cargo, depto = cls._cargo_depto(cls.filial_b)
        cls.func_b = Funcionario.objects.create(
            nome_completo='Fulano B', filial=cls.filial_b, cargo=cargo,
            departamento=depto, matricula='B001',
            data_admissao='2025-01-02', data_nascimento='1990-05-10',
        )
        cls.doc_cpf = Documento.objects.create(
            funcionario=cls.func_b, filial=cls.filial_b,
            tipo_documento='CPF', numero=CPF,
        )
        cls.user = cls._novo_user('u', cls.filial_a)
        cls.user.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='departamento_pessoal',
            codename__in=['view_funcionario', 'view_detalhe_funcionario', 'change_funcionario',
                          'delete_funcionario', 'view_documento'],
        ))


    # ---------- helpers ----------
    def _login(self, user):
        self.client.force_login(user)
        s = self.client.session
        s[SESSION_FILIAL_ATIVA] = self.filial_a.pk
        s.save()

    def setUp(self):
        self._login(self.user)

    def _url(self, nome, *args):
        return reverse(f'departamento_pessoal:{nome}', args=args)

    # ---------- sanidade (deve passar antes de tudo) ----------
    def test_sanidade_acesso_proprio(self):
        r = self.client.get(self._url('lista_funcionarios'))
        self.assertEqual(r.status_code, 200, r.get('Location'))

    # ---------- IDOR ----------
    def test_idor_outra_filial(self):
        for nome in ['detalhe_funcionario', 'editar_funcionario', 'funcionario_delete',
                     'adicionar_admissao', 'transferir_contrato',
                     'funcionario_foto']:
            with self.subTest(view=nome):
                r = self.client.get(self._url(nome, self.func_b.pk))
                self.assertIn(r.status_code, (403, 404), r.get('Location'))

    def test_post_idor_outra_filial(self):
        for nome in ['editar_funcionario', 'funcionario_delete', 'transferir_contrato']:
            with self.subTest(view=nome):
                r = self.client.post(self._url(nome, self.func_b.pk), {})
                self.assertIn(r.status_code, (403, 404), r.get('Location'))
        self.assertTrue(Funcionario.objects.filter(pk=self.func_b.pk).exists())

    def test_anexo_documento_outra_filial(self):
        for nome in ['documento_anexo', 'editar_documentos', 'excluir_documento']:
            with self.subTest(view=nome):
                r = self.client.get(self._url(nome, self.doc_cpf.pk))
                self.assertIn(r.status_code, (403, 404), r.get('Location'))

    # ---------- listagem / exportação ----------
    def test_listagem_nao_mostra_outra_filial(self):
        r = self.client.get(self._url('lista_funcionarios'))
        self.assertEqual(r.status_code, 200, r.get('Location'))
        self.assertNotContains(r, 'Fulano B')

    def test_exportacoes_respeitam_filial(self):
        for nome in ['exportar_excel', 'exportar_pdf', 'exportar_word']:
            with self.subTest(view=nome):
                r = self.client.get(self._url(nome))
                self.assertIn(r.status_code, (200, 403), r.get('Location'))
                if nome == 'exportar_excel' and r.status_code == 200:
                    import openpyxl
                    wb = openpyxl.load_workbook(io.BytesIO(r.content))
                    textos = ' '.join(str(c.value) for ws in wb
                                      for row in ws.iter_rows() for c in row if c.value)
                    self.assertNotIn('Fulano B', textos)
                    self.assertNotIn(CPF, textos)

    # ---------- dados sensíveis ----------
    def test_cpf_oculto_sem_permissao_sensivel(self):
        self.client.force_login(self.user)
        proprio = self.user.funcionario
        Documento.objects.create(
            funcionario=proprio, tipo_documento='CPF',
            numero='12345678901', filial=proprio.filial,
        )
        r = self.client.get(reverse('departamento_pessoal:detalhe_funcionario',
                                    kwargs={'pk': proprio.pk}))
        self.assertEqual(r.status_code, 200, r.get('Location'))
        self.assertNotContains(r, '12345678901')
        self.assertNotContains(r, '123.456.789-01')

    def test_relatorio_erros_nao_compartilhado(self):
        outro = self._novo_user('v', self.filial_a)
        outro.user_permissions.add(*self.user.user_permissions.all())
        self._login(outro)
        r = self.client.get(self._url('baixar_relatorio_erros'))
        self.assertIn(r.status_code, (302, 404))

    # ---------- anônimo ----------
    def test_anonimo_redirecionado(self):
        self.client.logout()
        for nome, args in [('detalhe_funcionario', [self.func_b.pk]),
                           ('funcionario_foto', [self.func_b.pk]),
                           ('exportar_excel', []), ('baixar_relatorio_erros', [])]:
            with self.subTest(view=nome):
                r = self.client.get(self._url(nome, *args))
                self.assertEqual(r.status_code, 302)

    def test_baixar_anexo_legado_removido(self):
        from django.urls import NoReverseMatch
        with self.assertRaises(NoReverseMatch):
            reverse('departamento_pessoal:baixar_anexo')

    def test_idor_outra_filial(self):
        for nome in ['detalhe_funcionario', 'editar_funcionario', 'funcionario_delete',
                     'adicionar_admissao', 'transferir_contrato', 'funcionario_foto']:
            with self.subTest(view=nome):
                r = self.client.get(self._url(nome, self.func_b.pk))
                self.assertIn(r.status_code, (302, 403, 404), r.get('Location'))
                if r.status_code == 302:
                    self.assertNotIn(str(self.func_b.pk), r['Location'].split('?')[0].rstrip('/').split('/')[-1:])
                self.assertNotContains(r, 'Fulano B', status_code=r.status_code)


@pytest.mark.django_db
class TestFuncionarioFoto:
    def url(self, f):
        return reverse("departamento_pessoal:funcionario_foto", args=[f.pk])

    def test_dono_ve_propria_foto(self, client, funcionario_com_foto):
        client.force_login(funcionario_com_foto.usuario)
        assert client.get(self.url(funcionario_com_foto)).status_code == 200

    def test_outro_sem_permissao_recebe_403(self, client, funcionario_com_foto, outro_usuario):
        client.force_login(outro_usuario)
        assert client.get(self.url(funcionario_com_foto)).status_code == 403

    def test_rh_com_permissao_ve(self, client, funcionario_com_foto, outro_usuario):
        outro_usuario.user_permissions.add(
            Permission.objects.get(codename="view_funcionario")
        )
        client.force_login(outro_usuario)
        assert client.get(self.url(funcionario_com_foto)).status_code == 200

    def test_anonimo_redireciona(self, client, funcionario_com_foto):
        assert client.get(self.url(funcionario_com_foto)).status_code == 302

    def test_sem_cache_compartilhado(self, client, funcionario_com_foto):
        client.force_login(funcionario_com_foto.usuario)
        resp = client.get(self.url(funcionario_com_foto))
        assert "private" in resp["Cache-Control"]