# 03 — Actualizar Django, Python y dependencias de la librería

`django-general-utils` es una **librería**: los proyectos que la consumen (`flowbid-django`, `abb-scraping-tenders-django`,
`gms-django`…) la instalan desde git y su `uv.lock` fija un commit. Dos consecuencias que distinguen esta guía de la de un
proyecto (`docs/dependencies_update.md` en `flowbid-django`, mismo método):

1. **El tope de Django de `pyproject.toml` manda sobre los consumidores.** Si dice `Django<=6.0.7`, ningún proyecto que
   la use puede pasar de 6.0.7, aunque su propio código lo soporte. Subirlo es una decisión **de este repo** y va
   *antes* de que el consumidor suba.
2. **Un cambio aquí no llega solo.** El consumidor lo recibe cuando alguien publica (merge + push) el commit y corre
   `uv lock -P django-general-utils` en el proyecto. Probar un Django nuevo *antes* de publicar se puede (§ 4).

Se probó el 2026-10-22: tope `<=6.0.7` → `<6.2`, suite en Python 3.14 + Django 6.1.2, 317 tests en verde.

## 1. Qué hay que revisar en esta librería

Es el repo con más **monkey-patches y metaclases sobre internals de Django**, así que un Django nuevo rompe aquí
primero y de forma ruidosa. Antes de subir el tope, leer las notas de versión de Django (*Backwards incompatible
changes* y *Features removed*) con estos puntos en mente:

| Punto | Dónde | Qué pasó |
|---|---|---|
| `Model.from_db` reemplazado | `models/_field_tracker_patch.py` | Django 6.1 agregó el argumento `fetch_mode` (solo por nombre): el reemplazo tenía la firma fija `(cls, db, field_names, values)` y **toda carga de un QuerySet** fallaba (109 errores). Ahora reenvía `*args, **kwargs`. Regla: un parche sobre un método de Django **no fija su firma**, la reenvía. |
| Metaclase que lee anotaciones | `models/base_v2.py::_add_formated_number` | Python 3.14 evalúa las anotaciones de forma diferida y con el *namespace* de la clase a la vista: `-> uuid.UUID` en un modelo resolvía `uuid` al campo `uuid` (un `DeferredAttribute`) y fallaba con `AttributeError`. El `except` solo cubría `NameError, TypeError`; ahora también `AttributeError` (una anotación irresoluble solo significa "no agregar el helper"). Hay un modelo de regresión en `tests/test_base_v3.py`. |
| `functools.partialmethod` | `models/fields/formated_number_field.py` | Desde Python 3.13, `partialmethod(self.metodo_ligado, …)` pasa la instancia como argumento posicional extra y falla con *multiple values for argument 'attr_name'* (en 3.12 funcionaba por casualidad). Se pasa la función sin ligar (`type(self).metodo`). |
| Agregados con `template` | (ninguno aquí) | Django 6.0: un `Aggregate` con `template` propio debe incluir `%(filter)s` o ignora `filter=`. Hoy esta librería no define agregados; si se agrega uno, va con test de `filter=`. |
| `SchemaEditor` / constraints | `constraints/*.py` | Ver las notas de `docs/01-arquitectura-interna.md` sobre `create_sql()`; revisar que `table_sql()`/`constraint_sql()` sigan teniendo los mismos hooks. |

## 2. Preparación

- **`git worktree` propio** (`git worktree add -b feature/actualizacion-dependencias ../django-general-utils-deps main`): el
  árbol principal puede estar en uso.
- `uv` está instalado en el host o se copia de una imagen de proyecto (`docker cp <contenedor>:/bin/uv /tmp/uvbin`).
  `uv lock` solo escribe `uv.lock` y necesita red.
- **Todo corre en Docker** (`AGENTS.md`). El `Dockerfile` de desarrollo usa `python:3.14`: un Python más viejo no puede
  instalar Django ≥ 6 (`requires-python` de Django 6.0 es 3.12).
- Línea base: `docker run --rm -v "$PWD":/usr/src/app <imagen> bash -c "uv run --no-sync pytest -n 6 -q"` **antes** de tocar nada.

## 3. Cambios, en orden

1. `pyproject.toml`: tope de Django (`Django>=4.2.4,<6.2`), clasificadores de Python y el grupo `test`
   (`pytest>=8`, `pytest-xdist>=3.8`, `psycopg2-binary>=2.9.11`: las versiones fijadas viejas no tienen ruedas para 3.14).
