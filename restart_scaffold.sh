#!/usr/bin/env bash

# Configuration
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_MODULE="app:app"
HOST="0.0.0.0"
PORT="8000"
LOG_FILE="$APP_DIR/uvicorn.log"
PATTERN="uvicorn $APP_MODULE"

PYTHON_BIN="$APP_DIR/.venv/bin/python"

if [[ ! -x "$PYTHON_BIN" ]]; then
    echo "Error: project virtual environment is unavailable: $PYTHON_BIN"
    echo "Create or repair .venv, then install the project dependencies."
    exit 1
fi

cd "$APP_DIR" || exit 1

echo "Stopping existing Uvicorn process..."
if pgrep -f "$PATTERN" > /dev/null; then
    pkill -f "$PATTERN"
    
    # Wait up to 5 seconds for graceful shutdown
    for i in {1..5}; do
        if ! pgrep -f "$PATTERN" > /dev/null; then
            break
        fi
        sleep 1
    done

    # Force kill if still hanging
    if pgrep -f "$PATTERN" > /dev/null; then
        echo "Process did not stop gracefully, forcing termination..."
        pkill -9 -f "$PATTERN"
        sleep 1
    fi
    echo "Stopped."
else
    echo "No existing process found."
fi

echo "Starting Uvicorn in background..."
nohup "$PYTHON_BIN" -m uvicorn "$APP_MODULE" --host "$HOST" --port "$PORT" > "$LOG_FILE" 2>&1 &

sleep 2

if pgrep -f "$PATTERN" > /dev/null; then
    NEW_PID=$(pgrep -f "$PATTERN" | head -n 1)
    echo "Success! Uvicorn is running (PID: $NEW_PID) on http://$HOST:$PORT"
    echo "Logs are being written to: $LOG_FILE"
else
    echo "Error: Failed to start Uvicorn. Check $LOG_FILE for details."
    exit 1
fi
