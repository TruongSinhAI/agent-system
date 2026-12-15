#!/bin/bash
set -e
echo "🔍 RESEARCHING SYSTEM IMPROVEMENTS..."
if [ -z "$QNSC_API_KEY" ]; then echo "❌ Error: QNSC_API_KEY not set"; exit 1; fi
echo "✅ Using QNSC/Hermes provider"
cd "$(dirname "$0")/.."
cargo run --release -- autonomous
