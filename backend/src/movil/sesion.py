"""
La sesión del mes: lo que cargó el planner, lo que ajustó y el resultado.

Guarda las tres entradas (input 1, input 2, base con su apertura), los SKUs y las
entidades apagadas, las celdas fijadas, y el historial de cada cambio con quién,
cuándo y por qué. Con cada cambio recalcula el recorrido entero: es barato y evita
razonar qué quedó desactualizado.

Todo ajuste del planner (fijar, desfijar, apagar, prender) exige un motivo. Las
cargas de entradas quedan en el historial sin motivo: son los lineamientos del mes.

Una edición imposible se rechaza y no deja nada a medias: monto negativo, mayor que
el objetivo del SKU o que el total del canal, más decimales que la unidad, o una
celda donde el SKU no se vende. Lo que no cierra por una secuencia de ajustes se
permite y queda marcado: el planner trabaja en pasos y necesita estados intermedios.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal

from src.domain.cruce import Celda, ErrorDeCruce
from src.domain.formato import a_texto, nombre_mes
from src.domain.reparto import repartir
from src.importer.entradas import (
    KILOS,
    PLATA,
    TotalCanal,
    _codigo,
    ErrorDeEntrada,
    leer_apertura,
    leer_apertura_plata,
    leer_base,
    leer_base_plata,
    leer_categorias,
    leer_input1,
    leer_precios,
    leer_input2,
    normalizar,
    numero,
)
from src.domain.problema import Problema
from src.domain.cruce import LIMITES
from src.movil.recorrido import TOPE_DIFERENCIA, Recorrido, Regla, armar

UNIDADES = {"kilos": KILOS, "plata": PLATA}

# Lo que Deshacer y la vuelta atrás de un cambio fallido no tocan.
_NO_SE_DESHACE = {"historial", "_antes_del_ultimo", "ultimo_cambio", "aprobado", "diferir", "es_ultimo"}

# Revisión por etapa, en orden. Un cambio en una etapa borra el OK de esa y de las siguientes.
ETAPAS = ("canal", "apertura")
_NOMBRE_ETAPA = {"canal": "por canal", "apertura": "debajo del canal"}
# Los ajustes que solo tocan debajo del canal; todos los demás cambian el reparto por canal.
_DEBAJO_DEL_CANAL = {"apagar_entidad", "prender_entidad", "porcentaje", "agregar_entidad", "eliminar_entidad",
                     "cerrar_canal", "abrir_canal"}


class ErrorDeAjuste(ValueError):
    """El ajuste pedido es imposible o está incompleto; no se aplicó nada."""


@dataclass
class Ajuste:
    """Una entrada del historial: qué se hizo, sobre qué, quién, cuándo y por qué."""
    accion: str
    detalle: str
    autor: str
    cuando: datetime
    motivo: str | None = None


@dataclass
class Fijada:
    valor: Decimal
    ajuste: Ajuste


@dataclass
class ReglaCargada:
    regla: Regla
    ajuste: Ajuste  # el último cambio: quién, cuándo y por qué


@dataclass
class _Entradas:
    objetivos: dict | None = None
    problemas1: list[Problema] = field(default_factory=list)
    archivo1: str | None = None
    canales: dict | None = None
    problemas2: list[Problema] = field(default_factory=list)
    archivo2: str | None = None  # None si se cargó o editó como tabla en la pantalla
    # Los totales salieron del mes anterior (heredados del aprobado o armados solos): si se reemplaza el mes
    # anterior, se vuelven a armar desde el archivo nuevo. Los que cargó o tocó el planner se quedan.
    totales_del_base: bool = False
    base: dict | None = None
    apertura: dict = field(default_factory=dict)
    problemas_base: list[Problema] = field(default_factory=list)
    archivo_base: str | None = None
    base_plata: dict | None = None  # pesos por canal del mes anterior, si el archivo los trae
    # Precio por kilo de cada SKU en cada canal {(sku, canal): $/kg}, del mes anterior: un SKU no vale
    # lo mismo en todos los canales. Vacío si el archivo no lo trae (se usa el de Contraloría).
    precios: dict = field(default_factory=dict)
    # Lo que facturó cada entidad debajo del canal {(sku, canal): {entidad: $}}: abre los pesos.
    apertura_plata: dict = field(default_factory=dict)
    # La categoría de cada SKU en el mes anterior: completa las que el objetivo trae vacías.
    categorias_base: dict = field(default_factory=dict)


class Sesion:
    def __init__(self):
        self._e = _Entradas()
        self.apagados_skus: dict[str, Ajuste] = {}
        self.entidades_apagadas: dict[str, Ajuste] = {}
        self._fijas: dict[str, dict[Celda, Fijada]] = {"kilos": {}, "plata": {}}
        self.reglas: dict[str, ReglaCargada] = {}
        # SKU repetido en el objetivo de Contraloría -> (fila del Excel que vale, quién lo decidió).
        self.filas_elegidas: dict[str, tuple[int, Ajuste]] = {}
        # "Dónde se vende": SKU -> (canales, quién lo decidió). Resuelve el SKU sin historia (A4).
        self.canales_sku: dict[str, tuple[frozenset[str], Ajuste]] = {}
        # Base de cálculo: (canal, entidad) -> (% manual, quién lo decidió). Sin entrada = histórico.
        self.porcentajes: dict[tuple[str, str], tuple[Decimal, Ajuste]] = {}
        # Altas: (canal, entidad) que no está en la apertura del mes anterior -> quién la sumó.
        self.entidades_nuevas: dict[tuple[str, str], Ajuste] = {}
        # Categoría de cada SKU asignada en la herramienta, para cuando el objetivo no la trae (B8).
        # Se hereda de un mes al siguiente.
        self.categorias: dict[str, str] = {}
        # Canales que se abren en el archivo pero el planner cierra en el canal (profundidad configurable).
        self.canales_cerrados: frozenset[str] = frozenset()
        self._proxima_regla = 1  # los ids no se reusan: el historial los nombra
        self.historial: list[Ajuste] = []
        self._recorrido: Recorrido | None = None
        # Al reconstruir un mes guardado se difiere el recálculo: se hace una vez, cuando alguien
        # pide el resultado (`recorrido`), en vez de en cada acción.
        self.diferir = False
        self._sucio = False
        # Un mes que ya no es el último es de solo lectura: el siguiente arrancó de su aprobado.
        self.es_ultimo = True
        # El último cambio y el estado de antes, para deshacerlo. Una sola vez: después queda en None.
        self._antes_del_ultimo: tuple | None = None
        self.ultimo_cambio: Ajuste | None = None
        # Aprobado: quién y cuándo. Mientras no sea None, el móvil es de solo lectura.
        self.aprobado: Ajuste | None = None
        # Etapa -> quién le dio el OK. Aprobar exige las que aplican (supuesto B3).
        self.revisadas: dict[str, Ajuste] = {}

    # --- entradas -----------------------------------------------------------

    def faltan(self) -> list[str]:
        return [n for n, v in (("objetivo de Contraloría", self._e.objetivos), ("mes anterior", self._e.base),
                               ("totales por canal", self._e.canales)) if v is None]

    @property
    def entradas(self) -> _Entradas:
        return self._e

    def cargar_input1(self, origen, nombre: str, autor: str, cuando: datetime) -> None:
        objetivos, problemas = _leer(leer_input1, origen)

        def cambio():
            self._e.objetivos, self._e.problemas1, self._e.archivo1 = objetivos, problemas, nombre
            self.filas_elegidas = {}  # otro archivo: las elecciones del anterior no aplican
            return Ajuste("cargar_input1", nombre, autor, cuando)
        self._aplicar(cambio)

    def cargar_input2(self, origen, autor: str, cuando: datetime, nombre: str | None = None,
                      motivo: str | None = None) -> None:
        """
        `origen`: el Excel de totales por canal, o la tabla en texto (editada en la pantalla). Corregir
        totales ya cargados es un ajuste y lleva `motivo`; la pantalla lo pide.
        """
        canales, problemas = _leer(leer_input2, origen)
        motivo = _motivo(motivo) if motivo is not None else None

        def cambio():
            self._e.canales, self._e.problemas2, self._e.archivo2 = canales, problemas, nombre
            self._e.totales_del_base = False
            detalle = f"{nombre} · {len(canales)} canales" if nombre else f"{len(canales)} canales, editados a mano"
            return Ajuste("cargar_input2", detalle, autor, cuando, motivo)
        self._aplicar(cambio)

    # `diferencia`, `repartir_diferencia` y `proponer_pesos` ya no tienen pantalla (los totales se corrigen
    # en un solo lugar, al editarlos), pero los meses guardados los repiten al reconstruirse: no borrarlos.
    def diferencia(self, unidad: str, valores: dict[str, str] | None = None) -> dict:
        """
        Cuando los totales por canal no suman lo que pide Contraloría: cuánto le toca a cada canal
        de la diferencia, según su peso en los totales de hoy, y cuánto falta (o sobra, en negativo)
        con los `valores` que escribió el planner. Solo lee: no cambia nada.
        """
        decimales = self._unidad(unidad)
        pide, hoy = self._pide(unidad), self._totales(unidad)
        suman = sum(hoy.values(), Decimal(0))
        if suman == 0:
            raise ErrorDeAjuste("Los totales por canal están en cero: no hay peso para repartir.")
        dif = pide - suman
        # repartir() no admite negativos: lo que sobra se reparte en positivo y se resta.
        parte = repartir(abs(dif), hoy, decimales)
        sugeridos = {c: v + (parte[c] if dif >= 0 else -parte[c]) for c, v in hoy.items()}
        paso = Decimal(1).scaleb(-decimales)
        canales, total, valido = [], Decimal(0), True
        for c, v in hoy.items():
            texto = None if valores is None else valores.get(c)
            queda, error = sugeridos[c], None
            if texto is not None:
                queda, error = _monto(texto, decimales)
            if error:
                valido = False
            else:
                total += queda
            canales.append({
                "canal": c, "hoy": str(v), "peso": str((v * 100 / suman).quantize(Decimal("0.1"))),
                "sugerido": str(sugeridos[c]), "cambio": None if error else str((queda - v).quantize(paso)),
                "error": error,
            })
        falta = (pide - total).quantize(paso) if valido else None
        return {"unidad": unidad, "pide": str(pide), "suman": str(suman.quantize(paso)), "diferencia": str(dif.quantize(paso)),
                "canales": canales,
                "falta": None if falta is None else str(falta), "cierra": falta == 0}

    def repartir_diferencia(self, unidad: str, valores: dict[str, str], autor: str, cuando: datetime,
                            motivo: str) -> None:
        """Aplica los totales de una unidad que el planner revisó: solo si cierran con Contraloría."""
        motivo = _motivo(motivo)
        d = self.diferencia(unidad, valores)
        malos = [f"{c['canal']} ({c['error']})" for c in d["canales"] if c["error"]]
        if malos:
            raise ErrorDeAjuste(f"Revisá {', '.join(malos)}.")
        if not d["cierra"]:
            falta = Decimal(d["falta"])
            raise ErrorDeAjuste(f"No cierra: {'faltan' if falta > 0 else 'sobran'} {a_texto(abs(falta))} "
                                f"para llegar a lo que pide Contraloría.")
        nuevos = {c["canal"]: Decimal(c["hoy"]) + Decimal(c["cambio"]) for c in d["canales"]}
        diferencia = Decimal(d["pide"]) - Decimal(d["suman"])

        def cambio():
            campo = "kilos" if unidad == "kilos" else "plata"
            self._e.canales = {c: replace(t, **{campo: nuevos[c]}) for c, t in self._e.canales.items()}
            self._e.archivo2, self._e.totales_del_base = None, False
            que = "faltaban" if diferencia > 0 else "sobraban"
            detalle = f"Repartió entre los canales la diferencia en {unidad}: {que} {a_texto(abs(diferencia))}"
            return Ajuste("repartir_diferencia", detalle, autor, cuando, motivo)
        self._aplicar(cambio)

    def _precios(self):
        """Lo que vale un kilo de cada SKU en cada canal: el del mes anterior; si no hay, el de Contraloría."""
        por_celda = {(s, normalizar(c)): p for (s, c), p in self._e.precios.items()}
        return lambda sku, canal, o: por_celda.get((sku, normalizar(canal))) or o.nns / o.kilos

    def _kilos_por_canal(self, kilos: dict[Celda, Decimal], objetivos: dict) -> dict[str, Decimal]:
        """El objetivo en kilos de cada SKU repartido entre sus canales en proporción a `kilos` (SKU × canal)."""
        por_sku: dict[str, dict[str, Decimal]] = {}
        for (sku, canal), k in kilos.items():
            o = objetivos.get(sku)
            if k and o and o.kilos and o.nns:
                por_sku.setdefault(sku, {})[canal] = k
        canales: dict[str, Decimal] = {}
        for sku, celdas in por_sku.items():
            total = sum(celdas.values())
            for canal, k in celdas.items():
                canales[canal] = canales.get(canal, Decimal(0)) + objetivos[sku].kilos * k / total
        return canales

    def _pesos_por_canal(self, kilos: dict[Celda, Decimal], objetivos: dict,
                         fijas: dict[Celda, Decimal]) -> dict[str, Decimal]:
        """
        Los pesos de cada canal que van con `kilos` (SKU × canal, ya repartidos): cada SKU reparte su objetivo
        en pesos entre sus canales según kilos × precio de ese SKU en ese canal; una celda fijada en pesos
        pone lo suyo y el resto va a las demás. Con estos totales, el cruce en pesos deja cada celda al precio
        de su canal (salvo el factor de su SKU, igual en todos sus canales, para llegar a su objetivo).
        """
        precio = self._precios()
        por_sku: dict[str, dict[str, Decimal]] = {}
        for (sku, canal), k in kilos.items():
            o = objetivos.get(sku)
            if o and o.kilos and o.nns and o.nns > 0 and (k or (sku, canal) in fijas):
                por_sku.setdefault(sku, {})[canal] = k * precio(sku, canal, o)
        pesos: dict[str, Decimal] = {}
        for sku, celdas in por_sku.items():
            fijado = {c: fijas[(sku, c)] for c in celdas if (sku, c) in fijas}
            libres = {c: v for c, v in celdas.items() if c not in fijado}
            resto, total = objetivos[sku].nns - sum(fijado.values(), Decimal(0)), sum(libres.values(), Decimal(0))
            for c, v in fijado.items():
                pesos[c] = pesos.get(c, Decimal(0)) + v
            for c, v in libres.items():
                pesos[c] = pesos.get(c, Decimal(0)) + (resto * v / total if total else Decimal(0))
        return pesos

    def pesos_segun_kilos(self) -> dict[str, Decimal]:
        """
        Los pesos de cada canal que van con los kilos ya repartidos: cada SKU factura sus kilos al precio que
        tuvo en ese canal el mes anterior (o, sin historia, al de Contraloría). Suman exacto lo que pide
        Contraloría en pesos.
        """
        r = self._exigir_recorrido()
        if r.kilos.celdas is None:
            raise ErrorDeAjuste("Primero tienen que cerrar los kilos: los pesos se proponen según cómo se repartieron.")
        pesos = {c: Decimal(0) for c in self._e.canales}
        for canal, plata in self._pesos_por_canal(r.kilos.celdas, self.objetivos_vigentes(),
                                                  self._fijas_vigentes("plata")).items():
            pesos[canal] += plata
        pide = self._pide("plata")
        if pide <= 0 or not any(pesos.values()):
            raise ErrorDeAjuste("El objetivo de Contraloría no tiene pesos: no hay de dónde proponerlos.")
        return repartir(pide, pesos, UNIDADES["plata"])

    def pesos_para(self, kilos: dict[str, str]) -> dict[str, str]:
        """
        Pesos sugeridos para los kilos que escribió el planner en cada canal (al armar los totales en la
        pantalla): se reparten los kilos con esos totales, como el cruce, y cada SKU reparte su objetivo en
        pesos según sus kilos × el precio de ese SKU en ese canal (`_pesos_por_canal`). Así, con estos
        totales, cada celda queda a su precio. Cada segmento suma lo suyo y el total, lo que pide
        Contraloría. Solo lee.

        Si esos kilos no se pueden repartir (un canal o un SKU sin historia, un fijado que no entra), el
        objetivo en pesos de cada SKU se reparte como el mes anterior, ajustado a los kilos de cada canal;
        un canal sin mes anterior va al precio promedio.
        """
        if self._e.objetivos is None:
            raise ErrorDeAjuste("Cargá el objetivo de Contraloría: los pesos salen de sus precios.")
        activos = {s: o for s, o in self.objetivos_vigentes().items()
                   if s not in self.apagados_skus and o.kilos > 0 and o.nns is not None and o.nns > 0}
        pide = sum((o.nns for o in activos.values()), Decimal(0))
        if pide <= 0:
            raise ErrorDeAjuste("El objetivo de Contraloría no tiene pesos: no hay de dónde proponerlos.")
        promedio = pide / sum((o.kilos for o in activos.values()), Decimal(0))
        escritos = {}  # canal normalizado -> (nombre, kilos que escribió el planner)
        for canal, texto in kilos.items():
            k, error = _monto(texto, UNIDADES["kilos"])
            if not error and k:
                escritos[normalizar(canal)] = (canal, k)
        if not escritos:
            return {}
        canales = {nombre: TotalCanal(kilos=k, plata=None) for nombre, k in escritos.values()}
        try:
            r = self._recalcular(canales)
        except ErrorDeAjuste:
            r = None
        if r is not None and r.kilos.celdas is not None:
            pesos = self._pesos_por_canal(r.kilos.celdas, activos, self._fijas_vigentes("plata", canales))
            valores = {nombre: pesos[nombre] for nombre, _ in escritos.values() if pesos.get(nombre)}
            return {c: str(v) for c, v in repartir(pide, valores, UNIDADES["plata"]).items()} if valores else {}
        # El objetivo repartido como el mes anterior, y cuánto lo agrandó o achicó el planner en cada canal.
        hubo = {normalizar(c): k for c, k in self._kilos_por_canal(self._e.base or {}, activos).items()}
        factor = {n: k / hubo[n] for n, (_, k) in escritos.items() if hubo.get(n)}
        # Cada SKU reparte su objetivo en pesos entre sus canales según kilos × precio: así cada SKU, y por
        # lo tanto cada segmento, suma exacto lo suyo (escalar todos los canales juntos los mezcla).
        precio = self._precios()
        # Dónde se vende cada SKU según el planner, como lo usa el cruce: fuera de sus canales elegidos no va
        # nada, y en un canal nuevo para él se parte de su objetivo × kilos del canal / total del mes. Sin esto,
        # los pesos de un SKU sin historia se desparraman en canales donde no se vende y el cruce los rechaza.
        elegidos = {sku: {normalizar(c) for c in cs} for sku, (cs, _) in self.canales_sku.items() if sku in activos}
        por_sku: dict[str, dict[str, Decimal]] = {}
        for (sku, canal), k in (self._e.base or {}).items():
            o, n = activos.get(sku), normalizar(canal)
            if sku in elegidos and n not in elegidos[sku]:
                continue
            if o and k and factor.get(n):
                celdas = por_sku.setdefault(sku, {})
                celdas[n] = celdas.get(n, Decimal(0)) + k * factor[n] * precio(sku, canal, o)
        total_mes = sum((o.kilos for o in activos.values()), Decimal(0))
        for sku, canales in elegidos.items():
            for n in canales - set(por_sku.get(sku, {})):
                if n in escritos:
                    nombre, k = escritos[n]
                    celdas = por_sku.setdefault(sku, {})
                    celdas[n] = activos[sku].kilos * k / total_mes * precio(sku, nombre, activos[sku])
        pesos = {n: Decimal(0) for n in escritos}
        for sku, celdas in por_sku.items():
            total = sum(celdas.values())
            for n, v in celdas.items():
                pesos[n] += activos[sku].nns * v / total
        for n, (_, k) in escritos.items():
            if n not in factor:  # sin mes anterior: al precio promedio de Contraloría
                pesos[n] = k * promedio
        valores = {nombre: pesos[n] for n, (nombre, _) in escritos.items() if pesos[n]}
        if not valores:
            return {}
        return {c: str(v) for c, v in repartir(pide, valores, UNIDADES["plata"]).items()}

    def proponer_pesos(self, autor: str, cuando: datetime, motivo: str) -> None:
        """Pone en los totales por canal los pesos que van con los kilos repartidos (`pesos_segun_kilos`)."""
        motivo = _motivo(motivo)
        pesos = self.pesos_segun_kilos()

        def cambio():
            self._e.canales = {c: replace(t, plata=pesos[c]) for c, t in self._e.canales.items()}
            self._e.archivo2, self._e.totales_del_base = None, False
            return Ajuste("proponer_pesos", "Pesos por canal según los kilos repartidos", autor, cuando, motivo)
        self._aplicar(cambio)

    def revisar_totales(self, unidad: str, valores: dict[str, str]) -> dict:
        """
        Los totales por canal de una unidad que el planner está armando en la pantalla, contra lo que pide
        Contraloría: cuánto falta (o sobra, en negativo), si alcanza con el redondeo que se reparte solo, y
        cómo quedaría cada canal ajustado según su peso. Solo lee: no cambia nada.
        """
        if self._e.objetivos is None:
            raise ErrorDeAjuste("Cargá el objetivo de Contraloría para comparar los totales.")
        decimales = self._unidad(unidad)
        validos, errores = {}, {}
        for canal, texto in valores.items():
            v, error = _monto(texto, decimales)
            if error:
                errores[canal] = error
            else:
                validos[canal] = v
        return self._comparar(unidad, validos, errores)

    def _comparar(self, unidad: str, validos: dict[str, Decimal], errores: dict[str, str]) -> dict:
        decimales = self._unidad(unidad)
        pide = self._pide_objetivo(unidad)
        suman = sum(validos.values(), Decimal(0))
        falta = pide - suman
        ajustados = {}
        if not errores and suman > 0:
            parte = repartir(abs(falta), validos, decimales)
            ajustados = {c: str(v + (parte[c] if falta >= 0 else -parte[c])) for c, v in validos.items()}
        return {"pide": str(pide), "suman": str(suman), "falta": None if errores else str(falta),
                "cierra": not errores and falta == 0,
                "se_reparte_solo": not errores and 0 < abs(falta) <= TOPE_DIFERENCIA[decimales],
                "ajustados": ajustados, "errores": errores}

    def totales_del_mes_anterior(self) -> dict[str, TotalCanal]:
        """
        Kilos y pesos de cada canal en el mes anterior, en el orden del archivo: de donde arrancan los totales.
        Redondeados a los decimales de cada unidad, como se muestran: el archivo trae celdas con más.
        """
        kilos: dict[str, Decimal] = {}
        for (_, canal), k in (self._e.base or {}).items():
            kilos[canal] = kilos.get(canal, Decimal(0)) + k
        plata = {normalizar(c): p for c, p in (self._e.base_plata or {}).items()}

        def redondeo(v, unidad):
            return None if v is None else v.quantize(Decimal(1).scaleb(-UNIDADES[unidad]))
        return {c: TotalCanal(redondeo(k, "kilos"), redondeo(plata.get(normalizar(c)), "plata")) for c, k in kilos.items()}

    def precarga_de_totales(self) -> dict | None:
        """
        Sin totales por canal, con el objetivo y el mes anterior cargados: cómo dan los totales del mes anterior
        contra Contraloría, en kilos y en pesos. `plata` es None si el objetivo no trae pesos; `sin_pesos`, los
        canales cuyo mes anterior no trae pesos. Solo lee.
        """
        if self._e.objetivos is None or self._e.base is None or self._e.canales is not None:
            return None
        totales = self.totales_del_mes_anterior()
        kilos = self._comparar("kilos", {c: t.kilos for c, t in totales.items()}, {})
        if self._pide_objetivo("plata") <= 0:
            return {"kilos": kilos, "plata": None}
        sin_pesos = [c for c, t in totales.items() if t.plata is None]
        plata = self._comparar("plata", {c: t.plata for c, t in totales.items() if t.plata is not None},
                               {c: "sin pesos en el mes anterior" for c in sin_pesos})
        return {"kilos": kilos, "plata": {**plata, "sin_pesos": sin_pesos}}

    def armar_totales_del_mes_anterior(self, autor: str, cuando: datetime) -> bool:
        """
        Si los totales del mes anterior ya cierran con Contraloría (o solo difieren en el redondeo, que el cruce
        reparte solo), quedan como totales por canal: no hay nada que decidir. Si no cierran, no toca nada y la
        pantalla muestra qué falta.
        """
        precarga = self.precarga_de_totales()
        if precarga is None or not all(r is None or r["cierra"] or r["se_reparte_solo"] for r in precarga.values()):
            return False
        totales = self.totales_del_mes_anterior()

        def cambio():
            self._e.canales, self._e.problemas2, self._e.archivo2 = totales, [], "Armados desde el mes anterior"
            self._e.totales_del_base = True
            return Ajuste("cargar_input2", f"{len(totales)} canales, armados desde el mes anterior", autor, cuando)
        self._aplicar(cambio)
        return True

    def _pide(self, unidad: str) -> Decimal:
        """Lo que el cruce compara contra los totales por canal: los SKUs que se reparten."""
        if self._e.objetivos is None or self._e.canales is None:
            raise ErrorDeAjuste("Para repartir la diferencia hacen falta el objetivo de Contraloría y los totales por canal.")
        return self._pide_objetivo(unidad)

    def _pide_objetivo(self, unidad: str) -> Decimal:
        activos = [o for s, o in self.objetivos_vigentes().items() if s not in self.apagados_skus and o.kilos > 0]
        if unidad == "kilos":
            return sum((o.kilos for o in activos), Decimal(0))
        return sum((o.nns for o in activos if o.nns is not None and o.nns > 0), Decimal(0))

    def _totales(self, unidad: str) -> dict[str, Decimal]:
        if unidad == "kilos":
            return {c: t.kilos for c, t in self._e.canales.items()}
        if any(t.plata is None for t in self._e.canales.values()):
            raise ErrorDeAjuste("Faltan los pesos de algún canal: completalos en los totales por canal.")
        return {c: t.plata for c, t in self._e.canales.items()}

    def quitar_input2(self, autor: str, cuando: datetime) -> None:
        """Saca los totales por canal: para volver a armarlos en la pantalla desde el mes anterior."""
        def cambio():
            self._e.canales, self._e.problemas2, self._e.archivo2, self._e.totales_del_base = None, [], None, False
            return Ajuste("quitar_input2", "Sacó los totales por canal", autor, cuando)
        self._aplicar(cambio)

    def cargar_base(self, origen, nombre: str, autor: str, cuando: datetime) -> None:
        base, problemas = _leer(leer_base, origen)
        if hasattr(origen, "seek"):
            origen.seek(0)
        base_plata = leer_base_plata(origen)
        if hasattr(origen, "seek"):
            origen.seek(0)
        apertura_plata, problemas_plata = leer_apertura_plata(origen)
        if hasattr(origen, "seek"):
            origen.seek(0)
        precios = leer_precios(origen)
        if hasattr(origen, "seek"):
            origen.seek(0)
        try:
            categorias_base = leer_categorias(origen)
        except ErrorDeEntrada:
            categorias_base = {}
        if hasattr(origen, "seek"):
            origen.seek(0)
        try:
            apertura, problemas_apertura = leer_apertura(origen)
        except ErrorDeEntrada:
            apertura, problemas_apertura = {}, [Problema(
                "aviso", "La base no tiene apertura debajo del canal: los canales cierran en el canal.",
                bloque="apertura")]

        def cambio():
            self._e.base, self._e.apertura, self._e.base_plata = base, apertura, base_plata
            self._e.precios, self._e.categorias_base = precios, categorias_base
            self._e.apertura_plata = apertura_plata
            self._e.problemas_base = problemas + problemas_apertura + problemas_plata
            self._e.archivo_base = nombre
            if not self._e.totales_del_base:
                return Ajuste("cargar_base", nombre, autor, cuando)
            self._e.canales, self._e.problemas2, self._e.archivo2, self._e.totales_del_base = None, [], None, False
            return Ajuste("cargar_base", f"{nombre} · los totales por canal se arman desde este archivo", autor, cuando)
        self._aplicar(cambio)

    # --- ajustes del planner -----------------------------------------------

    def cambiar_sku(self, sku: str, activo: bool, autor: str, cuando: datetime, motivo: str) -> None:
        motivo = _motivo(motivo)
        if self._e.objetivos is None or sku not in self._e.objetivos:
            raise ErrorDeAjuste(f"El SKU {sku} no está en el objetivo de Contraloría.")
        def cambio():
            ajuste = Ajuste("prender_sku" if activo else "apagar_sku", sku, autor, cuando, motivo)
            if activo:
                self.apagados_skus.pop(sku, None)
            else:
                self.apagados_skus[sku] = ajuste
            return ajuste
        self._aplicar(cambio)

    def cambiar_entidad(self, entidad: str, activo: bool, autor: str, cuando: datetime, motivo: str) -> None:
        motivo = _motivo(motivo)
        existentes = {e for pesos in self._e.apertura.values() for e in pesos} | {e for _, e in self.entidades_nuevas}
        if entidad not in existentes:
            raise ErrorDeAjuste(f"No hay ninguna entidad {entidad} en la apertura del mes anterior.")
        def cambio():
            ajuste = Ajuste("prender_entidad" if activo else "apagar_entidad", entidad, autor, cuando, motivo)
            if activo:
                self.entidades_apagadas.pop(entidad, None)
            else:
                self.entidades_apagadas[entidad] = ajuste
            return ajuste
        self._aplicar(cambio)

    def asignar_porcentaje(self, canal: str, entidad: str, porcentaje: str | None, autor: str, cuando: datetime,
                           motivo: str) -> None:
        """
        Base de cálculo de una entidad en un canal: un % manual (vale para todos los SKUs
        del canal, en kilos y en pesos) o, con `porcentaje` vacío, el histórico.
        """
        motivo = _motivo(motivo)
        canal = self._canal(canal)
        if entidad not in self._en_el_canal(canal):
            raise ErrorDeAjuste(f"{entidad} no está en la apertura de {canal}.")
        valor = self._validar_porcentaje(canal, entidad, porcentaje)
        if valor is None and (canal, entidad) in self.entidades_nuevas:
            raise ErrorDeAjuste(f"{entidad} es nueva y no tiene historia: necesita un %. Para sacarla, eliminala.")
        if valor is None and (canal, entidad) not in self.porcentajes:
            raise ErrorDeAjuste(f"{entidad} ya va por histórico en {canal}.")

        def cambio():
            detalle = f"{entidad} en {canal}: " + (f"{a_texto(valor)}%" if valor is not None else "por histórico")
            ajuste = Ajuste("porcentaje", detalle, autor, cuando, motivo)
            if valor is None:
                self.porcentajes.pop((canal, entidad), None)
            else:
                self.porcentajes[(canal, entidad)] = (valor, ajuste)
            return ajuste
        self._aplicar(cambio)

    def agregar_entidad(self, canal: str, entidad: str, porcentaje: str | None, autor: str, cuando: datetime,
                        motivo: str) -> None:
        """
        Alta de un vendedor o distribuidor en un canal que se abre (supuesto B2). No tiene
        historia: entra con un % manual, en todas las celdas del canal que se abren.
        """
        motivo = _motivo(motivo)
        canal = self._canal(canal)
        entidad = " ".join((entidad or "").split())
        if not entidad:
            raise ErrorDeAjuste("Falta el nombre del distribuidor o vendedor.")
        if not self._se_abre(canal):
            raise ErrorDeAjuste(f"{canal} no se abre debajo del canal: no tiene distribuidores ni vendedores.")
        # El ON/OFF es por nombre en todos los canales: dos con el mismo nombre se apagarían juntos.
        donde = sorted({c for c, e in self._todas_las_entidades() if normalizar(e) == normalizar(entidad)})
        if donde:
            raise ErrorDeAjuste(f"Ya hay un distribuidor o vendedor llamado {entidad} (en {', '.join(donde)}). "
                                f"Usá otro nombre para distinguirlos.")
        valor = _porcentaje(porcentaje, "la entidad")
        if valor is None or valor == 0:
            raise ErrorDeAjuste(f"{entidad} es nueva y no tiene historia: necesita un % mayor que 0 para recibir algo.")
        valor = self._validar_porcentaje(canal, entidad, porcentaje)

        def cambio():
            ajuste = Ajuste("agregar_entidad", f"{entidad} en {canal}: {a_texto(valor)}%", autor, cuando, motivo)
            self.entidades_nuevas[(canal, entidad)] = ajuste
            self.porcentajes[(canal, entidad)] = (valor, ajuste)
            return ajuste
        self._aplicar(cambio)

    def eliminar_entidad(self, canal: str, entidad: str, autor: str, cuando: datetime, motivo: str) -> None:
        """Saca una entidad dada de alta en la herramienta. Las del archivo se apagan, no se eliminan."""
        motivo = _motivo(motivo)
        canal = self._canal(canal)
        if (canal, entidad) not in self.entidades_nuevas:
            raise ErrorDeAjuste(f"{entidad} viene del mes anterior: no se elimina, se apaga.")

        def cambio():
            del self.entidades_nuevas[(canal, entidad)]
            self.porcentajes.pop((canal, entidad), None)
            self.entidades_apagadas.pop(entidad, None)  # el nombre es único: no prende a nadie más
            return Ajuste("eliminar_entidad", f"{entidad} en {canal}", autor, cuando, motivo)
        self._aplicar(cambio)

    def _se_abre(self, canal: str) -> bool:
        return any(normalizar(c) == normalizar(canal) for _, c in self._e.apertura)

    def _todas_las_entidades(self) -> set[tuple[str, str]]:
        """(canal, entidad) de la apertura del mes anterior y de las altas."""
        return {(c, e) for (_, c), pesos in self._e.apertura.items() for e in pesos} | set(self.entidades_nuevas)

    def _en_el_canal(self, canal: str) -> set[str]:
        """Las entidades del canal: las de la apertura del mes anterior y las dadas de alta."""
        return {e for c, e in self._todas_las_entidades() if normalizar(c) == normalizar(canal)}

    def _validar_porcentaje(self, canal: str, entidad: str, porcentaje: str | None) -> Decimal | None:
        valor = _porcentaje(porcentaje, "la entidad")
        if valor is None:
            return None
        if valor == 0:
            raise ErrorDeAjuste("El % tiene que ser mayor que 0. Para que no reciba nada, apagala.")
        otros = sum((p for (c, e), (p, _) in self.porcentajes.items() if c == canal and e != entidad), Decimal(0))
        if otros + valor > 100:
            raise ErrorDeAjuste(f"Los % de {canal} sumarían {a_texto(otros + valor)}%: no pueden pasar de 100.")
        return valor

    def _nombres_de_canal(self) -> dict[str, str]:
        """Nombre normalizado -> nombre en los totales por canal."""
        return {normalizar(c): c for c in (self._e.canales or {})}

    def _canal(self, canal: str) -> str:
        """El canal con el nombre de los totales por canal: "cordoba" es "Córdoba"."""
        por_nombre = self._nombres_de_canal()
        if normalizar(canal) not in por_nombre:
            raise ErrorDeAjuste(f"{canal} no está en los totales por canal.")
        return por_nombre[normalizar(canal)]

    def _porcentajes_vigentes(self) -> tuple[dict[tuple[str, str], Decimal], list[Problema]]:
        """
        Los % que aplican con las entradas actuales. Uno cuyo canal o entidad ya no está
        (se volvió a cargar el input 2 o la base) no se aplica y se avisa, no se pierde en silencio.
        """
        vigentes, avisos = {}, []
        for (canal, entidad), (valor, _) in sorted(self.porcentajes.items()):
            if canal in (self._e.canales or {}) and self._se_abre(canal) and entidad in self._en_el_canal(canal):
                vigentes[(canal, entidad)] = valor
            else:
                avisos.append(Problema("aviso", f"El {a_texto(valor)}% de {entidad} en {canal} no se aplica: ya no está en "
                                                f"los totales por canal o en el mes anterior. Revisalo en la apertura.",
                                       bloque="apertura", canal=canal))
        return vigentes, avisos

    def fijas(self, unidad: str) -> dict[Celda, Fijada]:
        return dict(self._fijas[unidad])

    def fijar(self, unidad: str, sku: str, canal: str, monto: str, autor: str, cuando: datetime,
              motivo: str) -> None:
        motivo = _motivo(motivo)
        decimales = self._unidad(unidad)
        if self.faltan():
            raise ErrorDeAjuste(f"Falta cargar: {', '.join(self.faltan())}.")
        objetivos, canales = self.objetivos_vigentes(), self._e.canales
        valor = numero(monto) if isinstance(monto, str) else None
        if valor is None:
            raise ErrorDeAjuste(f"'{monto}' no es un número.")
        if valor < 0:
            raise ErrorDeAjuste("El valor no puede ser negativo.")
        paso = Decimal(1).scaleb(-decimales)
        if valor % paso != 0:
            raise ErrorDeAjuste(f"{unidad} admite como máximo {decimales} decimales.")
        if sku not in objetivos or sku in self.apagados_skus:
            raise ErrorDeAjuste(f"El SKU {sku} no está en el reparto de este mes.")
        if canal not in canales:
            raise ErrorDeAjuste(f"El canal {canal} no está en los totales por canal.")
        if not self._se_vende(sku, canal):
            raise ErrorDeAjuste(f"El SKU {sku} no se vende en {canal}: no se puede fijar.")
        objetivo = objetivos[sku].kilos if unidad == "kilos" else objetivos[sku].nns
        total_canal = canales[canal].kilos if unidad == "kilos" else canales[canal].plata
        if objetivo is not None and valor > objetivo:
            raise ErrorDeAjuste(f"El valor supera el objetivo del SKU {sku} ({_con_unidad(objetivo, unidad)}).")
        if total_canal is not None and valor > total_canal:
            raise ErrorDeAjuste(f"El valor supera el total del canal {canal} ({_con_unidad(total_canal, unidad)}).")

        def cambio():
            ajuste = Ajuste("fijar", f"{sku} × {canal} = {_con_unidad(valor.quantize(paso), unidad)}", autor, cuando, motivo)
            self._fijas[unidad][(sku, canal)] = Fijada(valor.quantize(paso), ajuste)
            return ajuste
        self._aplicar(cambio)

    def desfijar(self, unidad: str, sku: str, canal: str, autor: str, cuando: datetime, motivo: str) -> None:
        motivo = _motivo(motivo)
        self._unidad(unidad)
        if (sku, canal) not in self._fijas[unidad]:
            raise ErrorDeAjuste(f"La celda {sku} × {canal} no está fijada en {unidad}.")
        def cambio():
            del self._fijas[unidad][(sku, canal)]
            return Ajuste("desfijar", f"{sku} × {canal} en {'kilos' if unidad == 'kilos' else 'pesos'}", autor, cuando, motivo)
        self._aplicar(cambio)

    def elegir_fila(self, sku: str, fila: int, autor: str, cuando: datetime, motivo: str) -> None:
        """Un SKU repetido en el objetivo de Contraloría: cuál de sus filas vale."""
        motivo = _motivo(motivo)
        o = (self._e.objetivos or {}).get(sku)
        if o is None or not o.alternativas:
            raise ErrorDeAjuste(f"El SKU {sku} no está repetido en el objetivo de Contraloría.")
        filas = [x.fila for x in [o, *o.alternativas]]
        if fila not in filas:
            raise ErrorDeAjuste(f"El SKU {sku} está en las filas {', '.join(map(str, filas))}, no en la {fila}.")

        def cambio():
            ajuste = Ajuste("elegir_fila", f"{sku}: vale la fila {fila} del objetivo de Contraloría", autor, cuando,
                            motivo)
            self.filas_elegidas[sku] = (fila, ajuste)
            return ajuste
        self._aplicar(cambio)

    def elegir_canales(self, sku: str, canales, autor: str, cuando: datetime, motivo: str) -> None:
        """En qué canales se vende un SKU (el nuevo sin historia, o para limitar uno que ya tenía)."""
        motivo = _motivo(motivo)
        if self._e.objetivos is None or sku not in self._e.objetivos:
            raise ErrorDeAjuste(f"El SKU {sku} no está en el objetivo de Contraloría.")
        pedidos = [c for c in (canales or []) if c and c.strip()]
        if not pedidos:
            raise ErrorDeAjuste("Elegí al menos un canal.")
        por_nombre = self._nombres_de_canal()
        faltan = [c for c in pedidos if normalizar(c) not in por_nombre]
        if faltan:
            raise ErrorDeAjuste(f"No están en los totales por canal: {', '.join(faltan)}.")
        elegidos = frozenset(por_nombre[normalizar(c)] for c in pedidos)

        def cambio():
            ajuste = Ajuste("elegir_canales", f"{sku} se vende en {', '.join(sorted(elegidos))}", autor, cuando, motivo)
            self.canales_sku[sku] = (elegidos, ajuste)
            return ajuste
        self._aplicar(cambio)

    def quitar_canales(self, sku: str, autor: str, cuando: datetime, motivo: str) -> None:
        motivo = _motivo(motivo)
        if sku not in self.canales_sku:
            raise ErrorDeAjuste(f"Para el SKU {sku} no se eligió dónde se vende.")

        def cambio():
            del self.canales_sku[sku]
            return Ajuste("quitar_canales", f"{sku}: vuelve a los canales del mes anterior", autor, cuando, motivo)
        self._aplicar(cambio)

    def _se_vende(self, sku: str, canal: str) -> bool:
        """Por lo que dijo el planner, si lo dijo; si no, por el mes anterior."""
        if sku in self.canales_sku:
            return canal in self.canales_sku[sku][0]
        return (sku, canal) in self._e.base

    def objetivos_vigentes(self) -> dict | None:
        """El objetivo de cada SKU con las filas elegidas donde estaba repetido."""
        if self._e.objetivos is None:
            return None
        vigentes = {}
        for sku, o in self._e.objetivos.items():
            fila = self.filas_elegidas.get(sku, (o.fila, None))[0]
            elegido = next(x for x in [o, *o.alternativas] if x.fila == fila)
            # La del archivo manda; si no trae, la asignada en la herramienta y si no, la del mes anterior.
            if elegido.categoria is None and (sku in self.categorias or sku in self._e.categorias_base):
                elegido = replace(elegido, categoria=self.categorias.get(sku) or self._e.categorias_base[sku])
            vigentes[sku] = elegido
        return vigentes

    def canales_que_se_abren(self) -> dict[str, bool]:
        """Los canales que tienen apertura en el mes anterior, y si hoy se abren o cierran en el canal."""
        por_nombre = self._nombres_de_canal()
        con_apertura = {por_nombre.get(normalizar(c), c) for c in {c for _, c in self._e.apertura}}
        return {c: c not in self.canales_cerrados for c in sorted(con_apertura)}

    def cambiar_apertura_canal(self, canal: str, abre: bool, autor: str, cuando: datetime, motivo: str) -> None:
        """Un canal que se abre en el archivo se cierra en el canal, o vuelve a abrirse."""
        motivo = _motivo(motivo)
        canal = self._canal(canal)
        if not self._se_abre(canal):
            raise ErrorDeAjuste(f"{canal} no se abre debajo del canal en el mes anterior: no hay nada que cerrar.")
        if abre == (canal not in self.canales_cerrados):
            raise ErrorDeAjuste(f"{canal} ya {'se abre' if abre else 'cierra en el canal'}.")

        def cambio():
            self.canales_cerrados = self.canales_cerrados - {canal} if abre else self.canales_cerrados | {canal}
            texto = "se abre de nuevo" if abre else "cierra en el canal, sin apertura"
            return Ajuste("abrir_canal" if abre else "cerrar_canal", f"{canal} {texto}", autor, cuando, motivo)
        self._aplicar(cambio)

    def sin_categoria(self) -> list[str]:
        """Los SKUs del mes sin categoría (ni en el archivo ni asignada): no entran en ninguna regla."""
        return sorted(sku for sku, o in (self.objetivos_vigentes() or {}).items()
                      if o.categoria is None and sku not in self.apagados_skus and o.kilos > 0)

    def asignar_categorias(self, categorias, autor: str, cuando: datetime, motivo: str) -> None:
        """
        La categoría de uno o varios SKUs: un dict {sku: categoría} o un Excel con SKU y
        Categoría. Queda para los meses siguientes.
        """
        motivo = _motivo(motivo)
        if not isinstance(categorias, dict):
            categorias = _leer(leer_categorias, categorias)
        nuevas = {_codigo(sku): " ".join(str(c or "").split()) for sku, c in categorias.items() if _codigo(sku)}
        if not nuevas:
            raise ErrorDeAjuste("No hay ninguna categoría para asignar.")
        vacias = sorted(sku for sku, c in nuevas.items() if not c)
        if vacias:
            raise ErrorDeAjuste(f"Falta la categoría de {', '.join(vacias)}.")

        def cambio():
            self.categorias = {**self.categorias, **nuevas}
            detalle = (f"{len(nuevas)} SKUs" if len(nuevas) > 1 else
                       f"SKU {next(iter(nuevas))}: {next(iter(nuevas.values()))}")
            return Ajuste("asignar_categorias", detalle, autor, cuando, motivo)
        self._aplicar(cambio)

    # --- reglas -------------------------------------------------------------

    def agregar_regla(self, canal: str, categorias, limite: str, kilos: str | None, nns: str | None,
                      autor: str, cuando: datetime, motivo: str) -> str:
        motivo = _motivo(motivo)
        id_ = f"R{self._proxima_regla}"
        regla = _regla(id_, canal, categorias, limite, kilos, nns)

        def cambio():
            self._proxima_regla += 1
            ajuste = Ajuste("agregar_regla", _describir(regla), autor, cuando, motivo)
            self.reglas[id_] = ReglaCargada(regla, ajuste)
            return ajuste
        self._aplicar(cambio)
        return id_

    def editar_regla(self, id_: str, canal: str, categorias, limite: str, kilos: str | None, nns: str | None,
                     autor: str, cuando: datetime, motivo: str) -> None:
        motivo = _motivo(motivo)
        if id_ not in self.reglas:
            raise ErrorDeAjuste(f"No hay ninguna regla {id_}.")
        regla = _regla(id_, canal, categorias, limite, kilos, nns)

        def cambio():
            ajuste = Ajuste("editar_regla", _describir(regla), autor, cuando, motivo)
            self.reglas[id_] = ReglaCargada(regla, ajuste)
            return ajuste
        self._aplicar(cambio)

    def eliminar_regla(self, id_: str, autor: str, cuando: datetime, motivo: str) -> None:
        motivo = _motivo(motivo)
        if id_ not in self.reglas:
            raise ErrorDeAjuste(f"No hay ninguna regla {id_}.")

        def cambio():
            regla = self.reglas.pop(id_).regla
            return Ajuste("eliminar_regla", _describir(regla), autor, cuando, motivo)
        self._aplicar(cambio)

    # --- de un mes al siguiente ---------------------------------------------

    def foto(self) -> dict:
        """
        Lo que un mes aprobado le pasa al siguiente, en JSON: su reparto SKU × canal y cómo se
        abrió cada canal (la base del mes siguiente), los totales por canal, las reglas, los %
        manuales y las entidades apagadas. Los montos van como texto, para no pasar por float.
        """
        r = self._exigir_recorrido()
        if self.aprobado is None or r.kilos.celdas is None:
            raise ErrorDeAjuste("Solo un móvil aprobado pasa al mes siguiente.")
        return {
            "base": [[sku, canal, str(v)] for (sku, canal), v in sorted(r.kilos.celdas.items())],
            # Lo que valió cada kilo en el reparto aprobado; donde no hubo, el precio que ya traía.
            "precios": [[sku, canal, str(p)] for (sku, canal), p in sorted(self._precios_aprobados(r).items())],
            "apertura": [[sku, canal, h.entidad, str(h.valores["kilos"].monto)]
                         for (sku, canal), raiz in sorted(r.aperturas.items()) for h in raiz.hijos],
            # Lo que facturó cada entidad en el aprobado: abre los pesos del mes siguiente.
            "apertura_plata": [[sku, canal, h.entidad, str(h.valores["nns"].monto)]
                               for (sku, canal), raiz in sorted(r.aperturas.items()) for h in raiz.hijos],
            "totales": [[c, str(t.kilos), None if t.plata is None else str(t.plata)]
                        for c, t in self._e.canales.items()],
            "reglas": [[x.regla.id, x.regla.canal, sorted(x.regla.categorias), x.regla.limite,
                        None if x.regla.kilos is None else str(x.regla.kilos),
                        None if x.regla.nns is None else str(x.regla.nns)] for x in self.reglas.values()],
            "porcentajes": [[c, e, str(p)] for (c, e), (p, _) in sorted(self.porcentajes.items())],
            "apagadas": sorted(self.entidades_apagadas),
            "canales_cerrados": sorted(self.canales_cerrados),
            # Las asignadas y las que trajo el archivo: el mes siguiente puede venir sin categoría.
            "categorias": {**self.categorias, **{k: o.categoria for k, o in (self.objetivos_vigentes() or {}).items()
                                                 if o.categoria}},
        }

    def _precios_aprobados(self, r: Recorrido) -> dict[Celda, Decimal]:
        precios = dict(self._e.precios)
        for (sku, canal), kilos in r.kilos.celdas.items():
            nns = (r.plata.celdas or {}).get((sku, canal)) if r.plata else None
            if kilos and nns:
                precios[(sku, canal)] = nns / kilos
        return precios

    def heredar(self, foto: dict, de: str, autor: str, cuando: datetime) -> None:
        """
        Arranca el mes desde el aprobado de `de`: su reparto es el mes anterior y se heredan
        totales por canal, reglas, % y entidades apagadas. Falta el objetivo de Contraloría.
        """
        base = {(sku, canal): Decimal(v) for sku, canal, v in foto["base"]}
        apertura: dict[Celda, dict[str, Decimal]] = {}
        for sku, canal, entidad, v in foto["apertura"]:
            apertura.setdefault((sku, canal), {})[entidad] = Decimal(v)
        apertura_plata: dict[Celda, dict[str, Decimal]] = {}
        for sku, canal, entidad, v in foto.get("apertura_plata", []):
            apertura_plata.setdefault((sku, canal), {})[entidad] = Decimal(v)
        canales = {c: TotalCanal(Decimal(k), None if p is None else Decimal(p)) for c, k, p in foto["totales"]}
        precios = {(sku, canal): Decimal(p) for sku, canal, p in foto.get("precios", [])}

        de = nombre_mes(de)

        def cambio():
            ajuste = Ajuste("heredar", f"Arrancó desde el móvil aprobado de {de}", autor, cuando)
            self._e.base, self._e.apertura, self._e.problemas_base = base, apertura, []
            self._e.precios, self._e.apertura_plata = precios, apertura_plata
            self._e.archivo_base = f"Móvil aprobado de {de}"
            self._e.canales, self._e.problemas2, self._e.archivo2 = canales, [], f"Totales de {de}"
            self._e.totales_del_base = True
            for id_, canal, categorias, limite, kilos, nns in foto["reglas"]:
                self.reglas[id_] = ReglaCargada(_regla(id_, canal, categorias, limite, kilos, nns), ajuste)
            self._proxima_regla = 1 + max((int(i[1:]) for i in self.reglas), default=0)
            self.porcentajes = {(c, e): (Decimal(p), ajuste) for c, e, p in foto["porcentajes"]}
            self.entidades_apagadas = {e: ajuste for e in foto["apagadas"]}
            self.categorias = dict(foto["categorias"])
            self.canales_cerrados = frozenset(foto["canales_cerrados"])
            return ajuste
        self._aplicar(cambio)
        self._antes_del_ultimo = self.ultimo_cambio = None  # arrancar el mes es una decisión, como aprobar: no se deshace

    # --- revisión por etapa -------------------------------------------------

    def etapas(self) -> tuple[str, ...]:
        """Las que aplican: si ningún canal se abre debajo, solo la etapa por canal."""
        return ETAPAS if self.recorrido is not None and self.recorrido.aperturas else ETAPAS[:1]

    def revisar_etapa(self, etapa: str, autor: str, cuando: datetime) -> None:
        """El OK del planner a una etapa. En orden: la anterior tiene que estar revisada."""
        self._exigir_borrador()
        if etapa not in self.etapas():
            raise ErrorDeAjuste(f"No hay una etapa {etapa} para revisar.")
        if not self._cierra():
            raise ErrorDeAjuste("Para dar por revisada una etapa, kilos y pesos tienen que cerrar.")
        if etapa in self.revisadas:
            raise ErrorDeAjuste(f"La etapa {_NOMBRE_ETAPA[etapa]} ya está revisada.")
        if etapa == "apertura" and "canal" not in self.revisadas:
            raise ErrorDeAjuste("Primero revisá la etapa por canal: lo de abajo sale de ahí.")
        antes = self._respaldo()
        self.revisadas[etapa] = Ajuste("revisar_etapa", f"Revisó la etapa {_NOMBRE_ETAPA[etapa]}", autor, cuando)
        self.historial.append(self.revisadas[etapa])
        # Es lo último que hizo el planner: Deshacer saca este OK y nada más.
        self._antes_del_ultimo, self.ultimo_cambio = antes, self.revisadas[etapa]

    def _invalidar_etapas(self, accion: str) -> None:
        desde = "apertura" if accion in _DEBAJO_DEL_CANAL else "canal"
        for etapa in ETAPAS[ETAPAS.index(desde):]:
            self.revisadas.pop(etapa, None)

    def _cierra(self) -> bool:
        r = self.recorrido
        return not (r is None or r.kilos.celdas is None or r.plata is None or r.plata.celdas is None)

    # --- aprobación ---------------------------------------------------------

    def aprobar(self, autor: str, cuando: datetime) -> None:
        """Solo si kilos y pesos cierran. Desde acá el móvil es de solo lectura."""
        self._exigir_borrador()
        if not self._cierra():
            raise ErrorDeAjuste("Para aprobar, kilos y pesos tienen que cerrar.")
        faltan = [e for e in self.etapas() if e not in self.revisadas]
        if faltan:
            raise ErrorDeAjuste(f"Falta revisar la etapa {' y la '.join(_NOMBRE_ETAPA[e] for e in faltan)}.")
        self.aprobado = Ajuste("aprobar", "Aprobó el móvil", autor, cuando)
        self.historial.append(self.aprobado)
        self._antes_del_ultimo = self.ultimo_cambio = None  # aprobar no se deshace

    def reabrir(self, autor: str, cuando: datetime, motivo: str) -> None:
        """Vuelve a borrador para poder cambiarlo (supuesto, A16: se puede reabrir)."""
        motivo = _motivo(motivo)
        if not self.es_ultimo:
            raise ErrorDeAjuste("Solo se puede reabrir el último mes: este ya es la base del siguiente.")
        if self.aprobado is None:
            raise ErrorDeAjuste("El móvil no está aprobado: ya se puede cambiar.")
        self.aprobado = None
        self.historial.append(Ajuste("reabrir", "Volvió el móvil a borrador", autor, cuando, motivo))

    def _exigir_borrador(self) -> None:
        if not self.es_ultimo:
            raise ErrorDeAjuste("Es un mes anterior: es de solo lectura.")
        if self.aprobado is not None:
            raise ErrorDeAjuste("El móvil está aprobado: para cambiarlo, reabrilo.")

    # --- deshacer -----------------------------------------------------------

    def deshacer(self, autor: str, cuando: datetime) -> None:
        """
        Vuelve al estado de antes del último cambio. No borra el historial: suma un
        ajuste "deshacer". Una sola vez; se habilita de nuevo con el próximo cambio.
        """
        if self.ultimo_cambio is None:
            raise ErrorDeAjuste("No hay ningún cambio para deshacer.")
        proxima = self._proxima_regla  # ponytail: los ids de regla no se reusan, el historial los nombra
        self._restaurar(self._antes_del_ultimo)
        self._proxima_regla = proxima
        self.historial.append(Ajuste("deshacer", f"Deshizo: {self.ultimo_cambio.detalle}", autor, cuando))
        self._antes_del_ultimo = self.ultimo_cambio = None

    @property
    def recorrido(self) -> Recorrido | None:
        if self._sucio:
            self._recorrido, self._sucio = self._recalcular(), False
        return self._recorrido

    # --- interno ------------------------------------------------------------

    def _respaldo(self) -> dict:
        """Todo el estado, menos lo que no se deshace: un campo nuevo entra solo."""
        # Se copian los contenedores que se modifican en el lugar; el resto (el resultado calculado, números,
        # frozensets) se guarda tal cual.
        respaldo = {k: copy.copy(v) if isinstance(v, (dict, _Entradas)) else v
                    for k, v in vars(self).items() if k not in _NO_SE_DESHACE}
        respaldo["_fijas"] = {u: dict(f) for u, f in self._fijas.items()}
        return respaldo

    def _restaurar(self, respaldo: dict) -> None:
        self.__dict__.update(respaldo)

    def _unidad(self, unidad: str) -> int:
        if unidad not in UNIDADES:
            raise ErrorDeAjuste(f"Unidad desconocida: {unidad}. Usar kilos o plata.")
        return UNIDADES[unidad]

    def _exigir_recorrido(self) -> Recorrido:
        if self.recorrido is None:
            raise ErrorDeAjuste(f"Falta cargar: {', '.join(self.faltan())}.")
        return self.recorrido

    def _aplicar(self, cambio) -> None:
        """
        Aplica un cambio como transacción: si recalcular falla, el estado vuelve a como
        estaba antes y no queda nada a medias. Si sale bien, va al historial.
        """
        self._exigir_borrador()
        respaldo = self._respaldo()
        try:
            ajuste = cambio()
            if self.diferir:
                self._sucio = True
            else:
                self._recorrido, self._sucio = self._recalcular(), False
        except Exception:
            self._restaurar(respaldo)
            raise
        self.historial.append(ajuste)
        self._invalidar_etapas(ajuste.accion)
        self._antes_del_ultimo, self.ultimo_cambio = respaldo, ajuste

    def _fijas_vigentes(self, unidad: str, canales: dict | None = None) -> dict[Celda, Decimal]:
        """
        Las celdas fijadas que aplican con las entradas y el ON/OFF actuales. Las de un
        SKU apagado o que ya no está quedan en espera: vuelven si el SKU se prende.
        """
        e, objetivos = self._e, self.objetivos_vigentes()
        return {
            (sku, canal): f.valor for (sku, canal), f in self._fijas[unidad].items()
            if sku in objetivos and sku not in self.apagados_skus and objetivos[sku].kilos > 0
            and canal in (e.canales if canales is None else canales) and self._se_vende(sku, canal)
        }

    def _recalcular(self, canales: dict[str, TotalCanal] | None = None) -> Recorrido | None:
        """El recorrido con las entradas de la sesión; `canales` reemplaza los totales por canal (solo lee)."""
        canales = self._e.canales if canales is None else canales
        if self._e.objetivos is None or self._e.base is None or canales is None:
            return None
        try:
            # Un repetido ya resuelto no se vuelve a informar: la decisión quedó en el historial.
            problemas1 = [p for p in self._e.problemas1
                          if not (p.tipo == "sku_repetido" and p.sku in self.filas_elegidas)]
            porcentajes, avisos = self._porcentajes_vigentes()
            cerrados = {normalizar(c) for c in self.canales_cerrados}
            sin = self.sin_categoria()
            if sin:  # uno solo para todos: con el template sin categoría, serían decenas
                avisos.append(Problema(
                    "aviso", f"{len(sin)} SKUs no tienen categoría: no entran en ninguna regla. Asignales una.",
                    bloque="input1", tipo="sin_categoria"))
            return armar(
                self.objetivos_vigentes(),
                canales,
                self._e.base,
                apagados=set(self.apagados_skus),
                fijas_kilos=self._fijas_vigentes("kilos", canales),
                fijas_plata=self._fijas_vigentes("plata", canales),
                problemas=problemas1 + self._e.problemas2 + self._e.problemas_base + avisos,
                apertura={k: v for k, v in self._e.apertura.items() if normalizar(k[1]) not in cerrados},
                entidades_apagadas=set(self.entidades_apagadas),
                reglas=[r.regla for r in self.reglas.values()],
                canales_sku={k: c for k, (c, _) in self.canales_sku.items()},
                porcentajes=porcentajes,
                precios=self._e.precios,
                apertura_plata={k: v for k, v in self._e.apertura_plata.items() if normalizar(k[1]) not in cerrados},
            )
        except ErrorDeCruce as e:
            raise ErrorDeAjuste(str(e)) from e


def _con_unidad(valor: Decimal, unidad: str) -> str:
    return f"{a_texto(valor)} kg" if unidad == "kilos" else f"$ {a_texto(valor)}"


_NOMBRE_LIMITE = {"tope": "tope", "minimo": "mínimo", "fijo": "fijo"}


def _regla(id_, canal, categorias, limite, kilos, nns) -> Regla:
    """Valida lo que cargó el planner. Una regla que se puede leer pero no cumplir no es un error."""
    canal = (canal or "").strip()
    if not canal:
        raise ErrorDeAjuste("La regla necesita un canal.")
    categorias = frozenset(c.strip() for c in (categorias or []) if c and c.strip())
    if not categorias:
        raise ErrorDeAjuste("La regla necesita al menos una categoría.")
    if limite not in LIMITES:
        raise ErrorDeAjuste(f"Límite desconocido: {limite}. Usar tope, mínimo o fijo.")
    pct_kilos, pct_nns = _porcentaje(kilos, "kilos"), _porcentaje(nns, "NNS")
    if pct_kilos is None and pct_nns is None:
        raise ErrorDeAjuste("La regla necesita un % para kilos, para NNS o para los dos.")
    return Regla(id_, canal, categorias, limite, pct_kilos, pct_nns)


def _porcentaje(texto: str | None, unidad: str) -> Decimal | None:
    if texto is None or not str(texto).strip():
        return None  # en esa unidad la regla no aplica
    valor = numero(str(texto).replace("%", ""))
    if valor is None:
        raise ErrorDeAjuste(f"El % de {unidad} ('{texto}') no es un número.")
    if not 0 <= valor <= 100:
        raise ErrorDeAjuste(f"El % de {unidad} tiene que estar entre 0 y 100.")
    return valor


def _describir(r: Regla) -> str:
    partes = [f"{a_texto(p)}% {u}" for p, u in ((r.kilos, "kilos"), (r.nns, "NNS")) if p is not None]
    return f"{r.id}: {r.canal} · {' + '.join(sorted(r.categorias))} · {_NOMBRE_LIMITE[r.limite]} {' y '.join(partes)}"


def _motivo(motivo: str | None) -> str:
    texto = (motivo or "").strip()
    if not texto:
        raise ErrorDeAjuste("Todo ajuste necesita un motivo: queda en el historial.")
    return texto


def _monto(texto: str, decimales: int) -> tuple[Decimal | None, str | None]:
    """Un monto escrito por el planner, o el motivo por el que no vale."""
    valor = numero(texto) if isinstance(texto, str) else None
    if valor is None:
        return None, "no es un número"
    if valor < 0:
        return None, "no puede ser negativo"
    if valor % Decimal(1).scaleb(-decimales) != 0:
        return None, f"admite como máximo {decimales} decimales"
    return valor, None


def _leer(lector, origen):
    """Lee una entrada; si no se puede, falla sin tocar lo que ya estaba cargado."""
    try:
        return lector(origen)
    except ErrorDeEntrada as e:
        raise ErrorDeAjuste(str(e)) from e
