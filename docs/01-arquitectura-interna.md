# 01 — Arquitectura interna y decisiones de diseño

> Decisiones técnicas, parches internos, invariantes y hallazgos reales de `django-general-utils`. Leer antes de tocar modelos base, metaclases, constraints, `FieldTracker` o `AutoEagerLoadingMixin`.

---

## 1. `UUIDModelV3` y el comando `sync_id_as_code`

`models/uuid_v3.py::UUIDModelV3` hereda de `UUIDModelV2` y cambia dos cosas:
1. `uuid` (la PK) usa un `uuid7` propio (`utils/uuid7.py`, sin dependencia externa — Python `>=3.9` no tiene `uuid.uuid7` del stdlib, que recién llega en 3.14) en vez de `uuid4`.
2. `id_as_code` pasa de `queryable_property` anotada en cada query a `CharField` real con `db_index=True`.

`Meta.ordering = ('-uuid',)` (no `-created_at`) en `UUIDModelV3` porque con `uuid7` la PK ya es time-ordered — ordenar por ella reusa el índice de la PK en vez de pedir uno aparte. *(Ver § 2 para por qué `BaseV3` sobreescribe esto a `('-created_at',)`.)*

`id_as_code` se puebla solo (creación individual, `id` preseteado, retry por colisión y `bulk_create`) vía hooks no-op agregados a `UUIDModelV2` (`_on_id_assigned`/`_on_id_reset`/`_on_ids_assigned`, invocados justo donde ya se resuelve `id` en `save()`/`_assign_auto_ids`) — así V3 no duplica el locking/retry de V2, solo extiende esos hooks. Si se toca el flujo de asignación de `id` en `UUIDModelV2.save()`, verificar que los tres hooks se sigan llamando en los mismos puntos.

### Comando `sync_id_as_code` (`management/commands/sync_id_as_code.py`)

Detecta filas cuyo `id_as_code` guardado ya no coincide con lo que generarían `_ID_AS_CODE_PREFIX_`/`_SUFFIX_`/`_LENGTH_` **actuales** de cada subclase concreta de `UUIDModelV3`, y por cada app afectada escribe una migración de datos (`RunPython`) con esos valores horneados como literales — no toca el esquema (eso lo sigue generando `makemigrations` normal).

- Usa `apps.all_models` en vez de `apps.get_models()` para el discovery porque este repo registra modelos de test con `app_label='tests'` sin una `AppConfig` real (`get_models()` los ignora silenciosamente).
- Antes de consultar cada modelo, `handle()` llama a `id_as_code_column_exists(model)` (introspección real contra la DB vía `connection.introspection.get_table_description`) y salta el modelo con un warning si la tabla o la columna todavía no existen físicamente — reportado en producción (Postgres) primero como `psycopg2.errors.UndefinedColumn` (columna sin migrar) y después, en un setup multi-tenant con `django-tenants`, como `UndefinedTable` (la tabla no existe en el schema actual).
- `id_as_code_column_exists` atrapa `django.db.Error` en general y hace `connection.close()` al capturarla, porque en Postgres una query fallida dentro de una transacción abierta deja la conexión en estado `"aborted"`: sin cerrarla, el próximo modelo chequeado en el mismo `for` fallaría también aunque esté perfectamente migrado.
- Tests: `tests/test_sync_id_as_code_command.py::test_id_as_code_column_exists_*` (`_false_when_table_missing_entirely`, `_recovers_connection_for_later_models`) y `test_handle_skips_model_missing_column_instead_of_crashing` — usan `_table_without_id_as_code_column` (recrea la tabla desde cero, porque en SQLite ni `ALTER TABLE ... DROP COLUMN` ni `schema_editor.remove_field()` resultaron confiables sobre columnas indexadas).

---

## 2. `BaseV2`/`BaseV3` (antes `BaseWithoutSafeDeleteModel`) y shims PEP 562

