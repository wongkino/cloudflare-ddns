FROM python:3.14.8-alpine

WORKDIR /app
# 不讓 pip 執行時順手寫出自己和標準庫的 bytecode，映像少約 9 MB。
RUN PYTHONDONTWRITEBYTECODE=1 pip install --no-cache-dir apprise==2.0.1 \
 && adduser -D -u 10001 app
COPY updater.py .
COPY web ./web
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
RUN printf '%s\n' "$APP_VERSION" > /app/VERSION
USER app

HEALTHCHECK --interval=30s --timeout=3s --start-period=40s --retries=3 \
  CMD find /tmp/healthy -mmin -2 | grep -q .

CMD ["python", "-u", "updater.py"]
