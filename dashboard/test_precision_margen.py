from datetime import date
from decimal import Decimal
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from clientes.models import Cliente, Ciudad
from contratos.models import Contrato
from trabajadores.models import Trabajador
from dashboard.views import _margen_base_datos


class PrecisionMargenTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user(username='admin_precision', is_staff=True))
        self.a = Ciudad.objects.create(nombre='Precision A')
        self.b = Ciudad.objects.create(nombre='Precision B')
        self.t = Trabajador.objects.create(user=User.objects.create_user(username='tec_precision'), telefono='0990000000', activo=True, tipo_remuneracion='mensual_fija', sueldo_mensual_fijo=Decimal('100.00'))
        for i, ciudad in enumerate((self.a, self.b, self.b)):
            cliente = Cliente.objects.create(nombre=f'Precision {i}', ciudad_ref=ciudad)
            Contrato.objects.create(cliente=cliente, ciudad_ref=ciudad, frecuencia='1_semanal', forma_pago='adelantado', precio_mensual=100, fecha_inicio=date.today(), activo=True, tecnico_designado=self.t)
        self.hoy = date.today()

    def test_centavos_y_filtros(self):
        datos = _margen_base_datos(self.hoy, self.hoy)
        self.assertEqual(datos['tecnico'], Decimal('100.00'))
        self.assertEqual(datos['fijo'], 0)
        self.assertEqual(datos['margen'], Decimal('200.00'))
        a = _margen_base_datos(self.hoy, self.hoy, self.a)
        b = _margen_base_datos(self.hoy, self.hoy, self.b)
        self.assertEqual(a['tecnico'], Decimal('33.34'))
        self.assertEqual(b['tecnico'], Decimal('66.66'))
        self.assertEqual(a['margen'] + b['margen'], datos['margen'])

    def test_fijo_sin_contratos(self):
        Trabajador.objects.create(user=User.objects.create_user(username='tec_libre_precision'), telefono='0990000001', activo=True, tipo_remuneracion='mensual_fija', sueldo_mensual_fijo=Decimal('50.00'))
        datos = _margen_base_datos(self.hoy, self.hoy)
        self.assertEqual(datos['fijo'], Decimal('50.00'))
        self.assertEqual(datos['tecnico'], Decimal('150.00'))
        self.assertEqual(_margen_base_datos(self.hoy, self.hoy, self.a)['fijo'], 0)

    def test_ranking_y_detalle(self):
        url = reverse('dashboard')
        panel = self.client.get(url, {'ciudad': self.a.pk})
        self.assertEqual(panel.status_code, 200)
        detalle = self.client.get(url, {'detalle_margen': '1', 'ciudad': self.a.pk})
        self.assertEqual(detalle.status_code, 200)
        fila = next(f for f in panel.context['ranking_ciudades'] if f['id'] == self.a.pk)
        self.assertEqual(Decimal(str(fila['costo'])), detalle.context['tecnico'])
        self.assertEqual(panel.context['margen_operativo_base'], detalle.context['margen'])
