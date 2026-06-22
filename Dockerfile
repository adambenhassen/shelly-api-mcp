# Read-only MCP wrapper over the Shelly Cloud Control API → streamable HTTP at :3000/mcp.
FROM python:3.14-slim
# Named date ranges default to local midnight (naive datetime.now); the cloud reads
# them in the device timezone. No TZ is baked in — set TZ at run time to the device
# zone (e.g. -e TZ=Europe/Ljubljana). tzdata ships so a runtime TZ resolves.
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
EXPOSE 3000
CMD ["python", "server.py"]
