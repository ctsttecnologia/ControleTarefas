
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = "Re-salva todos os registros dos apps do projeto (recalcula hashes, campos derivados etc.)"

    def add_arguments(self, parser):
        parser.add_argument("--apps", nargs="*", help="Limitar a apps específicos (app_label)")
        parser.add_argument("--exclude", nargs="*", default=[], help="Apps a ignorar")
        parser.add_argument("--dry-run", action="store_true", help="Executa e faz rollback")
        parser.add_argument("--chunk", type=int, default=500)
        parser.add_argument("--exclude-models", nargs="*", default=[], help="Ex.: estoque.MovimentoEstoque")


    def handle(self, *args, **opts):
        base_dir = Path(settings.BASE_DIR).resolve()
        total_ok = total_err = 0

        for app in apps.get_app_configs():
            # Só apps cujo código está dentro do projeto
            if not Path(app.path).resolve().is_relative_to(base_dir):
                continue
            if "site-packages" in app.path:
                continue
            if opts["apps"] and app.label not in opts["apps"]:
                continue
            if app.label in opts["exclude"]:
                continue

            for model in app.get_models():
                meta = model._meta
                if meta.proxy or not meta.managed or meta.abstract:
                    continue

                if meta.label in opts["exclude_models"]:
                    continue
                if meta.object_name.startswith("Historical"):
                    continue

                # _base_manager inclui registros soft-deleted / fora do filtro de filial
                qs = model._base_manager.all().order_by("pk")
                count = qs.count()
                if not count:
                    continue

                ok = err = 0
                self.stdout.write(f"→ {meta.label} ({count})")

                with transaction.atomic():
                    for obj in qs.iterator(chunk_size=opts["chunk"]):
                        sid = transaction.savepoint()
                        try:
                            obj.save()
                            transaction.savepoint_commit(sid)
                            ok += 1
                        except Exception as e:
                            transaction.savepoint_rollback(sid)
                            err += 1
                            self.stderr.write(f"   ✗ {meta.label} pk={obj.pk}: {e}")

                    if opts["dry_run"]:
                        transaction.set_rollback(True)

                self.stdout.write(self.style.SUCCESS(f"   ✓ {ok} ok, {err} erro(s)"))
                total_ok += ok
                total_err += err

        modo = " (DRY-RUN, nada gravado)" if opts["dry_run"] else ""
        self.stdout.write(self.style.SUCCESS(f"\nTotal: {total_ok} ok, {total_err} erro(s){modo}"))



