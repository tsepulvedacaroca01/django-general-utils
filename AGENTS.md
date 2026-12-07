# AGENTS.md — `django-general-utils`

> **Regla de tamaño:** mantener este archivo **< 12 KB** (nunca superar 24 KB). No agregar `@`-imports hacia `docs/`.

---

## 1. Perfiles de arquitectura activos

Este repositorio sigue las convenciones centralizadas de **`django-standards`**:
- **Perfil principal:** `django-library` *(gobernanza de versiones sobre consumidores, shims PEP 562, higiene de monkey-patches/metaclases, tests SQLite in-memory con modelos descartables, matriz multi-versión y dry-run en consumidores)*
- **Complementario:** `django-core` *(**solo** estilo Python/Ruff, git/commits y actualización de dependencias — las reglas de apps/viewsets/factories de proyectos consumidores NO aplican aquí)*

> Si falta alguna skill en tu máquina, instala/actualiza `django-standards` una sola vez (`./install.sh` o `django-standards-sync`).

---

## 2. Identidad de la librería

- **Propósito:** Librería Python/Django instalable y reutilizable (`Meta.abstract = True`) con modelos base (`BaseModel`, `BaseV2`, `BaseV3`, `UUIDModel*`), constraints custom, managers/querysets, utils DRF (`AutoEagerLoadingMixin`, `DynamicFieldsMixin`, `PostgresSearchFilter`, `NestedPrimaryKeyRelatedField`), `sync_id_as_code` y utilidades de formato/fechas.
- **Gestión de dependencias:** `uv` (`pyproject.toml` + `uv.lock` multi-versión). Sin `setup.py`/`requirements.txt`.
- **Rango de soporte:** `Python >= 3.9` (probado hasta `3.14`), **`Django >= 4.2.4, < 6.2`** (`DRF >= 3.14.0`).
- **Rama base:** `main`.
- **Paquete único:** `django_general_utils/` + suite plana en `tests/*.py`. No existen modelos de negocio propios ni app `main`.

---

## 3. Gobernanza de versiones sobre consumidores

- **El techo `Django>=4.2.4,<6.2` de `pyproject.toml` manda sobre todos los consumidores** (`flowbid-django`, `abb-scraping-tenders-django`, `gms-django`, `materIA-assistant`, `shipped-django`, etc.). Ningún consumidor puede subir de versión mayor/menor de Django antes de que esta librería valide compatibilidad y eleve su cota.
- **Publicación y propagación:** los consumidores fijan un commit git en su `uv.lock`. Todo fix o subida de techo llega al consumidor solo tras merge/push a `main` y `uv lock -P django-general-utils` en el proyecto consumidor.
- **Dry-run antes de publicar:** validar siempre en un contenedor descartable del consumidor real antes de mergear cambios de compatibilidad o rendimiento (ver `docs/ops/actualizacion-dependencias.md` § 5).

---

## 4. Entorno Docker y comandos frecuentes

No existe entorno Python utilizable en el host — **todo corre en Docker** (`docker-compose.dev.yml`, servicio `app-django-django-general-utils-dev`). El `Dockerfile` usa `UV_PROJECT_ENVIRONMENT=/opt/venv` fuera de `/usr/src/app` para que el bind mount `./:/usr/src/app` no pise el virtualenv.

```bash
# Construir imagen (tras cambiar pyproject.toml + uv lock en host)
docker compose -f docker-compose.dev.yml build

# Suite completa (pytest -n 6 por defecto)
docker compose -f docker-compose.dev.yml up --abort-on-container-exit

# Archivo de test puntual sin xdist (más claro para depurar)
docker compose -f docker-compose.dev.yml run --rm app-django-django-general-utils-dev \
    bash -c "uv run pytest tests/test_X.py -v -p no:xdist"

# Mismo comando sin red (evita que uv intente sincronizar build-system contra PyPI)
docker compose -f docker-compose.dev.yml run --rm app-django-django-general-utils-dev \
    bash -c "uv run --no-sync pytest tests/test_X.py -v -p no:xdist"

# Lint (solo sobre archivos tocados o nuevos — el código legacy tiene deuda)
docker compose -f docker-compose.dev.yml run --rm app-django-django-general-utils-dev \
    bash -c "uv run --no-sync ruff check tests/test_X.py django_general_utils/ruta.py"
```

