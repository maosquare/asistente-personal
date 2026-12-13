# Dependencies & Licenses

Every new dependency MUST be added here BEFORE merging, with its license
verified against the official source (link), including transitive deps.
Only MIT / Apache-2.0 / BSD / public-domain (or equally permissive).

The user explicitly approved `certifi` under MPL-2.0 as an exception on
2026-12-13. MPL-2.0 is OSI-approved weak copyleft at the file level. The
exception is limited to certifi's unmodified CA certificate bundle and thin
wrapper; it imposes no copyleft obligations on this project's code.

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
| MSAL | 1.40.0 | MIT | [LICENSE](https://github.com/AzureAD/microsoft-authentication-library-for-python/blob/58efb896bd5d332d0afc5c74230a1682187a4087/LICENSE) | 2026-12-13 | Direct runtime dependency |
| keyring | 25.7.0 | MIT | [LICENSE](https://github.com/jaraco/keyring/blob/99f7ed9850aef2296352234a9ae6298129f350f9/LICENSE) | 2026-12-13 | Direct runtime dependency |
| Requests | 2.34.2 | Apache-2.0 | [LICENSE](https://github.com/psf/requests/blob/v2.34.2/LICENSE) | 2026-12-13 | MSAL transitive dependency |
| PyJWT | 2.15.1 | MIT | [LICENSE](https://github.com/jpadilla/pyjwt/blob/2.15.1/LICENSE) | 2026-12-13 | MSAL transitive dependency |
| cryptography | 51.0.1 | Apache-2.0 OR BSD-3-Clause | [LICENSE.APACHE](https://github.com/pyca/cryptography/blob/51.0.1/LICENSE.APACHE), [LICENSE.BSD](https://github.com/pyca/cryptography/blob/51.0.1/LICENSE.BSD) | 2026-12-13 | MSAL and PyJWT transitive dependency |
| certifi | 2026.11.20 | MPL-2.0 | [LICENSE](https://github.com/certifi/python-certifi/blob/2026.11.20/LICENSE) | 2026-12-13 | Requests transitive dependency; user-approved exception, unmodified |
| charset-normalizer | 3.5.3 | MIT | [LICENSE](https://github.com/jawah/charset_normalizer/blob/3.5.3/LICENSE) | 2026-12-13 | Requests transitive dependency |
| idna | 3.22 | BSD-3-Clause | [LICENSE](https://github.com/kjd/idna/blob/v3.22/LICENSE.md) | 2026-12-13 | Requests transitive dependency |
| urllib3 | 2.8.0 | MIT | [LICENSE](https://github.com/urllib3/urllib3/blob/2.8.0/LICENSE.txt) | 2026-12-13 | Requests transitive dependency |
| cffi | 2.1.1 | MIT-0 | [LICENSE](https://github.com/python-cffi/cffi/blob/v2.1.1/LICENSE) | 2026-12-13 | cryptography transitive dependency |
| pycparser | 3.12 | BSD-3-Clause | [LICENSE](https://github.com/eliben/pycparser/blob/release_v3.12/LICENSE) | 2026-12-13 | cffi transitive dependency |
| jaraco.classes | 3.4.0 | MIT | [LICENSE](https://github.com/jaraco/jaraco.classes/blob/v3.4.0/LICENSE) | 2026-12-13 | keyring transitive dependency |
| jaraco.functools | 4.6.0 | MIT | [LICENSE](https://github.com/jaraco/jaraco.functools/blob/v4.6.0/LICENSE) | 2026-12-13 | keyring transitive dependency |
| jaraco.context | 6.1.2 | MIT | [LICENSE](https://github.com/jaraco/jaraco.context/blob/v6.1.2/LICENSE) | 2026-12-13 | keyring transitive dependency |
| more-itertools | 11.2.1 | MIT | [LICENSE](https://github.com/more-itertools/more-itertools/blob/v11.2.1/LICENSE) | 2026-12-13 | jaraco.classes and jaraco.functools transitive dependency |
| pywin32-ctypes | 0.2.3 | BSD-3-Clause | [LICENSE.txt](https://github.com/enthought/pywin32-ctypes/blob/06a3514d2f6b784293d209fd2e54a3c810fd6c65/LICENSE.txt) | 2026-12-13 | keyring Windows transitive dependency |
| SecretStorage | 3.5.0 | BSD-3-Clause | [LICENSE](https://github.com/mitya57/secretstorage/blob/3.5.0/LICENSE) | 2026-12-13 | keyring Linux transitive dependency |
| jeepney | 0.9.0 | MIT | [LICENSE](https://github.com/chema/jeepney/blob/v0.9.0/LICENSE) | 2026-12-13 | keyring Linux transitive dependency |
