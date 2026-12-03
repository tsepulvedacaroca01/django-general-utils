"""
Parche de compatibilidad entre `model_utils.FieldTracker` y PKs generadas en Python
(`uuid7`, ver `BaseV2`/`BaseV3`).

`FieldInstanceTracker.set_saved_fields()` usa `not instance.pk` para decidir si una
instancia es "nueva" (sin estado previo conocido, `saved_data = {}`) o si ya tiene un
estado guardado que capturar (`saved_data = self.current()`). Esa heurística asume que un
PK truthy implica que la fila existe (fue cargada desde la base o ya se guardó). Con PKs
enteras autoincrementales (`BaseModel`) eso es cierto: `pk` es `None` hasta el `INSERT`.

Con `uuid7` como `default` del campo PK (`BaseV2`/`BaseV3`), el PK ya tiene un valor válido
al construir la instancia en Python, ANTES de cualquier guardado — `set_saved_fields()` cree
erróneamente que esos valores recién construidos son el estado "guardado", rompiendo
cualquier lógica que dependa de `tracker.previous(field)`/`tracker.has_changed(field)` para
distinguir creación de actualización (ver `CheckFlowStatusConstraint`, que usa exactamente
eso para permitir que una `post_save` de creación cambie un campo controlado por flujo sin
disparar una validación de transición inválida).

Se parchea a `instance._state.adding`, que sí distingue correctamente "nunca guardada" —
con una salvedad: `Model.from_db()` (el método que usa CUALQUIER carga de QuerySet) llama a
`cls(*values)` ANTES de corregir `_state.adding = False` en la instancia resultante. En ese
instante (dentro de `__init__`, que es donde `FieldTracker` inicializa el tracker de cada
instancia) `_state.adding` sigue en `True` (el valor por defecto). Sin compensar esto,
CUALQUIER objeto cargado desde la base perdería su snapshot del tracker — `saved_data`
quedaría vacío, y `has_changed()` reportaría `True` para todos los campos de cualquier
instancia recién cargada, sin haber cambiado nada.

Se compensa reinyectando `Model.from_db` (una única vez, a nivel de `django.db.models.Model`
— lo heredan todos los modelos del proyecto, no hace falta tocar cada metaclase) para volver
a llamar `tracker.set_saved_fields()` justo después de que Django corrija `_state.adding`.

Importado desde `django_general_utils/models/__init__.py`, se ejecuta una sola vez al
importar el paquete — antes de que cualquier modelo del proyecto ejecute una query real.

Segunda parte: costo del tracker por instancia cargada (sin cambiar su semántica)
---------------------------------------------------------------------------------
Todo modelo concreto lleva un `FieldTracker` sobre TODAS sus columnas, así que cargar N filas
paga el tracker N veces: en una lista con relaciones (`select_related`/`Prefetch`) eran ~25 000
«campos rastreados» por página de 250 filas, y el tracker llegaba a ser ~45 % de la request. El
costo viene de dos lugares de `model_utils`, ambos sin efecto observable:

1. `DescriptorWrapper.__get__`/`__set__` (el wrapper que `model_utils` instala en la CLASE por cada
   campo rastreado) llaman a `instance.get_deferred_fields()` en cada lectura y escritura del
   atributo. Eso recorre todas las columnas (O(columnas)), o sea O(columnas²) por instancia. Un
   campo ya cargado está en `instance.__dict__` y por definición no está diferido
   (`get_deferred_fields()` es justamente «las columnas que no están en `__dict__`»), así que basta
   mirar ahí; si no está, se delega tal cual al método original (rama de campos diferidos).
2. El snapshot de `set_saved_fields()` hace `deepcopy` de cada valor, también de los inmutables
   (`str`, `int`, `UUID`, `datetime`, `Decimal`…): para esos copiar es devolver el mismo valor. Se
   salta la copia solo cuando el tipo es EXACTAMENTE uno de esos (`type(v) in …`, no
   `isinstance`): una subclase, un `list`/`dict`/`set` o un `FieldFile` siguen pasando por
   `lightweight_deepcopy`, así que un JSON mutado en sitio sigue sin alterar el valor «guardado».

Si la versión instalada de `model_utils` no tiene `DescriptorWrapper` con la forma esperada, el
punto 1 se omite en silencio (el 2 vive en esta librería y no depende de ello). Ver
`tests/test_field_tracker_perf.py` — compara el estado observable del tracker con y sin estas
optimizaciones (`_use_fast_tracker(False)` restaura el comportamiento original de `model_utils`).

Interruptor: `settings.FAST_FIELD_TRACKER` (por defecto `True`). Con `False` el paquete arranca con el
comportamiento original de `model_utils`, sin tocar código: sirve para medir apagado/encendido sobre la
misma imagen y para volver atrás en producción. Se lee UNA vez, al importar el paquete.
"""
import inspect
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from django.conf import settings
from django.db.models import Model as DjangoModel
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.query_utils import DeferredAttribute
from model_utils import tracker as _model_utils_tracker
from model_utils.tracker import FieldInstanceTracker, lightweight_deepcopy

