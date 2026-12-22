FROM mcr.microsoft.com/dotnet/sdk:10.0-noble AS build
WORKDIR /src
COPY fasterstone fasterstone
COPY exp exp
RUN dotnet publish exp/Experiment.csproj -c Release -o /out

FROM mcr.microsoft.com/dotnet/runtime:10.0-noble
ARG SOURCE_URL=https://github.com/ice-cry-stal/HearthPilot-fasterstone-fixes
LABEL org.opencontainers.image.source=$SOURCE_URL \
      org.opencontainers.image.licenses=AGPL-3.0-only
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv \
    && pip install --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu 'torch==2.8.0+cpu' 'numpy==2.2.6' 'fastapi==0.115.12' 'uvicorn==0.34.3'
WORKDIR /app
COPY LICENSE NOTICE ./
COPY --from=build /out ./worker/
COPY exp/*.py ./exp/
COPY deploy/cloud-run/decks-all.json ./exp/
COPY deploy/cloud-run/server.py ./
COPY checkpoints/g12c2-final.pt ./hearthpilot-g12c2.pt
USER $APP_UID
CMD ["python", "server.py"]
