FROM python:3.12-alpine

# 只为时区；没有其它依赖，构建不需要联网装包
RUN apk add --no-cache tzdata

WORKDIR /app
COPY app ./app

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8080 \
    TZ=Asia/Shanghai

VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=4s --start-period=5s \
  CMD wget -qO- http://127.0.0.1:8080/healthz >/dev/null || exit 1

CMD ["python", "-m", "app.main"]
