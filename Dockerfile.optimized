# 基础镜像：使用 glibc 变体（Playwright 无头浏览器不支持 Alpine/musl）
ARG PYTHON_IMAGE=hub.ds.100180.xyz:29443/python:3.13-bookworm
# pip 源（国内加速），可通过 ARG 覆盖
ARG PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple/
# Playwright 浏览器下载镜像（国内加速），可通过 ARG 覆盖
ARG PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright

FROM ${PYTHON_IMAGE}

ARG PIP_INDEX_URL
ARG PLAYWRIGHT_DOWNLOAD_HOST

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PLAYWRIGHT_DOWNLOAD_HOST=${PLAYWRIGHT_DOWNLOAD_HOST} \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# apt 换国内源（实测 apt update 仅 3 秒）
RUN sed -i 's@deb.debian.org@mirrors.cloud.tencent.com@g; s@security.debian.org@mirrors.cloud.tencent.com@g' \
        /etc/apt/sources.list.d/debian.sources 2>/dev/null || true

WORKDIR /app

# 依赖层：代码变动时此层命中缓存，无需重复安装浏览器。
# --with-deps 由 Playwright 自动安装 Chromium 所需的系统库。
COPY pyproject.toml requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && \
    playwright install --with-deps chromium 2>&1 | tail -3

# 应用层
COPY . .

RUN adduser --disabled-password --gecos '' mcp-user && \
    chown -R mcp-user:mcp-user /app
USER mcp-user

EXPOSE 8000

CMD ["python", "main.py"]
