# 基础镜像可通过 ARG 覆盖，默认使用内网镜像仓库的 python:3.13-alpine
ARG PYTHON_IMAGE=hub.ds.100180.xyz:29443/python:3.13-alpine
FROM ${PYTHON_IMAGE}

# apk / pip / uv 的软件源可通过 ARG 覆盖，默认使用国内镜像
ARG APK_MIRROR=mirrors.aliyun.com
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_DISABLE_CONCURRENT_INDEXES=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    UV_INDEX_URL=${PIP_INDEX_URL}

# 将 Alpine 官方源替换为国内镜像（http/https 均可匹配）
RUN sed -i "s@dl-cdn.alpinelinux.org@${APK_MIRROR}@g" /etc/apk/repositories

# 设置工作目录
WORKDIR /app

# 安装编译依赖（仅在构建期间需要）
RUN apk add --no-cache gcc musl-dev libffi-dev

# 复制项目依赖文件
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
