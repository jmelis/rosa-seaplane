#!/usr/bin/env bash
# All Kubernetes operations use a fresh kind cluster and a private kubeconfig.
set -euo pipefail
umask 077
unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY
unset GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
dashboard_pid=''
dashboard=no
# Use the actual Apple Git executable, avoiding xcrun on each controller poll.
if [[ $(uname -s) == Darwin && $(command -v git) == /usr/bin/git ]]; then
  export PATH="$(dirname "$(xcrun --find git)"):$PATH"
fi
controller=''
server=''
created=''
mode=()
step=()
approval=()
coupled=()
while (( $# )); do
  case "$1" in
    --dashboard) dashboard=yes ;;
    --coupled) coupled=(--coupled) ;;
    --approval) approval=(--approval) ;;
    --step) [[ -t 0 ]] || { echo "--step requires an interactive terminal" >&2; exit 2; }
            step=(--step) ;;
    --replay|--api|--from-api|--suite|--scale|--busy|--overlap)
      if (( ${#mode[@]} )); then echo "Choose one simulation mode" >&2; exit 2; fi
      mode=("$1")
      if [[ $1 == --from-api ]]; then
        source_dir=$(cd "${2:?Pass the path to the API checkout}" && pwd -P)
        mode+=("$source_dir")
        shift
      fi ;;
    *) echo "Usage: $0 [--replay | --api | --from-api DIR [--coupled] | --suite | --scale | --busy | --overlap] [--step] [--dashboard] [--approval]" >&2; exit 2 ;;
  esac
  shift
done
if (( ${#approval[@]} )) && [[ ${mode[0]:-} != --api && ${mode[0]:-} != --from-api ]]; then
  echo "--approval requires --api or --from-api" >&2
  exit 2
fi
if (( ${#coupled[@]} )) && [[ ${mode[0]:-} != --from-api ]]; then
  echo "--coupled requires --from-api" >&2
  exit 2
fi
if [[ ${mode[0]:-} == --from-api ]]; then
  command -v oras >/dev/null || { echo "Missing ORAS CLI" >&2; exit 1; }
  mode+=(${coupled[@]+"${coupled[@]}"})
fi
set -- ${mode[@]+"${mode[@]}"} ${step[@]+"${step[@]}"} ${approval[@]+"${approval[@]}"}
for tool in helm terraform git kubectl kind openssl go python3 curl uv; do
  command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/sector-poc.XXXXXXXX")
work=$(cd "$work" && pwd -P)
cd "$work"
export KUBECONFIG="$work/kubeconfig"
cluster="sector-poc-$(openssl rand -hex 12)"
cleanup() {
  result=$?
  trap - EXIT
  for pid in "$dashboard_pid" "$controller" "$server"; do
    if [[ -n $pid ]]; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
  if [[ -n ${created:-} ]]; then
    kind delete cluster --name "$cluster" --kubeconfig "$KUBECONFIG" || result=1
  fi
  if [[ $result != 0 ]]; then
    for log in controller.log server.log dashboard.log; do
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
  if [[ $dashboard == yes ]]; then
    for part in shared components-lib dashboard; do
      (cd ui/"$part" && npm ci --no-fund --no-audit --ignore-scripts)
    done
    (cd ui/dashboard && npm run build:embed)
  fi
  # The upstream controller hardcodes its webhook listener to all interfaces.
  sed -e 's/Start(ctx, fmt.Sprintf(":%d"/Start(ctx, fmt.Sprintf("127.0.0.1:%d"/' \
      -e 's/StartDashboard(ctx, fmt.Sprintf(":%d"/StartDashboard(ctx, fmt.Sprintf("127.0.0.1:%d"/' \
      -e 's/":9082"/"0"/' cmd/main.go > ../local-main.go
  grep -q 'ws.StartDashboard(ctx, fmt.Sprintf("127.0.0.1:' ../local-main.go
  grep -q 'whr.Start(ctx, fmt.Sprintf("127.0.0.1' ../local-main.go
  printf '{"Replace":{"cmd/main.go":"../local-main.go"}}' > ../loopback.json
  CGO_ENABLED=0 go build -overlay ../loopback.json -o ../controller ./cmd
  CGO_ENABLED=0 go build -o ../scmserver ./test/scmserver/cmd
)

engine=${KIND_EXPERIMENTAL_PROVIDER:-docker}
existing=$("$engine" ps -a --filter "label=io.x-k8s.kind.cluster=$cluster" --format '{{.Names}}')
if [[ -n $existing ]]; then exit 1; fi
created=yes
kind create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" --wait 120s \
  --image docker.io/kindest/node@sha256:3489c7674813ba5d8b1a9977baea8a6e553784dab7b84759d1014dbd78f7ebd5
test "$(kubectl config current-context)" = "kind-$cluster"
if [[ ${mode[0]:-} == --from-api ]]; then
  echo "Installing Tekton Pipelines v1.20.0 and an ephemeral OCI registry"
  curl -fsSL --retry 3 https://infra.tekton.dev/tekton-releases/pipeline/previous/v1.20.0/release.yaml -o tekton.yaml
  python3 -c 'import hashlib,sys; sys.exit(hashlib.sha256(open("tekton.yaml","rb").read()).hexdigest() != "3874744ba621599aecd6680006cd1bd3aaf7a761db8f6e37d62c8ae41deee958")'
  kubectl apply --server-side -f tekton.yaml >/dev/null
  kubectl run lab-registry --image=docker.io/library/registry@sha256:b16f50434f3fc0f545c4b340b166b0d80f229c027859729bff1407396d006586 --port=5000
  kubectl expose pod lab-registry --port=5000
  kubectl wait --for=condition=Ready pod/lab-registry --timeout=150s
  kubectl wait -n tekton-pipelines --for=condition=Available deployment --all --timeout=150s
fi
kubectl apply --server-side -f promoter/config/crd/bases/ -f promoter/test/external_crds/argoproj.io_applications.yaml >/dev/null
kubectl wait --for=condition=Established --timeout=60s -f promoter/config/crd/bases/ -f promoter/test/external_crds/argoproj.io_applications.yaml >/dev/null
sed -e 's/^  name: controller-configuration$/  name: promoter-controller-configuration/' \
    -e 's/requeueDuration: "5m"/requeueDuration: "2s"/' \
    promoter/config/config/controllerconfiguration.yaml | kubectl apply -f -

export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME='Sector PoC' GIT_AUTHOR_EMAIL='demo@example.invalid'
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
./scmserver --token local-nudge --data-dir "$work/data" --ca-out "$work/ca.pem" \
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

TMPDIR="$work" PATH="$work/promoter/hack/git:$PATH" SSL_CERT_FILE="$work/ca.pem" GIT_SSL_CAINFO="$work/ca.pem" \
  ./controller controller --metrics-bind-address=0 --health-probe-bind-address=0 \
  --zap-log-level=info > controller.log 2>&1 &
controller=$!
if [[ $dashboard == yes ]]; then
  source "$here/dashboard.sh"
fi
echo "Inspect simulated applications with kubectl --kubeconfig '$KUBECONFIG' get applications.argoproj.io"
echo "Inspect gates with kubectl --kubeconfig '$KUBECONFIG' get changetransferpolicies -o yaml"
uv run --no-project --python ">=3.13" --with PyYAML --with Jinja2 --with ruamel.yaml python -B -u "$here/simulate.py" "$cluster" "$@"
if [[ $dashboard == yes ]]; then
  kill -0 "$dashboard_pid"
  curl -fsS 'http://127.0.0.1:8080/list?kind=PromotionStrategyDetails&namespace=default' |
    python3 -c 'import json,sys; assert any(v["metadata"]["name"] == "sectors" and len(v["changeTransferPolicies"]) >= 4 for v in json.load(sys.stdin))'
  if (( ${#step[@]} )); then read -r -p "Press Enter to shut down the dashboard and delete the test cluster. " answer; fi
fi