- `models/base_without_safe_delete.py::BaseWithoutSafeDeleteModel` se renombró a `models/base_v2.py::BaseV2` (mismo patrón que `UUIDModelV2`), y su manager `BaseWithoutSafeDeleteModelManager` a `models/managers/base_v2.py::BaseV2Manager`.
- El nombre viejo sigue siendo la **misma clase** (`BaseWithoutSafeDeleteModel is BaseV2`) en los tres import paths existentes (`django_general_utils.models`, `.models.base_without_safe_delete`, `.models.managers.base_without_safe_delete`). Código nuevo dentro del repo usa `BaseV2`/`BaseV2Manager`.
- `models/base_v3.py::BaseV3` monta sobre `UUIDModelV3` reutilizando el mismo metaclass (`ModelBaseV2Meta`) y manager (`BaseV2Manager`) que `BaseV2`.

### Por qué `BaseV3.Meta.ordering` es `('-created_at',)` y NO `('-uuid',)`

Decisión explícita y confirmada (**no cambiar**):
1. Un proyecto que migra `BaseV2` → `BaseV3` tiene filas viejas en `uuid4` (aleatorio) conviviendo con filas nuevas en `uuid7` (time-ordered) — bajo `-uuid` las filas viejas quedarían en orden aleatorio. `-uuid` solo es correcto en modelos que nacen 100% en `uuid7` (`UUIDModelV3`).
2. Mantiene el ordering visible igual al de `BaseV2` sin romper consumidores ya migrados en producción (`gms-django`).
3. Para evitar sorts completos, `UUIDModelV2.created_at` tiene `db_index=True` explícito (`AutoCreatedField` de `django-model-utils` no indexa por defecto). Ver `tests/test_uuid_v2.py::test_created_at_is_indexed`.

### Shims de compatibilidad vía PEP 562 (`__getattr__`)

Los tres shims (`models/__init__.py`, `models/base_without_safe_delete.py`, `models/managers/base_without_safe_delete.py`) exponen el nombre viejo **solo** vía `__getattr__` a nivel de módulo usando `utils/deprecation.py::deprecated_alias` — nunca asignación plana (`NombreViejo = NombreNuevo`) — para emitir un `DeprecationWarning` en cada acceso.

`pytest.ini` ignora `DeprecationWarning` globalmente; para verificar que el warning dispara, usar `self.assertWarns(DeprecationWarning)` como en `tests/test_base_v2_compat.py::DeprecationWarningTests`. Ver también `tests/test_base_v3.py`.

---

## 3. Parche de `FieldTracker` y optimizaciones de rendimiento (`models/_field_tracker_patch.py`)

### 3.1 Fix de detección de instancia nueva para PKs `uuid7`

`model_utils.FieldTracker` (instalado automáticamente por `ModelBaseMeta`/`ModelBaseV2Meta`) decide si una instancia es nueva con `not instance.pk`. Con `uuid7` como `default`, toda instancia recién construida en memoria **ya tiene un `pk` truthy** antes de guardarse, haciendo que el tracker capture los kwargs del constructor como si ya estuvieran guardados en DB. Consecuencia real: `CheckFlowStatusConstraint` usa `instance.tracker.has_changed(field)` como primer gate y dejaba pasar estados iniciales inválidos en silencio cuando el campo se seteaba solo en el constructor.

- **Solución:** parchear `FieldInstanceTracker.set_saved_fields()` para usar `instance._state.adding` en vez de `not instance.pk`.
- **Compensación en `Model.from_db`:** Django llama `cls(*values)` (disparando `__init__` con `_state.adding = True`) **antes** de fijar `_state.adding = False`. Se envuelve `django.db.models.Model.from_db` (reenviando `*args, **kwargs` para compatibilidad con Django 6.1 `fetch_mode`) para volver a llamar `tracker.set_saved_fields()` inmediatamente después.
- Se importa como side-effect desde `models/__init__.py` (`from . import _field_tracker_patch  # noqa: F401`). Ver `tests/test_field_tracker_patch.py`.

### 3.2 Reducción de costo por instancia (`FAST_FIELD_TRACKER`)

Medido en `flowbid-django` (~1 800 instancias hidratadas, ~25 000 campos rastreados), `FieldTracker` consumía ~45% del tiempo de request. El mismo parche optimiza sin cambiar ningún comportamiento observable:

