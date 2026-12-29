#!/usr/bin/env bash
# All Kubernetes operations use a fresh kind cluster and a private kubeconfig.
set -euo pipefail
umask 077
unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY
unset GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
controller=''
server=''
created=''
if [[ $# -gt 1 || (${1:-} != "" && ${1:-} != --replay) ]]; then
  echo "Usage: $0 [--replay]" >&2
  exit 2
fi
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/sector-poc.XXXXXXXX")
work=$(cd "$work" && pwd -P)
cd "$work"
export KUBECONFIG="$work/kubeconfig"
cluster="sector-poc-$(openssl rand -hex 12)"
cleanup() {
  result=$?
  trap - EXIT
  for pid in "$controller" "$server"; do
    if [[ -n $pid ]]; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
  if [[ -n ${created:-} ]]; then
    kind delete cluster --name "$cluster" --kubeconfig "$KUBECONFIG" || result=1
  fi
  if [[ $result != 0 ]]; then
    for log in controller.log server.log; do
      if [[ -f $log ]]; then tail -n 10 "$log" >&2; fi
    done
  fi
  cd "$here"
  rm -rf -- "$work"
  exit "$result"
}
trap cleanup EXIT

echo "Building Promoter v0.51.0 and its test SCM server"
git -c advice.detachedHead=false clone -q --depth=1 --branch v0.51.0 https://github.com/argoproj-labs/gitops-promoter.git promoter
(
  cd promoter
  test "$(git rev-parse HEAD)" = ad36a9c3fce12850ad2f6e0be260a1725dc1eb83
  # The upstream controller hardcodes its webhook listener to all interfaces.
  sed 's/whr.Start(ctx, fmt.Sprintf(":%d"/whr.Start(ctx, fmt.Sprintf("127.0.0.1:%d"/' cmd/main.go > ../local-main.go
  grep -q 'whr.Start(ctx, fmt.Sprintf("127.0.0.1' ../local-main.go
  printf '{"Replace":{"cmd/main.go":"../local-main.go"}}' > ../loopback.json
  go build -overlay ../loopback.json -o ../controller ./cmd
  go build -o ../scmserver ./test/scmserver/cmd
)

engine=${KIND_EXPERIMENTAL_PROVIDER:-docker}
existing=$("$engine" ps -a --filter "label=io.x-k8s.kind.cluster=$cluster" --format '{{.Names}}')
if [[ -n $existing ]]; then exit 1; fi
created=yes
kind create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" --wait 120s \
  --image docker.io/kindest/node@sha256:3489c7674813ba5d8b1a9977baea8a6e553784dab7b84759d1014dbd78f7ebd5
test "$(kubectl config current-context)" = "kind-$cluster"
kubectl apply --server-side -f promoter/config/crd/bases/ >/dev/null
kubectl wait --for=condition=Established --timeout=60s -f promoter/config/crd/bases/ >/dev/null
sed -e 's/^  name: controller-configuration$/  name: promoter-controller-configuration/' \
    -e 's/watchLocalApplications: true/watchLocalApplications: false/' -e 's/requeueDuration: "5m"/requeueDuration: "2s"/' \
    promoter/config/config/controllerconfiguration.yaml | kubectl apply -f -

export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME='Sector PoC' GIT_AUTHOR_EMAIL='demo@example.invalid'
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
./scmserver --data-dir "$work/data" --ca-out "$work/ca.pem" \
  --admin-addr 127.0.0.1:19000 --github-addr 127.0.0.1:19001 \
  --gitlab-addr= --azuredevops-addr= --bitbucket-addr= --bitbucketdatacenter-addr= \
  --gitea-addr= --forgejo-addr= > server.log 2>&1 &
server=$!
for i in {1..100}; do
  kill -0 "$server"
  if [[ -s ca.pem ]] && curl -fsS http://127.0.0.1:19000/healthz >/dev/null 2>&1; then break; fi
  sleep 0.1
done
kill -0 "$server"
test -s ca.pem
curl -fsS --max-time 3 http://127.0.0.1:19000/healthz >/dev/null
openssl genrsa -out local.pem 2048 2>/dev/null
openssl rsa -in local.pem -pubout -out public.pem 2>/dev/null
kubectl create secret generic local-app --from-file=githubAppPrivateKey=local.pem

PATH="$work/promoter/hack/git:$PATH" SSL_CERT_FILE="$work/ca.pem" GIT_SSL_CAINFO="$work/ca.pem" \
  ./controller controller --metrics-bind-address=0 --health-probe-bind-address=0 \
  --zap-log-level=info > controller.log 2>&1 &
controller=$!
python3 -u "$here/simulate.py" "$cluster" "$@"
