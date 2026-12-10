from django.urls import path
from . import views

app_name = "ordenes_trabajo"

urlpatterns = [
    path("", views.orden_list_view, name="lista"),
    path("nueva/", views.orden_crear_view, name="crear"),
    path("nueva/contrato/<int:contrato_id>/", views.orden_crear_view, name="crear_desde_contrato"),
    path("mis-ordenes/", views.mis_ordenes_view, name="mis_ordenes"),
    path("<int:pk>/", views.orden_detalle_view, name="detalle"),
    path("<int:pk>/editar/", views.orden_editar_view, name="editar"),
    path("<int:pk>/iniciar/", views.orden_iniciar_view, name="iniciar"),
    path("<int:pk>/consumos/<int:movimiento_id>/revertir/", views.orden_revertir_consumo_view, name="revertir_consumo"),
    path("<int:pk>/consumir/", views.orden_consumir_view, name="consumir"),
    path("<int:pk>/guardar/", views.orden_guardar_trabajador_view, name="guardar_trabajador"),
    path("<int:pk>/fotos/<int:foto_id>/eliminar/", views.orden_eliminar_foto_borrador_view, name="eliminar_foto_borrador"),
    path("<int:pk>/revisar/", views.orden_revisar_view, name="revisar"),
    path("<int:pk>/cancelar/", views.orden_cancelar_view, name="cancelar"),
]
