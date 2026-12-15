#!/bin/bash
# Load environment variables for agent-system

export QNSC_API_KEY=$(grep QNSC_API_KEY ~/.hermes/.env | cut -d'=' -f2)
export TELEGRAM_BOT_TOKEN=$(grep TELEGRAM_BOT_TOKEN ~/.hermes/.env | cut -d'=' -f2)
export TELEGRAM_CHAT_ID=$(grep TELEGRAM_CHAT_ID ~/.hermes/.env | cut -d'=' -f2)

echo "✅ Environment variables loaded"
echo "QNSC_API_KEY: ${QNSC_API_KEY:0:20}..."
