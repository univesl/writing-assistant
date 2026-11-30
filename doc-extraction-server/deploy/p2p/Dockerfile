# p2p 隧道代理（静态编译的 Go 程序）。二进制不入库：部署时拷到本目录后再构建。
# 用 python:3.11-slim 仅因为目标机本地已有该镜像（带 CA 证书），无需额外拉取。
ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

COPY p2p-proxy /usr/local/bin/p2p-proxy
RUN chmod 755 /usr/local/bin/p2p-proxy

# 凭据由 compose 的 env_file(.env.p2p) 注入：P2P_CLIENT_ID / P2P_MACHINE_CODE
ENV P2P_LOCAL_ADDR=127.0.0.1:8050
CMD ["sh", "-c", "exec p2p-proxy \"$P2P_CLIENT_ID\" \"$P2P_MACHINE_CODE\" \"$P2P_LOCAL_ADDR\""]
