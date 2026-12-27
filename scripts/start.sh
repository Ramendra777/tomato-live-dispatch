#!/bin/sh
set -eu

PORT="${PORT:-8000}"

echo "Running database migrations..."
alembic upgrade head

echo "Starting dispatch worker..."
python -m app.dispatch.worker &
WORKER_PID=$!

echo "Starting API server on port ${PORT}..."
uvicorn app.main:app --host 0.0.0.0 --port "${PORT}" &
API_PID=$!

cleanup() {
    kill -TERM "${API_PID}" "${WORKER_PID}" 2>/dev/null || true
    wait "${API_PID}" 2>/dev/null || true
    wait "${WORKER_PID}" 2>/dev/null || true
}

trap 'cleanup; exit 0' INT TERM

# Exit non-zero if either process stops so Render restarts the container.
while true; do
    if ! kill -0 "${API_PID}" 2>/dev/null; then
        echo "API process exited; shutting down worker so service restarts."
        kill -TERM "${WORKER_PID}" 2>/dev/null || true
        wait "${WORKER_PID}" 2>/dev/null || true
        exit 1
    fi
    if ! kill -0 "${WORKER_PID}" 2>/dev/null; then
        echo "Dispatch worker exited; shutting down API so service restarts."
        kill -TERM "${API_PID}" 2>/dev/null || true
        wait "${API_PID}" 2>/dev/null || true
        exit 1
    fi
    sleep 1
done
