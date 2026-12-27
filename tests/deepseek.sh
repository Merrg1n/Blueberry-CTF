set -eu
cd "$(dirname "$0")/../llm-gateway"
test -x ./gateway.test || { echo "Build llm-gateway/gateway.test first"; exit 1; }
read -rs -p "DeepSeek test key: " key
printf '\n'
printf '%s' "$key" | TMPDIR=/dev/shm RUN_DEEPSEEK_TEST=1 ./gateway.test -test.run '^TestDeepSeekLive$' -test.v -test.timeout 4m
