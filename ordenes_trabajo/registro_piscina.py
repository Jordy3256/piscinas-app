from decimal import Decimal, InvalidOperation

CHECKS = (("aspirado", "Aspirado"), ("cepillado", "Cepillado"), ("recoleccion_basura", "Recolección de basura"), ("limpieza_filtros", "Limpieza de filtros"), ("retrolavado_arena", "Retrolavado de arena"), ("limpieza_filos", "Limpieza de filos"), ("cloro_granulado", "Cloro granulado"), ("tricloro", "Tricloro"), ("alguicida", "Alguicida"), ("metasilicato", "Metasilicato"), ("floculante", "Floculante"))
MEDICIONES = (("ph_inicio", "pH inicial", 14), ("cl_inicio", "Cloro inicial (ppm)", 100), ("ph_final", "pH final", 14), ("cl_final", "Cloro final (ppm)", 100))

def campos_piscina(orden):
    datos = orden.datos_piscina or {}
    return {"inspeccion_unificada": [
        (INSPECCION_ETIQUETAS[campo], VALOR_ETIQUETAS[datos[campo]],
         datos.get(campo.replace("_estado", "_novedad"), "") if datos[campo] == "novedad" else "")
        for campo in INSPECCION_OPCIONES if datos.get(campo) in INSPECCION_OPCIONES[campo]
    ], "checks": [(k, label, datos.get(k, False)) for k, label in CHECKS], "mediciones": [(k, label, datos.get(k, ""), maximo) for k, label, maximo in MEDICIONES], "inspeccion": datos.get("inspeccion", "")}

def leer_piscina(post):
    datos = {k: post.get(k) == "on" for k, _ in CHECKS}
    for k, label, maximo in MEDICIONES:
        valor = post.get(k, "").strip()
        if not valor:
            continue
        try:
            n = Decimal(valor)
            if not n.is_finite() or not 0 <= n <= maximo or n.as_tuple().exponent < -2:
                raise InvalidOperation
        except InvalidOperation:
            raise ValueError(f"{label}: valor inválido.")
        datos[k] = str(n)
    datos["inspeccion"] = post.get("inspeccion", "").strip()[:2000]
    return datos


INSPECCION_OPCIONES = {
    "bomba_estado": ("correcto", "novedad"),
    "filtro_estado": ("correcto", "novedad"),
    "nivel_agua": ("bajo", "normal", "alto"),
    "estado_agua": ("cristalina", "turbidez", "verde"),
}
INSPECCION_ETIQUETAS = {
    "bomba_estado": "Estado de la bomba", "filtro_estado": "Estado del filtro",
    "nivel_agua": "Nivel de agua", "estado_agua": "Estado del agua",
}
VALOR_ETIQUETAS = {
    "correcto": "Correcto", "novedad": "Con novedad", "bajo": "Bajo", "normal": "Normal",
    "alto": "Alto", "cristalina": "Agua cristalina", "turbidez": "Ligera turbidez", "verde": "Agua verde",
}


def usa_registro_unificado(orden):
    return orden.tipo.nombre.strip().casefold() in {
        "mantenimiento extraordinario", "tratamiento de choque",
    }


def leer_piscina_unificada(post, anteriores):
    # Las mediciones y el checklist químico históricos ya no tienen campos de edición.
    datos = dict(anteriores or {})
    datos.update({k: post.get(k) == "on" for k, _ in CHECKS[:6]})
    for campo, opciones in INSPECCION_OPCIONES.items():
        valor = post.get(campo, "")
        datos[campo] = valor if valor in opciones else ""
    for equipo in ("bomba", "filtro"):
        datos[f"{equipo}_novedad"] = (
            post.get(f"{equipo}_novedad", "").strip()[:2000]
            if datos[f"{equipo}_estado"] == "novedad" else ""
        )
    return datos
