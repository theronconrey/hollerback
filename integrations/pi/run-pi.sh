#!/usr/bin/env bash
# Launch only. The extension is disarmed until /hollerback auto.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
exec pi --no-session --no-extensions --no-mcp --no-builtin-tools \
  --no-skills --no-prompt-templates --no-context-files \
  -e ./extension.ts --provider "${HOLLERBACK_PI_PROVIDER:-openai}" \
  --model "${HOLLERBACK_PI_MODEL:-gpt-6.2-sol}"
