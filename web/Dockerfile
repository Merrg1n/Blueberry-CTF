FROM debian:trixie-slim

ARG DEBIAN_FRONTEND=noninteractive
ARG DEBIAN_MIRROR=http://mirrors.bfsu.edu.cn/debian

RUN echo "deb ${DEBIAN_MIRROR} trixie main" > /etc/apt/sources.list \
    && rm -rf /etc/apt/sources.list.d/* \
    && apt-get update \
    && apt-get -y install --no-install-recommends \
        python3 \
        python3-dotenv \
        python3-flask \
        python3-psycopg-pool \
        python3-passlib \
        python3-psutil \
        python3-gevent \
        python3-rich \
        python3-pycryptodome \
        python3-zstandard \
        gunicorn \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

ENV FLASK_APP=app
EXPOSE 11451

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
CMD ["gunicorn", "app:app"]
