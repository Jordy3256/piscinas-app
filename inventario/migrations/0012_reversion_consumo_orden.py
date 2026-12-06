from django.db import migrations, models
import django.db.models.deletion

class Migration(migrations.Migration):
    dependencies = [("inventario", "0011_consumo_orden")]
    operations = [migrations.AddField(model_name="movimientoinventario", name="revierte_consumo", field=models.OneToOneField(to="inventario.movimientoinventario", on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name="reversion_consumo"))]
