# Dependencies & Licenses

Every new dependency MUST be added here BEFORE merging, with its license
verified against the official source (link), including transitive deps.
Only MIT / Apache-2.0 / BSD / public-domain (or equally permissive).

DOCX extraction uses the Python standard library instead of `python-docx`.
Its `lxml` dependency can bundle `libiconv` under LGPL-2.1 in official binary
wheels, which is outside the project's allowed license set ([python-docx
metadata](https://pypi.org/pypi/python-docx/1.2.0/json), [lxml license
details](https://github.com/lxml/lxml/blob/lxml-6.2.1/LICENSES.txt), verified
2026-12-12).

| Dependencia | Versión | Licencia (SPDX) | Verificada (enlace) | Fecha | Notas |
|---|---|---|---|---|---|
| FastAPI | 0.168.0 | MIT | [LICENSE](https://github.com/fastapi/fastapi/blob/0.168.0/LICENSE) | 2026-12-12 | Direct runtime dependency |
| Starlette | 1.10.0 | BSD-3-Clause | [LICENSE](https://github.com/Kludex/starlette/blob/1.10.0/LICENSE.md) | 2026-12-12 | FastAPI transitive dependency |
| AnyIO | 4.16.0 | MIT | [LICENSE](https://github.com/agronholm/anyio/blob/4.16.0/LICENSE) | 2026-12-12 | FastAPI transitive dependency |
| Pydantic | 2.14.4 | MIT | [LICENSE](https://github.com/pydantic/pydantic/blob/v2.14.4/LICENSE) | 2026-12-12 | FastAPI transitive dependency |
| pydantic-core | 2.50.5 | MIT | [PyPI license metadata](https://pypi.org/project/pydantic-core/2.50.5/) | 2026-12-12 | Pydantic transitive dependency |
| typing-extensions | 4.16.0 | PSF-2.0 | [LICENSE](https://github.com/python/typing_extensions/blob/4.16.0/LICENSE) | 2026-12-12 | FastAPI transitive dependency |
| typing-inspection | 0.4.5 | MIT | [LICENSE](https://github.com/pydantic/typing-inspection/blob/v0.4.5/LICENSE) | 2026-12-12 | FastAPI transitive dependency |
| annotated-doc | 0.0.7 | MIT | [LICENSE](https://github.com/fastapi/annotated-doc/blob/0.0.7/LICENSE) | 2026-12-12 | FastAPI transitive dependency |
| annotated-types | 0.8.0 | MIT | [PyPI license metadata](https://pypi.org/project/annotated-types/0.8.0/) | 2026-12-12 | Pydantic transitive dependency |
| idna | 3.22 | BSD-3-Clause | [LICENSE](https://github.com/kjd/idna/blob/v3.22/LICENSE.md) | 2026-12-12 | AnyIO transitive dependency |
| opentelemetry-api | 1.46.1 | Apache-2.0 | [LICENSE](https://github.com/open-telemetry/opentelemetry-python/blob/v1.46.1/LICENSE) | 2026-12-12 | FastAPI transitive dependency |
| pytest | 9.2.0 | MIT | [LICENSE](https://github.com/pytest-dev/pytest/blob/9.2.0/LICENSE) | 2026-12-12 | Development dependency |
| iniconfig | 2.3.1 | MIT | [LICENSE](https://github.com/pytest-dev/iniconfig/blob/v2.3.1/LICENSE) | 2026-12-12 | pytest transitive dependency |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause | [LICENSE](https://github.com/pypa/packaging/blob/26.4/LICENSE) | 2026-12-12 | pytest transitive dependency |
| pluggy | 1.7.0 | MIT | [LICENSE](https://github.com/pytest-dev/pluggy/blob/1.7.0/LICENSE) | 2026-12-12 | pytest transitive dependency |
| Pygments | 2.21.0 | BSD-2-Clause | [LICENSE](https://github.com/pygments/pygments/blob/2.21.0/LICENSE) | 2026-12-12 | pytest transitive dependency |
| Ruff | 0.17.7 | MIT | [LICENSE](https://github.com/astral-sh/ruff/blob/0.17.7/LICENSE) | 2026-12-12 | Development dependency |
| Uvicorn | 0.56.0 | BSD-3-Clause | [LICENSE](https://github.com/Kludex/uvicorn/blob/0.56.0/LICENSE.md) | 2026-12-12 | ASGI server for local API |
| click | 8.5.1 | BSD-3-Clause | [LICENSE](https://github.com/pallets/click/blob/8.5.1/LICENSE.txt) | 2026-12-12 | Uvicorn transitive dependency |
| h11 | 0.16.0 | MIT | [LICENSE.txt](https://github.com/python-hyper/h11/blob/v0.16.0/LICENSE.txt) | 2026-12-12 | Uvicorn transitive dependency |
| pypdf | 7.3.1 | BSD-3-Clause | [LICENSE](https://github.com/py-pdf/pypdf/blob/7.3.1/LICENSE) | 2026-12-12 | Direct runtime dependency for PDF text extraction; no runtime dependencies on Python 3.12 |
| setuptools | 84.2.1 | MIT | [LICENSE](https://github.com/pypa/setuptools/blob/v84.2.1/LICENSE) | 2026-12-12 | Build backend |
