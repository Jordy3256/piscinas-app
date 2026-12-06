from django.db import migrations, models
import django.db.models.deletion

class Migration(migrations.Migration):
    dependencies = [("inventario", "0010_inventario_por_contrato"), ("ordenes_trabajo", "0004_datos_piscina")]
    operations = [
        migrations.AddField(model_name="movimientoinventario", name="orden_trabajo", field=models.ForeignKey(to="ordenes_trabajo.ordentrabajo", on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name="consumos_inventario")),
        migrations.AddField(model_name="movimientoinventario", name="clave_orden", field=models.UUIDField(null=True, blank=True, unique=True)),
    ]
