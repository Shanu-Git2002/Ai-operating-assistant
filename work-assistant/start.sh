#!/usr/bin/env bash
# Start the Work Assistant local server.
cd "$(dirname "$0")"
echo "Starting Work Assistant → http://localhost:8765"
exec python3 server/main.py
