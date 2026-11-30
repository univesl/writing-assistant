# ============================================================
# doc-extraction 公文解析服务 Dockerfile
#
# 镜像包含：Python 3.11 + pandoc（DOCX 解析）+ 全部 Python 依赖。
# 配置通过 docker-compose.yml 的 env_file 注入，镜像本身不含密钥。
#
# 基础镜像与下载源可用构建参数覆盖（默认值适配 10.212.84.148：本地已有 python:3.11-slim，
# pip 用阿里云源，与该机 /root/rerank 的做法一致）：
#   docker compose build --build-arg BASE_IMAGE=docker.1ms.run/library/python:3.11-slim
# ============================================================

ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

ARG APT_MIRROR=mirrors.aliyun.com
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

# PYTHONUNBUFFERED：日志（含未显式 flush 的 [MinerU] 行）实时进入 docker logs
ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

# pandoc: DOCX 解析必需
RUN sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null \
    || sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list \
    ; apt-get update \
    && apt-get install -y --no-install-recommends pandoc \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先装依赖（利用层缓存：代码改动不触发重装）
COPY requirements.txt .
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" -r requirements.txt

# 代码
COPY app ./app

EXPOSE 8050

# 日志写到容器 stdout/stderr，由 docker logs 收集并按 daemon 配置自动轮转。
# --no-access-log：访问日志由应用的 [访问] 行记录（含耗时与 rid），与 start.sh 一致
CMD ["python", "-m", "uvicorn", "app.extractor_main:app", "--host", "0.0.0.0", "--port", "8050", "--no-access-log"]
