
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from estoque.models import MovimentoEstoque
from estoque.services import entrada, local_padrao
from seguranca_trabalho.models import Equipamento
from suprimentos.models import CategoriaMaterial, Material


class Command(BaseCommand):
    help = "Migra Equipamento.estoque_atual para o Estoque como saldo inicial (idempotente)."

    def add_arguments(self, p):
        p.add_argument("--usuario-id", type=int, required=True)
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--criar-material", action="store_true")

    def handle(self, *a, usuario_id, dry_run, criar_material, **o):
        User = get_user_model()
        try:
            user = User.objects.get(pk=usuario_id)
        except User.DoesNotExist:
            raise CommandError("Usuário não encontrado.")

        ok = ja = pulados = 0
        with transaction.atomic():
            for eq in Equipamento.objects.filter(estoque_atual__gt=0):
                mat = Material.objects.filter(equipamento_epi=eq).first()
                if not mat:
                    if not criar_material:
                        self.stdout.write(self.style.WARNING(f"Sem Material: {eq} (id={eq.pk})"))
                        pulados += 1
                        continue
                    mat = Material.objects.create(
                        descricao=str(eq)[:255], classificacao=CategoriaMaterial.EPI,
                        filial=eq.filial, equipamento_epi=eq,
                    )
                    self.stdout.write(f"Material criado: {mat} (id={mat.pk})")

                qtd = eq.estoque_atual
                _, criado = entrada(
                    material=mat, local=local_padrao(mat, eq.filial), quantidade=qtd,
                    usuario=user, tipo=MovimentoEstoque.Tipo.AJUSTE_ENTRADA,
                    chave=f"LEGADO-EPI-{eq.pk}",
                    justificativa="Saldo inicial migrado do legado",
                )
                ok += criado
                ja += not criado
                self.stdout.write(f"{'OK' if criado else 'JÁ'} {eq} → {qtd}")

            if dry_run:
                transaction.set_rollback(True)

        self.stdout.write(self.style.SUCCESS(
            f"Migrados: {ok} | Já existiam: {ja} | Sem material: {pulados} | dry-run={dry_run}"
        ))