> **Cuidado con `uv.lock`:** correr `uv run` dentro del contenedor puede reescribir `uv.lock` con markers de plataforma sin cambios reales de dependencias. Revisar `git diff uv.lock` y ejecutar `git restore uv.lock` si es solo ruido. Si sí cambiaste `pyproject.toml`, correr `uv lock` en el host y commitear `uv.lock` (`Dockerfile` usa `uv sync --frozen`).

---

## 5. Reglas de tests (SQLite in-memory y modelos descartables)

- **Archivos planos:** `pytest.ini` define `python_files = tests/*.py`; los tests deben vivir directamente en `tests/`, no en subcarpetas.
- **Sin `pytest-django`:** cada archivo configura Django a mano al importarse (`if not settings.configured: settings.configure(...); django.setup()`). Copiar el bloque exacto de `tests/test_uuid_v2.py` o `tests/test_bulk_create.py`. Solo el primer archivo importado por worker fija los settings.
- **Modelos descartables + `schema_editor()`:** al ser todos los modelos abstractos, cada test define subclases concretas temporales y crea/borra sus tablas en `setUpClass`/`tearDownClass` con `connection.schema_editor()`. Si usa `created_by`/`updated_by`, ejecutar primero `call_command('migrate', 'contenttypes'|'auth', verbosity=0)`.
- **Cuándo usar `app_label='auth'` (en lugar de `app_label='tests'`):**
  1. Cualquier modelo concreto que herede de `BaseModel` (`HistoricalRecords` exige un `AppConfig` real registrado).
  2. Cualquier modelo de test que resuelva relaciones **reversas por string** en ORM (`Count('chapters')`, `Prefetch('chapters')`, `.filter(chapters__...)`), ya que `apps.get_models()` ignora modelos sin `AppConfig`.
- **SQLite vs. PostgreSQL:** las features Postgres-only (`ArrayField`, `array_*`, `clean_html`, `formatted_datetime`, `postgres/search*.py`, `pg_advisory_xact_lock`, `RandomNumber`) no ejecutan SQL real aquí — solo se valida su construcción de expresiones/branching.

---

## 6. Gotchas críticos y restricciones

- **Monkey-patches futuros (`_field_tracker_patch.py`, etc.):** nunca fijar la firma de métodos internos de Django (`Model.from_db`, etc.) — reenviar siempre `*args, **kwargs` (evita roturas como `fetch_mode` en Django 6.1).
- **Metaclases en Python 3.13/3.14:** usar `partialmethod(type(self).metodo, ...)` (función sin ligar, no método ligado) y capturar `(NameError, TypeError, AttributeError)` al resolver anotaciones diferidas (PEP 649).
- **`BaseV3.Meta.ordering = ('-created_at',)` es intencional** (NO cambiar a `'-uuid'`): protege consumidores migrados desde `BaseV2` con filas `uuid4` mezcladas con `uuid7`. `UUIDModelV2.created_at` tiene `db_index=True`.
- **Renombres públicos:** mantener compatibilidad con shims PEP 562 vía `__getattr__` + `utils/deprecation.py::deprecated_alias` (nunca asignación plana `Viejo = Nuevo`).
- **`BaseModel` exige `django_general_utils.models.fields.ForeignKey`/`OneToOneField`:** usar los de `django.db.models` lanza `TypeError` en la metaclase.
- **`models/__init__.py` importa toda la cadena:** incluye `ArrayField` (`psycopg2-binary`) y `vector_field.py` (`numpy`, declarado explícito en `pyproject.toml`).
- **Ruff y bugs preexistentes:** no limpiar archivos ajenos a la tarea ni corregir los 14 bugs o 4 duplicaciones catalogadas en `docs/debt.md` sin pedido explícito del usuario (en tests nuevos, documentar su comportamiento actual).

---

## 7. Mapa de documentación de la librería (lectura dirigida)

| Necesitas entender o modificar... | Leer |
|---|---|
| Contexto de la librería, bootstrap de tests, `app_label='auth'`, Docker y `uv` | `docs/00-contexto-libreria.md` |
| Arquitectura interna (`UUIDModelV3`, `BaseV2/V3`, `sync_id_as_code`, `_field_tracker_patch`, `FAST_FIELD_TRACKER`, `AutoEagerLoadingMixin`, `CheckModelRelationConstraint`) | `docs/01-arquitectura-interna.md` |
| Bugs conocidos (14), duplicaciones conocidas (4) y deuda de lint/cobertura | `docs/debt.md` |
| Subir techo de Django/Python, matriz multi-versión, dry-run en consumidores y publicación | `docs/ops/actualizacion-dependencias.md` |
