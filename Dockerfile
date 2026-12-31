# 国内镜像源适配分支（部署机 registry-1.docker.io i/o timeout 后）：
# 与 codeload 包体内 Dockerfile 的差异仅 3 处：
#   1) FROM 直接写国内加速站前缀（不改 /etc/docker/daemon.json，不用 registry-mirrors）
#   2) RUN pip install 增加 -i 国内 PyPI 主源（本机实测可达）
#   3) --extra-index-url 由 download.pytorch.org/whl/cpu 换成国内 PyTorch wheel 索引镜像
# 其余指令（TZ / WORKDIR / COPY / EXPOSE / HEALTHCHECK / ENTRYPOINT / CMD）与包体一致。
# 换源只改 FROM 这一行（不改任何配置文件）。按下列顺序逐个探活，命中即停：
#   docker pull docker.1ms.run/library/python:3.12-slim                              （当前值，毫秒镜像）
#   docker pull m.daocloud.io/docker.io/library/python:3.12-slim                     （DaoCloud 前缀写法，勿与 docker.m.daocloud.io 混用）
#   docker pull docker.nju.edu.cn/library/python:3.12-slim                           （南京大学镜像站）
#   docker pull docker.mirrors.sjtug.sjtu.edu.cn/library/python:3.12-slim            （上海交大镜像站）
#   docker pull mirror.ccs.tencentyun.com/library/python:3.12-slim                   （仅腾讯云 CVM 内网）
# 轩辕免费版 docker.xuanyuan.me 已由部署机实测拒绝（denied: 免费节点当前繁忙），不再使用。
# 若部署机出现跨索引误选（--extra-index-url 会把通用包也指向镜像站域名），改用等价的
# 本地 wheel 版：把 torch-2.16.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl 放进 ./wheels，
# 把下面 --extra-index-url 一行替换为 --find-links ./wheels（本机实测 50/50 锁集合解析通过）。
FROM docker.1ms.run/library/python:3.12-slim

# 与 requirements.txt / constraints.txt 的解析口径一致：锁定的 fastapi / starlette /
# uvicorn / RapidFuzz / annotated-doc / annotated-types 均要求 Python >= 3.11，
# 故基础镜像固定 3.12，不再用 3.10（3.10 下 pip 解析直接 ResolutionImpossible）。

# 固化时区：进程本地时间决定按天计数、按天分表与日志轮转
ENV TZ=Asia/Shanghai
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

WORKDIR /app

COPY requirements.txt constraints.txt ./
# 语义模型固定 device="cpu"，只装 CPU-only torch：国内 PyTorch wheel 索引镜像提供
# 2.16.0+cpu，不带 CUDA 13 / nvidia-* / triton 传递链，镜像体积与构建时间显著下降。
# constraints.txt 锁的就是 torch==2.16.0+cpu，故不会回退到默认源的 CUDA 版。
RUN python -m pip install --no-cache-dir \
      -i https://mirrors.cloud.tencent.com/pypi/simple \
      --extra-index-url https://mirrors.cernet.edu.cn/pytorch/whl/cpu \
      -r requirements.txt

COPY . .
RUN chmod +x run.sh docker-entrypoint.sh

# 实际监听端口由根 .env 的 WGT_PORT 决定，此 EXPOSE 仅为镜像元数据
EXPOSE 7878

# 端口从镜像内根 .env 动态解析，改 WGT_PORT 不需要重建镜像规则
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import sys,urllib.request; from app_config import resolve_port; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%d/health' % resolve_port(), timeout=2).status == 200 else 1)"

ENTRYPOINT ["./docker-entrypoint.sh"]
CMD ["python", "main.py"]
