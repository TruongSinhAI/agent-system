#!/bin/bash
# Autonomous Daemon - Runs continuous self-improvement

set -e

echo "🚀 STARTING AUTONOMOUS DAEMON..."

# Load environment variables
source "$(dirname "$0")/load_env.sh"

if [ -z "$QNSC_API_KEY" ]; then 
    echo "❌ Error: QNSC_API_KEY not set"
    exit 1
fi

echo "✅ API Key configured"
echo "⏱️ Cycle interval: ${AUTONOMOUS_CYCLE_INTERVAL:-3600} seconds"

cd "$(dirname "/usr/bin/bash")/.."
cargo run --release -- autonomous