2. `uv lock --upgrade` (el lock de esta librería es **multi-versión**: una resolución por rango de Python; revisar con
   `git diff uv.lock` que solo cambian versiones esperadas).
3. Reconstruir la imagen y correr la suite. Cada rojo se arregla en el código de la librería **sin cambiar el
   comportamiento para los consumidores** (los dos parches de § 1 son compatibles hacia atrás en Python 3.9–3.14).
4. Subir la cota inferior solo si un código nuevo exige una versión mínima de Django (no fue el caso).
5. `ruff check`/`format` están configurados pero el código preexistente **no está limpio** (`AGENTS.md`): no se arregla de
   paso. Al subir `ruff` (0.17), tener en cuenta que formatea también los bloques de código de los `.md`.

## 4. Matriz de pruebas

La suite corre sobre sqlite y una sola combinación por imagen. Para cubrir el rango sin construir imágenes nuevas, en la
misma imagen y con un entorno por combinación:

```bash
for combo in "3.12:5.2" "3.13:6.0"; do
  py=${combo%%:*}; dj=${combo##*:}
  docker run --rm -v "$PWD":/usr/src/app -e UV_PROJECT_ENVIRONMENT=/tmp/venv_${py}_${dj} <imagen> \
    bash -c "uv run --python $py --group dev --with 'django==$dj.*' pytest -n 4 -q -p no:cacheprovider"
done
# el lock tal cual para Python 3.11 (resuelve Django 5.2)
docker run --rm -v "$PWD":/usr/src/app -e UV_PROJECT_ENVIRONMENT=/tmp/venv_311 <imagen> \
  bash -c "uv run --python 3.11 --group dev pytest -n 4 -q -p no:cacheprovider"
```

Resultado del 2026-10-22 (317 tests cada una): Python 3.11 + Django 5.2.18, 3.12 + 5.2, 3.13 + 6.0, **3.14 + 6.1.2**.
**Django 4.2 no se verificó**: `--with 'django==4.2.*'` mezcla el lock con `django-simple-history` 3.13, que ya no
funciona con 4.2 (`property 'unique' of 'IntegerField' object has no setter`); el lock lo resuelve para Python 3.9
(sin probar). Quien necesite 4.2 debe probarlo con su propio lock.

Trampas: `uv run` **reescribe `uv.lock` solo** (`AGENTS.md`); tras correrlo en el árbol principal, `git restore uv.lock`.
En zsh `set -- $combo` no separa palabras (usar `${combo%%:*}`).

## 5. Probar un consumidor antes de publicar

Para saber si el proyecto soportará el Django nuevo con *este* código, sin publicar nada: construir la imagen del
consumidor y, en un contenedor descartable (`-u root`), reemplazar Django y la librería por la versión local:

```bash
docker run --rm … -v <ruta-libreria>:/gulib:ro <imagen-consumidor> sh -c \
  "cp -r /gulib /tmp/gu && rm -rf /tmp/gu/.git /tmp/gu/*.egg-info && \
   uv pip install --python /opt/venv/bin/python 'django==6.1.2' /tmp/gu && python -m pytest -n 6 -q"
```

(Nunca montar sobre `/lib`: en Debian es un enlace a `/usr/lib` y el contenedor deja de ejecutar nada.) Así se vio que
`flowbid-django` pasa 5157/5158 tests con Django 6.1.2 y esta rama. Si pasa, el consumidor ya sabe qué hacer cuando se
publique: `uv lock -P django-general-utils -P django` y subir su cota.

## 6. Publicar

- Los commits y el merge los decide quien mantiene el repo (convención `[FIX]`/`[IMPROVE]` del historial).
- En el mensaje: **qué consumidores se benefician y qué tienen que hacer** (`uv lock -P django-general-utils`). `AGENTS.md`
  ya registra por qué importa: un proyecto que fija un commit anterior no recibe el arreglo.
- Después de publicar, avisar (o abrir el cambio) en cada consumidor: el tope viejo lo frena hasta que actualice su lock.

## 7. Estado (2026-10-22)

- Publicado en `main` (tres commits: `[FIX]` compatibilidad, `[UPDATE]` dependencias, `[DOCS]` esta guía). Los consumidores
  lo reciben con `uv lock -P django-general-utils`.
- Django 4.2 sin verificar (§ 4); el piso `Django>=4.2.4` se mantiene por compatibilidad con consumidores antiguos.
- `ruff check` del código preexistente sigue sin estar limpio (93 hallazgos con ruff 0.17; no se tocaron).
