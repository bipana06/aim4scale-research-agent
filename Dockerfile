# 1) Build the web page
FROM node:20-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build


# 2) Run the backend, which also serves the built page
FROM python:3.12-slim
WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY backend/ backend/
COPY --from=web /web/dist frontend/dist
WORKDIR /app/backend
# Writes the Gemini key (from a Railway variable) to a file, then starts the app
CMD sh -c 'printf "%s" "$GCP_SA_KEY_JSON" > /tmp/gcp-key.json && chmod 600 /tmp/gcp-key.json && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips="*"'