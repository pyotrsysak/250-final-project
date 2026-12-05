#!/usr/bin/env bash
# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

# Start the server components. Run from the project root.
# Usage: ./run_server.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Check for .env
if [ ! -f .env ]; then
    echo "WARNING: .env not found. Copy .env.example to .env and fill in your keys."
fi

# Create frames dir
mkdir -p frames

echo "Starting Flask server..."
python server/app.py
