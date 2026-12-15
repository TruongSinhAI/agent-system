#!/bin/bash
set -e
echo "🚀 STARTING AUTONOMOUS DAEMON..."
if [ -z "$QNSC_API_KEY" ]; then echo "❌ Error: QNSC_API_KEY not set"; exit 1; fi
echo "✅ API Key configured"
export AUTONOMOUS_CYCLE_INTERVAL=${AUTONOMOUS_CYCLE_INTERVAL:-3600}
echo "⏱️ Cycle interval: ${AUTONOMOUS_CYCLE_INTERVAL} seconds"
cd "$(dirname "$0")/.."
cargo run --release -- autonomous
