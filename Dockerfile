# 基础镜像可通过 ARG 覆盖，默认使用内网镜像仓库的 python:3.13-alpine
ARG PYTHON_IMAGE=hub.ds.100180.xyz:29443/python:3.13-alpine
FROM ${PYTHON_IMAGE}

# pip / uv 源可通过 ARG 覆盖，默认使用腾讯云源（实测可装 uv 且比阿里云快约 3 倍）
ARG PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_DISABLE_CONCURRENT_INDEXES=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    UV_INDEX_URL=${PIP_INDEX_URL}

WORKDIR /app

# 项目依赖全部有预编译 wheel（含 musllinux），无需 gcc/musl-dev，
# 故不执行 apk add —— 这能省去构建中最耗时的一步（本机实测逾 5 分钟）。
COPY pyproject.toml requirements.txt ./

# 安装 uv 并使用它来安装项目依赖（pip/uv 均走 PIP_INDEX_URL）
RUN pip install --no-cache-dir uv && \
    uv pip install --system --no-cache-dir -r requirements.txt

# 复制项目源代码
COPY . .

# 创建非特权用户
RUN adduser -D mcp-user && \
    chown -R mcp-user:mcp-user /app
USER mcp-user

# 暴露端口
EXPOSE 8000

# 启动命令：以 HTTP 模式运行 MCP 服务
CMD ["python", "main.py"]
