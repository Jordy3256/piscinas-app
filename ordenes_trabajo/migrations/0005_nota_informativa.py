from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("ordenes_trabajo", "0004_datos_piscina")]
    operations = [migrations.AddField(model_name="ordentrabajo", name="nota_informativa", field=models.TextField(blank=True, default=""))]
