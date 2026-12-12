---
name: asistente-personal
description: Convenciones del asistente personal local (Python, FastAPI +
  SQLite FTS5, read-first, privacy-first). Usar al trabajar en núcleo,
  conectores o tests. Harness-agnostic.
---

# Asistente Personal — convenciones del proyecto

## Stack
- Python 3.12+, FastAPI, SQLite + FTS5, pytest, ruff, type hints.
- DB/índices fuera de carpetas sincronizadas y de C: (despliegue
  D:\AsistentePersonal\data\).

## Code style (Python, PEP 8)
- Archivos/módulos: snake_case. Funciones/variables: snake_case.
- Clases: PascalCase. Constantes: SCREAMING_SNAKE_CASE.
- Imports absolutos explícitos dentro del paquete. NADA de TypeScript.

## Reglas duras
- Read-first: inventariar/indexar/buscar. Mover/renombrar/borrar requiere
  aprobación explícita, reversible y auditada (activity_log).
- Privacidad: sin secretos/tokens/datos personales en código, logs ni repo.
  Tests con fixtures sintéticos; sin red ni cuentas reales en CI.
- Licencias: solo permisivas (MIT/Apache-2.0/BSD). Verificar cada dep +
  transitivas y registrar en DEPENDENCIES.md.
- Conectores desacoplados (StorageConnector). Sync nativa delegada a
  Drive/OneDrive; sin motor de sync paralelo.
- Sin iOS; acceso web HTTPS al servidor local para otros dispositivos.
  Máx 5 cuentas de correo. App financiera fuera de alcance.

## Commits y flujo
- Conventional commits en INGLÉS (feat/fix/chore/test/docs), imperativo.
  El mensaje de squash NO es el título del PR en español: editarlo al mergear.
- Issues/PR descripciones en español; código/identifiers/commits en inglés.
- Issues pequeños; PRs con tests; CI pytest+ruff verde antes de merge;
  main protegida (PR + status checks).
- Squash-merge commit messages MUST be English conventional commits
(feat/fix/chore/test/docs), NOT the Spanish PR title. Edit when merging.