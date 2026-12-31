#!/usr/bin/env bash
# Launch only. The extension arms itself hands-free on session start if hollerback has made
# its key the answerer of the owner's DM. HOLLERBACK_PI_DISARM=1 starts it disarmed.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
exec pi --no-session --no-extensions --no-mcp --no-builtin-tools \
  --no-skills --no-prompt-templates --no-context-files \
  -e ./extension.ts --provider "${HOLLERBACK_PI_PROVIDER:-openai}" \
  --model "${HOLLERBACK_PI_MODEL:-gpt-6.2-sol}"
