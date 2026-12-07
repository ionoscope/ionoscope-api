ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE} AS p533-build
USER root
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev make ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY tools/install_itur.py tools/itur-source.json /tmp/itur-installer/
RUN python /tmp/itur-installer/install_itur.py /opt/itur-source
RUN make -C /opt/itur-source/Linux all \
    && mkdir -p /opt/itur/bin /opt/itur/lib /opt/itur/data \
    && cp /opt/itur-source/ITURHFProp/Linux/ITURHFProp /opt/itur/bin/ \
    && cp /opt/itur-source/P533/Linux/libp533.so /opt/itur-source/P372/Linux/libp372.so /opt/itur/lib/ \
    && cp /opt/itur-source/P372/Data/*.txt /opt/itur-source/P372/Data/*.bin /opt/itur/data/ \
    && cp /opt/itur-source/README.md /opt/itur-source/source-manifest.json /opt/itur/

FROM ${BASE_IMAGE}
USER root

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV LD_LIBRARY_PATH=/opt/itur/lib

WORKDIR /app

RUN id ionoscope >/dev/null 2>&1 || useradd --uid 10001 --create-home --shell /usr/sbin/nologin ionoscope

COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY --chown=ionoscope:ionoscope . .
COPY --from=p533-build /opt/itur /opt/itur
RUN mkdir -p forecast_cache /app/auth \
    && chown ionoscope:ionoscope /app forecast_cache /app/auth

USER ionoscope

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
