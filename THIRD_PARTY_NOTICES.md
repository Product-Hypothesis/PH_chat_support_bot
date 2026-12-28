# 第三者のソフトウェアについて / Third-party notices

この配布物には、下のライブラリの本体は**入っていません**。`docker compose build` のときに、`uv.lock` に書かれた版を、利用者の環境が配布元（PyPI）から取ってきます。それぞれのライセンスの全文は、各パッケージに同梱されています。

The libraries below are **not included** in this repository. When you run `docker compose build`, your machine downloads the versions written in `uv.lock` from PyPI. Each package ships its own license text.

- 版は `uv.lock` のもの、ライセンスは各パッケージのメタデータと同梱の原文で確かめました（2026-12-29）。開発用の道具（pytest・pytest-asyncio・ruff と、それらだけが使うもの）は、ビルドに入らないので載せていません。
- Versions come from `uv.lock`; licenses were checked against each package's metadata and bundled license files (2026-12-29). Development tools are not listed because the build does not install them.

## 動かすのに入るライブラリ / Runtime dependencies

| 名前 / Name | 版 / Version | ライセンス / License | 配布元 / Source |
|---|---|---|---|
| aiohappyeyeballs | 2.7.1 | PSF-2.0 | <https://pypi.org/project/aiohappyeyeballs/2.7.1/> |
| aiohttp | 3.14.5 | Apache-2.0 AND MIT | <https://pypi.org/project/aiohttp/3.14.5/> |
| aiosignal | 1.4.0 | Apache-2.0 | <https://pypi.org/project/aiosignal/1.4.0/> |
| annotated-types | 0.8.0 | MIT | <https://pypi.org/project/annotated-types/0.8.0/> |
| anthropic | 2.8.0 | Apache-2.0（過去の版と一部の寄与は MIT / earlier versions and some contributions under MIT） | <https://pypi.org/project/anthropic/2.8.0/> |
| anyio | 4.16.0 | MIT | <https://pypi.org/project/anyio/4.16.0/> |
| attrs | 26.1.0 | MIT | <https://pypi.org/project/attrs/26.1.0/> |
| discord.py | 2.7.1 | MIT | <https://pypi.org/project/discord.py/2.7.1/> |
| docstring-parser | 0.18.0 | MIT | <https://pypi.org/project/docstring-parser/0.18.0/> |
| frozenlist | 1.8.0 | Apache-2.0 | <https://pypi.org/project/frozenlist/1.8.0/> |
| h11 | 0.16.0 | MIT | <https://pypi.org/project/h11/0.16.0/> |
| httpcore2 | 2.16.0 | BSD-3-Clause | <https://pypi.org/project/httpcore2/2.16.0/> |
| httpx2 | 2.16.0 | BSD-3-Clause | <https://pypi.org/project/httpx2/2.16.0/> |
| httpx2-jsfetch | 1.0 | 未確認（下の注） / not verified (see below) | <https://pypi.org/project/httpx2-jsfetch/1.0/> |
| idna | 3.20 | BSD-3-Clause | <https://pypi.org/project/idna/3.20/> |
| jiter | 0.19.0 | MIT | <https://pypi.org/project/jiter/0.19.0/> |
| jpholiday | 1.0.3 | MIT | <https://pypi.org/project/jpholiday/1.0.3/> |
| multidict | 7.2.1 | Apache-2.0 | <https://pypi.org/project/multidict/7.2.1/> |
| opentelemetry-api | 1.45.2 | Apache-2.0 | <https://pypi.org/project/opentelemetry-api/1.45.2/> |
| pillow | 13.0.0 | MIT-CMU（同梱の部品は下の注 / bundled parts: see below） | <https://pypi.org/project/pillow/13.0.0/> |
| propcache | 0.5.4 | Apache-2.0 | <https://pypi.org/project/propcache/0.5.4/> |
| pydantic | 2.14.3 | MIT | <https://pypi.org/project/pydantic/2.14.3/> |
| pydantic-core | 2.50.4 | MIT | <https://pypi.org/project/pydantic-core/2.50.4/> |
| PyYAML | 6.0.3 | MIT | <https://pypi.org/project/PyYAML/6.0.3/> |
| sniffio | 1.3.1 | MIT OR Apache-2.0 | <https://pypi.org/project/sniffio/1.3.1/> |
| truststore | 0.10.5 | MIT | <https://pypi.org/project/truststore/0.10.5/> |
| typing-extensions | 4.16.0 | PSF-2.0 | <https://pypi.org/project/typing-extensions/4.16.0/> |
| typing-inspection | 0.4.5 | MIT | <https://pypi.org/project/typing-inspection/0.4.5/> |
| tzdata | 2026.6 | Apache-2.0 | <https://pypi.org/project/tzdata/2026.6/> |
| yarl | 1.25.1 | Apache-2.0 | <https://pypi.org/project/yarl/1.25.1/> |

## 注 / Notes

- **環境によって入らないもの / Platform-specific**：`httpx2-jsfetch` は、ブラウザ上の Python（`sys_platform == 'emscripten'`）でだけ入ります。この Bot の Docker のイメージには入りません。手元に入れていないので、ライセンスは確かめていません。
  `httpx2-jsfetch` is installed only on Emscripten and is not part of the Docker image. We have not installed it, so its license is not verified.
- **パッケージに同梱されている別の部品 / Components bundled inside packages**：
  - aiohttp：llhttp（MIT）
  - anthropic：httpx-aiohttp 0.2.0 の写し（BSD-3-Clause）
  - discord.py：Windows 用の libopus（Xiph.Org、BSD 系）。Linux のコンテナでは使いません。 / libopus binaries for Windows; not used in the Linux container.
  - pillow：brotli、freetype、harfbuzz、lcms2、libavif、libjpeg-turbo、libpng、libwebp、openjpeg、tiff、xz、zlib-ng。これは手元の Windows 用のパッケージの原文で見た一覧で、Linux 用では違うことがあります（未確認）。条件はパッケージの `LICENSE` にあります。 / This list was read from the Windows package; the Linux package may differ (not verified). See the package's `LICENSE`.
  - コンパイル済みの部品（jiter・pydantic-core など）の中に取り込まれた、さらに先のライブラリは確かめていません。 / Libraries compiled into binary packages (such as jiter and pydantic-core) have not been checked.

## ビルドのときに取ってくる土台 / Base software downloaded at build time

下のものも配布物には入っておらず、ビルドのときに利用者の環境が取ってきます。ライセンスは、それぞれの配布元で確かめてください（ここでは確かめていません）。

These are also downloaded by your machine at build time. Please check their licenses at the source; we have not verified them here.

| もの / Item | 使いみち / Use | 配布元 / Source |
|---|---|---|
| `python:3.12-slim`（Python と Debian のパッケージ） | コンテナの土台 / base image | <https://hub.docker.com/_/python> |
| uv（`ghcr.io/astral-sh/uv:0.10`） | ライブラリを入れる道具 / installs the libraries | <https://github.com/astral-sh/uv> |