- **`DescriptorWrapper.__get__`/`__set__`:** evita llamar `instance.get_deferred_fields()` (O(columnas)) en cada acceso cuando el campo ya está presente en `instance.__dict__`. Si `model_utils` cambia la firma de `DescriptorWrapper`, se omite en silencio (`_descriptor_wrapper_is_patchable()`).
- **`set_saved_fields()`:** omite `deepcopy` para valores inmutables por **tipo exacto** (`type(v) in ...`); subclases, `list`/`dict`/`set` y `FieldFile` siguen copiándose.
- **Interruptor de despliegue:** `settings.FAST_FIELD_TRACKER` (default `True`, leído al importar `models`); `_use_fast_tracker(False)` permite restaurar el original en runtime/tests. Ver `tests/test_field_tracker_perf.py` (11 escenarios comparativos + spy).

### 3.3 Optimizaciones adicionales (`feature/rendimiento-general`, `tests/test_perf_improvements.py`)

- `_field_tracker_patch.py`: `_set_saved_fields(fields=None)` lee atributos passthrough (`DeferredAttribute`, `ForeignKeyDeferredAttribute`) directo de `instance.__dict__` mediante un plan cacheado por `(cls, tuple(tracker.field_map))`, activado por `_FAST_TRACKER_ACTIVE` / `settings.FAST_FIELD_TRACKER`.
- `QueryParser` (`utils/rest_ql/dynamic_fields_mixin.py`, `utils/drf/fields/lazy_ref_field.py`, `utils/drf/fields/nested_primary_key_related_field.py`): cache LRU (`@lru_cache(maxsize=256)` + `copy.deepcopy`) y fast-path directo para `'{*}'`.
- `NestedParser` (`utils/drf/filters/backend_filter.py`, `utils/drf/filters/postgres_search.py`): retornos tempranos sin filtros y bypass con `qp.dict()` / `qp.get(search_param, None)` cuando ninguna key contiene `'['`.
- `UUIDModelV2.set_created_by` (`models/uuid_v2.py`): valida `self.created_by_id is not None` antes de tocar el descriptor FK.
- `UUIDModelV3._get_unique_checks` (`models/uuid_v3.py`): en `self._state.adding`, omite el chequeo redundante de unicidad sobre la PK (`(cls, (pk_name,))`) cuando `getattr(settings, "SKIP_UUID_PK_UNIQUE_CHECK_ON_INSERT", True)` está activo (`False` restaura el `SELECT` previo al `INSERT`).
- **Qué NO se hizo a propósito:** acotar `FieldTracker` solo a campos declarados en constraints. Cambiaría la semántica (`tracker.has_changed()` lanzaría `FieldError` en campos no declarados que consumidores como `gms-django` o `shipped-django` sí consultan) y apenas aportaba ~4% extra sobre estas optimizaciones.

---

## 4. Guard `BaseModel` en `get_extra_restriction` (FK / O2O)

`fields/foreign_key.py::ForeignKey.get_extra_restriction` y `fields/one_to_one.py::OneToOneField.get_extra_restriction` inyectan `IsNull(RawSQL('{alias}.deleted_at' ...))` para excluir filas soft-deleted en joins. Como `BaseV2`/`BaseV3` no tienen columna `deleted_at`, el guard verifica tanto `self.model` como `self.remote_field.model` y devuelve `None` salvo que **ambos** hereden de `BaseModel` (no alcanza con asumir dirección directa/inversa porque Django invierte alias en joins reversos). Ver `tests/test_relation_fields.py`.

---

## 5. `register_model_signals` reconoce `(BaseModel, BaseV2, BaseV3)`

`models/base.py::register_model_signals` verifica `issubclass(_model, (BaseModel, BaseV2, BaseV3))` (usa `BaseV2`, nunca el alias deprecado `BaseWithoutSafeDeleteModel`, para no disparar `DeprecationWarning` en cada invocación). Ver `tests/test_register_model_signals.py` (usa `_FakeAppConfig` mockeado porque `app_label='tests'` no tiene `AppConfig` real).

> Nota: `models/signals.py` es un duplicado desactualizado que NO reconoce `BaseV3` — ver `docs/debt.md`.

---

## 6. `AutoEagerLoadingMixin` y `AutoEagerLoadingAjaxDatatableMixin` (`utils/drf/eager_loading.py`)

Migrado desde `gms-django` tras validarlo en ViewSets y `AjaxDatatableView` reales:

