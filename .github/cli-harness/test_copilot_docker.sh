#!/usr/bin/env bash
set -euo pipefail
trusted=$(cd "$(dirname "$0")" && pwd)
id="copilot-mock-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}-$$"
net="$id-net"; proxy="$id-proxy"; image="$id-image"; tmp=$(mktemp -d)
cleanup() {
  docker logs "$proxy" 2>/dev/null || true
  docker rm -f "$proxy" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  docker image rm "$image" >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
trap cleanup EXIT
# All provider replies are synthetic. No secrets in the job or containers.
docker build -q --build-arg INSTALL_COPILOT=1 -t "$image" "$trusted"
docker network create --internal "$net" >/dev/null
[[ "$(docker network inspect --format '{{.Internal}} {{.EnableIPv6}}' "$net")" = "true false" ]]
mkdir -p "$tmp/case" "$tmp/case-meta" "$tmp/output" "$tmp/meter"
printf 'x = 1\n' > "$tmp/case/a.py"
printf 'diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 2\n+x = 1\n' > "$tmp/case-meta/diff.patch"
printf 'Review the exact synthetic change using the same immutable tools.\n' > "$tmp/prompt.txt"
printf '{"models":[{"slug":"deepseek-flash","context_window":193536}]}' > "$tmp/catalog.json"
chmod -R a+rX "$tmp"; chmod 0777 "$tmp/output" "$tmp/meter"
docker run -d --name "$proxy" --network "$net" --network-alias review-proxy --read-only --cap-drop ALL --security-opt no-new-privileges -e METER_PATH=/meter/meter.json -e SYNTHETIC_REASONING_TASK="${SYNTHETIC_REASONING_TASK:-0}" -v "$tmp/meter:/meter:rw" -v "$trusted:/trusted:ro" "$image" python3 /trusted/test_copilot_mock_server.py >/dev/null
ip=$(docker inspect --format "{{(index .NetworkSettings.Networks \"$net\").IPAddress}}" "$proxy")
common=(--network "$net" --add-host "review-proxy:$ip" --read-only --cap-drop ALL --security-opt no-new-privileges)
probe='import http.client,pathlib,socket,sys;assert socket.gethostbyname("review-proxy")==sys.argv[1];assert not any(r.split()[1]=="00000000" for r in pathlib.Path("/proc/net/route").read_text().splitlines()[1:]);c=http.client.HTTPConnection("review-proxy",8080,timeout=3);c.request("GET","/health");assert c.getresponse().status==200'
ready=false
for _ in $(seq 1 10); do
  if docker run --rm "${common[@]}" "$image" python3 -c "$probe" "$ip"; then ready=true; break; fi
  sleep 1
done
[[ "$ready" = true ]]
docker run --rm "${common[@]}" --tmpfs /tmp:rw,exec,nosuid,size=512m --pids-limit 192 --memory 4g --cpus 2 \
  -e SYNTHETIC_COPILOT_SHAPE=1 -e CASE_DIR=/case -e CASE_DIFF_FILE=/case-meta/diff.patch -e BASE_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa -e HEAD_SHA=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb -e MODEL=deepseek-flash \
  -e PROMPT_FILE=/prompt.txt -e OUTPUT_FILE=/output/result.json -e BENCHMARK_BASE_URL=http://review-proxy:8080/v1 -e BENCHMARK_FAKE_TOKEN=benchmark-00000000000000000000000000000000 -e BENCHMARK_MODEL_CATALOG=/catalog.json \
  -v "$tmp/case:/case:ro" -v "$tmp/case-meta:/case-meta:ro" -v "$tmp/prompt.txt:/prompt.txt:ro" -v "$tmp/catalog.json:/catalog.json:ro" -v "$trusted:/trusted:ro" -v "$tmp/output:/output:rw" "$image" python3 /trusted/copilot_runner.py
python3 - "$tmp/output/result.json" "$tmp/meter/meter.json" "$trusted" <<'PY'
import json,sys
r=json.load(open(sys.argv[1]))
m=json.load(open(sys.argv[2]))
sys.path.insert(0,sys.argv[3])
from store_cli_result import valid_result,public_result
row={"case":1,"base":"a"*40,"head":"b"*40}
valid_result("copilot-cli",row,public_result("copilot-cli",r),m)
assert m["strict_routing"] is True and m["forwarded_tool_counts"]==[4,5] and len(m["inference_attestations"])==4
assert r['native_review']=={'agent':'code-review','completed':True,'byok_requests':4}
assert r['model']=='deepseek-flash' and r['cli_effort']=='max'
assert r['usage']=={'input_tokens':400,'cached_input_tokens':0,'output_tokens':120}
assert 'Synthetic review fixture' in r['review_text']
print('Pinned Copilot native review: 4 synthetic model requests, no provider requests')
PY
[[ "$(docker logs "$proxy" 2>&1 | grep -c '^SYNTHETIC_REQUEST ')" = 4 ]]

! docker logs "$proxy" 2>&1 | grep -q '^UNEXPECTED_DISCOVERY'
