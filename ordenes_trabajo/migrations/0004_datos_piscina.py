from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("ordenes_trabajo", "0003_revision_y_cobros_orden")]
    operations = [
        migrations.AddField(model_name="ordentrabajo", name="datos_piscina", field=models.JSONField(blank=True, default=dict)),
        migrations.AlterField(model_name="fotoordentrabajo", name="tipo", field=models.CharField(max_length=20, default="otro", choices=[("antes", "Antes"), ("durante", "Durante"), ("medicion", "Medición pH y cloro"), ("despues", "Después"), ("otro", "Otro")])),
    ]