- `build_eager_queryset(queryset, serializer_class, query=None)`: introspecta `serializer_class._declared_fields`. Solo aplica `select_related` a relaciones a-uno con `nested_serializer_class` (`NestedPrimaryKeyRelatedField`/`LazyRefSerializerField`, usando `model_field.name`). Salta cualquier `PrimaryKeyRelatedField`/`RelatedField` plano sin serializer anidado (`use_pk_only_optimization()` ya lee el FK crudo sin query). Si el serializer anidado pide un `@queryable_property`, degrada automáticamente de `select_related` a `Prefetch(field, queryset=Modelo.objects.select_properties(...))`.
- `AutoEagerLoadingMixin`: debe ir **antes** de `GenericViewSet`/`mixins.*ModelMixin` en el MRO; expone `get_eager_queryset(qs)` para ViewSets con `get_queryset()` custom.
- `eager_relations_from_column_defs(model, column_defs)` + `AutoEagerLoadingAjaxDatatableMixin`: deriva `select_related` desde `self.column_specs` (reusado tras `initialize()` para no llamar `get_column_defs()` dos veces).
  - Escape hatches deliberados para `AjaxDatatableView`: `eager_loading_select_properties = {'relacion': ['propiedad']}` y `eager_loading_relations = ['relacion']` (para relaciones usadas solo en `customize_row()`).
- **Límite no resuelto (M2M / reversa implícita en `Meta.fields`):** un M2M o relación reversa listada en `Meta.fields` sin atributo declarado explícitamente en el serializer no aparece en `_declared_fields`. En consumidores: declarar el campo explícitamente o agregar `prefetch_related(...)` manual en `get_queryset()`.
- **Bug real corregido (`algo_id = PrimaryKeyRelatedField(source="algo")`):** anteriormente `select_related("algo_id")` fallaba con `FieldError`. Cubierto en `tests/test_eager_loading.py::BuildEagerQuerysetTests` (junto con `OneToOneRel` sin `attname` y serializers planos sin `Meta`).
- **Gotcha de testing (`app_label='auth'`):** cualquier test de este repo que resuelva una relación **reversa** por string en ORM (`Count('chapters')`, `Prefetch('chapters')`, `.filter(chapters__...)`) debe usar `app_label='auth'` (no `'tests'`), porque `apps.get_models()` ignora modelos sin `AppConfig` real.

---

## 7. `CheckModelRelationConstraint` (`models/constraints/check_model_relation_constraint.py`)

### 7.1 `create_sql()` devuelve `'SELECT 1'` (Django 5+ / `GeneratedField`)

En Django 5+, cuando un modelo combina una columna con parámetros propios (`GeneratedField` con `SearchVector(..., config='spanish')`, `db_default`) y al menos un `CheckModelRelationConstraint`, `BaseDatabaseSchemaEditor.table_sql()` ejecuta `self.deferred_sql.append(constraint.create_sql(model, self))` **sin filtrar por truthiness**. Devolver `None` producía `ProgrammingError: syntax error at or near "None"` al crear la tabla desde cero. `create_sql()` ahora retorna `'SELECT 1'` (no-op DDL válido). Cubierto con tests puros en `tests/test_constraints_pure.py::CheckModelRelationConstraintTests`.

### 7.2 Parámetro opt-in `fields=` y manejo de `exclude`

`ModelForm._get_validation_exclusions()` agrega a `exclude` todos los campos del modelo no incluidos en `Meta.fields` (incluyendo `id`/`uuid`/`created_by` de `BaseV3`), por lo que saltar `validate()` ante cualquier `exclude` no vacío desactivaría el constraint casi siempre (regresión confirmada en `materIA-assistant::AcademicTermForm`).

En su lugar, `CheckModelRelationConstraint` acepta `fields=[...]` opcional (mismo patrón que `CheckEditableConstraint`):
- Sin `fields=`: valida siempre como antes (100% compatible hacia atrás).
- Con `fields=[...]`: salta `validate()` únicamente si alguno de esos campos declarados aparece en `exclude` (evitando `TypeError` cuando un `DecimalField` falló coerción en `clean_fields()`).

Ver `tests/test_constraints_pure.py::CheckModelRelationConstraintTests`.