_ATOMIC_TYPES = frozenset(
    {str, int, float, bool, bytes, type(None), Decimal, UUID, date, datetime, time, timedelta}
)
_PASSTHROUGH_DESCRIPTORS = frozenset({DeferredAttribute, ForeignKeyDeferredAttribute})
_DIRECT_DICT_CACHE: dict[tuple[type, tuple[str, ...]], dict[str, tuple[str, bool]]] = {}


def _field_access_plan(tracker) -> dict[str, tuple[str, bool]]:
    """Map tracked field name -> (attname, safe_to_read_from_instance_dict)."""
    cls = tracker.instance.__class__
    cache_key = (cls, tuple(tracker.field_map))
    plan = _DIRECT_DICT_CACHE.get(cache_key)

    if plan is not None:
        return plan

    plan = {}

    for field, attr in tracker.field_map.items():
        desc = getattr(cls, attr, None)

        if _DescriptorWrapper is not None and isinstance(desc, _DescriptorWrapper):
            desc = desc.descriptor

        is_passthrough = type(desc) in _PASSTHROUGH_DESCRIPTORS
        plan[field] = (attr, is_passthrough)

    _DIRECT_DICT_CACHE[cache_key] = plan

    return plan


def _snapshot_value_original(value):
    return lightweight_deepcopy(value)


def _snapshot_value_fast(value):
    if type(value) in _ATOMIC_TYPES:
        return value

    return lightweight_deepcopy(value)


_snapshot_value = _snapshot_value_fast
_FAST_TRACKER_ACTIVE = True


def _set_saved_fields(self, fields=None):
    if self.instance._state.adding:
        self.saved_data = {}

        return

    if fields is None:
        if _FAST_TRACKER_ACTIVE:
            inst_dict = self.instance.__dict__
            saved = {}
            deferred = None
            snapshot = _snapshot_value

            for field, (attr, is_passthrough) in _field_access_plan(self).items():
                if is_passthrough and attr in inst_dict:
                    saved[field] = snapshot(inst_dict[attr])
                else:
                    if deferred is None:
                        deferred = self.deferred_fields

                    if field not in deferred:
                        saved[field] = snapshot(getattr(self.instance, attr))

            self.saved_data = saved

            return

        self.saved_data = self.current()
    else:
        self.saved_data.update(**self.current(fields=fields))

    for field, field_value in self.saved_data.items():
        self.saved_data[field] = _snapshot_value(field_value)


FieldInstanceTracker.set_saved_fields = _set_saved_fields

_DescriptorWrapper = getattr(_model_utils_tracker, 'DescriptorWrapper', None)


def _descriptor_wrapper_is_patchable():
    if _DescriptorWrapper is None:
        return False

    try:
        params = tuple(inspect.signature(_DescriptorWrapper.__init__).parameters)
    except (TypeError, ValueError):
        return False

    return params == ('self', 'field_name', 'descriptor', 'tracker_attname')


_PATCH_DESCRIPTOR_WRAPPER = _descriptor_wrapper_is_patchable()

if _PATCH_DESCRIPTOR_WRAPPER:
    _original_descriptor_get = _DescriptorWrapper.__get__
    _original_descriptor_set = _DescriptorWrapper.__set__


def _fast_descriptor_get(self, instance, owner):
    if instance is not None and self.field_name in instance.__dict__:
        return self.descriptor.__get__(instance, owner)

    return _original_descriptor_get(self, instance, owner)


def _fast_descriptor_set(self, instance, value):
    # Same tail as `model_utils`: a loaded field (in `__dict__`) is never deferred, and while the
    # instance is still being built (`_instance_initialized` not set yet) the deferred check is
    # computed but never used.
    if self.field_name in instance.__dict__ or not hasattr(instance, '_instance_initialized'):
        if hasattr(self.descriptor, '__set__'):
            self.descriptor.__set__(instance, value)
        else:
            instance.__dict__[self.field_name] = value

        return None

    return _original_descriptor_set(self, instance, value)


def _use_fast_tracker(enabled=True):
    """Switches the optimizations on/off (tests compare both); they are on at import time."""
    global _snapshot_value, _FAST_TRACKER_ACTIVE

    _FAST_TRACKER_ACTIVE = bool(enabled)
    _snapshot_value = _snapshot_value_fast if enabled else _snapshot_value_original

    if _PATCH_DESCRIPTOR_WRAPPER:
        _DescriptorWrapper.__get__ = _fast_descriptor_get if enabled else _original_descriptor_get
        _DescriptorWrapper.__set__ = _fast_descriptor_set if enabled else _original_descriptor_set


def _fast_tracker_enabled():
    return bool(getattr(settings, 'FAST_FIELD_TRACKER', True))


_use_fast_tracker(_fast_tracker_enabled())

_original_from_db = DjangoModel.from_db.__func__


@classmethod
def _from_db_with_tracker_resync(cls, db, field_names, values, *args, **kwargs):
    # Extra arguments are forwarded untouched: Django 6.1 added a keyword-only
    # `fetch_mode` to `Model.from_db`, and later versions may add more.
    instance = _original_from_db(cls, db, field_names, values, *args, **kwargs)
    tracker = getattr(instance, 'tracker', None)

    if tracker is not None:
        tracker.set_saved_fields()

    return instance


DjangoModel.from_db = _from_db_with_tracker_resync
