from django.db import migrations
from django.db.models import F


def preencher(apps, schema_editor):
    Movimentacao = apps.get_model('ferramentas', 'Movimentacao')
    Movimentacao.objects.filter(registrado_por__isnull=True).update(registrado_por=F('retirado_por'))


class Migration(migrations.Migration):
    dependencies = [
        ('ferramentas', '0006_movimentacao_registrado_por_and_more'),
        ('ferramentas', '0007_alter_termoderesponsabilidade_pdf_arquivo'),  
    ]
    operations = [migrations.RunPython(preencher, migrations.RunPython.noop)]
