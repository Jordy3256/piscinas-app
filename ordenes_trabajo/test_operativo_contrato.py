from datetime import date
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente
from contratos.models import Contrato
from dashboard.views import _build_calendario_mantenimientos, _ordenes_operativas, _ordenes_pendientes
from inventario.models import Insumo, InventarioContrato, InventarioTrabajador, MovimientoInventario
from mantenimientos.models import Mantenimiento
from ordenes_trabajo.models import OrdenTrabajo, TipoOrdenTrabajo
from trabajadores.models import Trabajador


class OperativoContratoTests(TestCase):
    def setUp(self):
        self.hoy = timezone.localdate()
        grupo, _ = Group.objects.get_or_create(name='Trabajadores')
        self.usuario = User.objects.create_user('audit_operativo_a')
        self.usuario.groups.add(grupo)
        self.tecnico = Trabajador.objects.create(user=self.usuario)
        self.otro = Trabajador.objects.create(user=User.objects.create_user('audit_operativo_b'))
        self.cliente = Cliente.objects.create(nombre='Piscina A', ciudad='Manta')
        self.contrato = self.crear_contrato(self.cliente, self.tecnico)
        self.ajeno = self.crear_contrato(Cliente.objects.create(nombre='Piscina B', ciudad='Quito'), self.otro)
        Mantenimiento.objects.filter(contrato__in=[self.contrato, self.ajeno]).delete()
        self.tipo, _ = TipoOrdenTrabajo.objects.get_or_create(nombre='Mantenimiento extraordinario')
        self.orden = OrdenTrabajo.objects.create(tipo=self.tipo, contrato=self.contrato, cliente=self.cliente, trabajador=self.tecnico, fecha=self.hoy, ciudad='Manta')
        self.insumo = Insumo.objects.create(nombre='Cloro contrato auditoria', stock=Decimal('10'), unidad_base='kg')
        self.stock = InventarioContrato.objects.create(contrato=self.contrato, insumo=self.insumo, stock=Decimal('5'))
        self.stock_ajeno = InventarioContrato.objects.create(contrato=self.ajeno, insumo=self.insumo, stock=Decimal('5'))
        self.stock_tecnico = InventarioTrabajador.objects.create(trabajador=self.tecnico, insumo=self.insumo, stock=Decimal('5'))
        self.client.force_login(self.usuario)

    def crear_contrato(self, cliente, tecnico):
        return Contrato.objects.create(cliente=cliente, frecuencia='1_semanal', forma_pago='adelantado', precio_mensual=Decimal('55'), fecha_inicio=self.hoy, tecnico_designado=tecnico, activo=True, quimicos_proveedor='jvaqua', quimicos_almacenamiento='contrato')

    def consumir(self, stock, cantidad='350', clave=None):
        return self.client.post(reverse('ordenes_trabajo:consumir', args=[self.orden.pk]), dict(clave=clave or str(uuid4()), producto=f'contrato:{stock.pk}', cantidad=cantidad, unidad='g'))

    def verificar(self, esperado, movimientos):
        for obj, valor in [(self.stock, esperado), (self.stock_ajeno, '5'), (self.stock_tecnico, '5'), (self.insumo, '10')]:
            obj.refresh_from_db()
            self.assertEqual(obj.stock, Decimal(valor))
        self.assertEqual(MovimientoInventario.objects.filter(orden_trabajo=self.orden).count(), movimientos)

    def test_consumo_contrato_y_reenvio(self):
        clave = str(uuid4())
        for _ in range(2):
            self.assertEqual(self.consumir(self.stock, clave=clave).status_code, 302)
        self.verificar('4.650', 1)

    def test_stock_contrato_ajeno(self):
        self.consumir(self.stock_ajeno)
        self.verificar('5', 0)

    def test_stock_contrato_insuficiente(self):
        self.consumir(self.stock, cantidad='6000')
        self.verificar('5', 0)

    def test_responsable_contrato_cambiado(self):
        Contrato.objects.filter(pk=self.contrato.pk).update(tecnico_designado=self.otro)
        self.consumir(self.stock)
        self.verificar('5', 0)

    def test_calendario_unificado(self):
        m = Mantenimiento.objects.create(cliente=self.cliente, contrato=self.contrato, fecha=self.hoy, estado='pendiente')
        m.trabajadores.add(self.tecnico)
        cal = _build_calendario_mantenimientos(self.hoy.year, self.hoy.month, trabajador=self.tecnico)
        dia = next(d for semana in cal['semanas'] for d in semana if d['fecha'] == self.hoy)
        self.assertEqual(dia['total'], 2)
        self.assertEqual(dia['pendientes'], 2)
        self.assertEqual(sum(bool(getattr(a, 'es_orden', False)) for a in dia['items']), 1)

    def test_filtros_ordenes(self):
        otra = OrdenTrabajo.objects.create(tipo=self.tipo, trabajador=self.otro, fecha=self.hoy, ciudad='Quito', nombre_contacto='Otro')
        self.assertEqual(list(_ordenes_operativas(self.tecnico).values_list('pk', flat=True)), [self.orden.pk])
        self.assertEqual(list(_ordenes_operativas(ciudad='quito').values_list('pk', flat=True)), [otra.pk])

    def test_revision_no_es_pendiente_ni_realizada(self):
        OrdenTrabajo.objects.filter(pk=self.orden.pk).update(pendiente_revision=True)
        self.assertFalse(_ordenes_pendientes(_ordenes_operativas(self.tecnico)).exists())
        cal = _build_calendario_mantenimientos(self.hoy.year, self.hoy.month, trabajador=self.tecnico)
        dia = next(d for semana in cal['semanas'] for d in semana if d['fecha'] == self.hoy)
        self.assertEqual((dia['total'], dia['pendientes'], dia['realizados']), (1, 0, 0))
