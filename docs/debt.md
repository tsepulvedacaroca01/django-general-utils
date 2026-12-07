# Deuda técnica, bugs conocidos y duplicación — `django-general-utils`

> **Política estricta:** estos bugs y duplicaciones están confirmados leyendo el código fuente. Si una tarea pide agregar tests en general, **documentarlos como comportamiento actual** (`assert` sobre el bug) en vez de arreglarlos en silencio. Solo modificar el código de producción cuando el usuario pida explícitamente corregir el ítem.

---

## 1. Bugs conocidos (14 confirmados)

1. **`utils/drf/validations/ids_in_query.py::ids_in_query`** — solo chequea membership si `len(ids) != len(ids_available)`; con listas del mismo largo y cero overlap devuelve `[]` (sin errores).
2. **`utils/image/blur_img_to_base64.py::blur_img_to_base64`** — el resultado de `img.filter(ImageFilter.GaussianBlur(...))` se descarta (no se reasigna a `img`), así que el blur nunca se aplica al output. Además `with_exception=True` (default) **suprime** excepciones (retorna fallback) y `with_exception=False` las re-lanza — el nombre del parámetro se lee al revés.
3. **`models/constraints/check_model_relation_constraint.py::CheckModelRelationConstraint.validate`** — `check(instance)` debe devolver `False` para pasar; devolver `True` **o `None`** (ej. función sin `return`) dispara `ValidationError`.
4. **`models/constraints/check_editable_constraint.py::CheckEditableConstraint.__eq__`** — referencia `CheckModelRelationConstraint`, que este módulo **nunca importa**. Comparar dos instancias con `==` lanza `NameError` (ver `tests/test_constraints_pure.py`).
5. **`models/constraints/check_max_rows_contraint.py::CheckRowsModelConstraint` y `check_max_rows_without_safe_delete_contraint.py::CheckRowsModelWithoutSafeDeleteConstraint`** — con el default `check=None`, `Q(self.check)` envuelve un hijo `None` puro; al resolverlo, `Q(...).check(...)` lanza `TypeError` (no `FieldError`, así que el `except FieldError: pass` no lo atrapa). El uso sin pasar `check=` rompe siempre — hay que pasar `check=Q()` explícito (ver `tests/test_db_backed.py`).
6. **`utils/drf/exception_handler.py::exception_handler`** — para una `ValidationError` de Django plana (no `ListValidationError`), usa `exc.error_dict` en vez de `exc.message_dict`. `error_dict` no aplana los mensajes (mantiene objetos `ValidationError` anidados en lugar de strings), inconsistente con `ListValidationError.error_list` y problemático para serialización JSON en DRF.
7. **`models/managers/base.py::bulk_create_or_update_dict`** — en el bloque `except` de `bulk_update`, hace `zip(models_to_create, ...)` en vez de `zip(models_to_update, ...)`.
8. **`models/functions/random_number.py::RandomNumber.as_sqlite`** — renderiza `'RAND'`, que no existe en SQLite (la función real es `RANDOM()`).
9. **`utils/forms/field/select.py::DataAttributesSelect.create_option`** — hardcodea `subindex=None, attrs=None` al llamar a `super().create_option(...)`, descartando los argumentos reales recibidos. También tiene default mutable `data={}` en el constructor.
10. **`utils/drf/validations/fields.py::MinMaxElementsValidator`** — el parámetro `required` del constructor se guarda pero nunca se usa en `__call__` (dead param); usa `assert` (no `ValidationError`) para validar configuración, desactivable con `-O`.
11. **`utils/drf/middleware/token_auth_middleware_socket.py`** — compara `token_name == prefix_token` donde `prefix_token` es una tupla (`AUTH_HEADER_TYPES`), casi siempre `False`; y llama `get_user_by_header(...)`/`get_user_by_query_params(...)` (ambas `@database_sync_to_async`) **sin `await`** en `QueryAuthMiddleware.__call__` — rompe en runtime si se alcanza esa rama (GMS mantiene un parche local por este bug).
12. **`utils/drf/filters/postgres_search.py::PostgresSearchFilter`** — el path de error para `search_version` no soportado referencia `self.search_version`, que nunca se asigna como atributo de instancia; lanza `AttributeError` en vez del `ValueError` esperado.
13. **`safedelete/admin/safedelete.py::SafeDeleteAdmin`** — la columna `is_deleted` retorna `obj.is_active` (invertido); `get_queryset` decide mostrar soft-deleted por substring-match en `request.path` (`'change' in path`/`'create' in path`); usa un manager no estándar `self.model.filter` (no `.objects`).
14. **`views/create_view.py` y `views/update_view.py`** — asumen que toda `ValidationError` capturada tiene `.error_dict`; una `ValidationError` con mensaje plano (no dict) lanza `AttributeError` dentro del propio handler (`utils/drf/exception_handler.py` sí protege con `hasattr`).

---

## 2. Duplicación conocida (4 casos — no consolidar sin pedido explícito)

1. **`models/signals.py`** — duplicado desactualizado de `SignalRegister`/`register_model_signals` en `models/base.py` (no reconoce `BaseV3` y nadie dentro del repo lo importa — código muerto).
2. **`ModelBaseMeta._add_formated_number` (`models/base.py`) y `FormattedNumberField.contribute_to_class` (`models/fields/formated_number_field.py`)** — implementan lo mismo de forma independiente; un modelo con `BaseModel` + `fields.FloatField` termina con ambos agregando los mismos métodos.
3. **`fields/one_to_one.py::OneToOneField.get_extra_restriction` y `fields/foreign_key.py::ForeignKey.get_extra_restriction`** — cuerpo idéntico palabra por palabra.
4. **`constraints/check_max_rows_contraint.py` y `constraints/check_max_rows_without_safe_delete_contraint.py`** — casi el mismo archivo salvo el filtro `FIELD_NAME`.

---

## 3. Deuda de linting y cobertura

- **Ruff preexistente:** el código fuera de `tests/` tiene ~93 hallazgos previos con ruff 0.17. No corregir archivos ajenos a la tarea; todo archivo nuevo o tocado debe pasar `uv run ruff check <archivo>`.
- **Django 4.2 sin verificar en matriz:** el piso `Django>=4.2.4` se conserva por compatibilidad con consumidores antiguos, pero no se ejecuta en la matriz actual con `django-simple-history` 3.13 (ver `docs/ops/actualizacion-dependencias.md` § 4).
- **Funciones Postgres-only:** `ArrayField`, `array_*`, `clean_html`, `formatted_datetime`, `postgres/search*.py` y `RandomNumber` no tienen ejecución SQL real en SQLite in-memory; solo se valida su construcción de expresiones/branching.
