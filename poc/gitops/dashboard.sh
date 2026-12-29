# Sourced by run.sh in its private working directory, after kind is ready.
# The extension API uses the upstream read-only service account and a fresh CA.
if [[ "$0" == "${BASH_SOURCE[0]}" || -z ${work:-} || ${KUBECONFIG:-} != "$work/kubeconfig" ||
      "$work" != "$(pwd -P)" || ! ${cluster:-} =~ ^sector-poc-[0-9a-f]{24}$ ]]; then
  echo "Use run.sh --dashboard with a disposable cluster" >&2
  exit 1
fi
test "$(kubectl config current-context)" = "kind-$cluster"
case "$(kubectl get nodes -o jsonpath='{.items[0].status.nodeInfo.architecture}')" in
  arm64) digest=cb92eb3790e15acc729d601b3ebbbcb1cf523ac935773a800353ffe264628908 ;;
  amd64) digest=75d043fb56bbc07977ec47ea0a5bad54e75a1b1fa85d3ef02a02657dd39c3cff ;;
  *) echo "Unsupported node architecture" >&2; exit 1 ;;
esac
image="quay.io/argoprojlabs/gitops-promoter@sha256:$digest"
kubectl create namespace promoter-system
kubectl kustomize promoter/config/apiserver/certs-manual |
  sed -e "s|image: quay.io/argoprojlabs/gitops-promoter:latest|image: $image|" \
      -e '/- --secure-port=6443/a\
        - --namespace=default
' -e 's/cpu: 1$/cpu: 100m/' -e 's/memory: 1024Mi/memory: 128Mi/' |
  cat > extension.yaml
grep -Fq "image: $image" extension.yaml
kubectl apply -f extension.yaml
bash promoter/hack/gen-apiserver-certs.sh
if ! kubectl wait --for=condition=Available --timeout=120s apiservice/v1alpha1.view.promoter.argoproj.io; then
  kubectl -n promoter-system get pods
  kubectl -n promoter-system logs deploy/promoter-apiserver --tail=10 || true
  exit 1
fi
kubectl get promotionstrategydetails -A
./controller dashboard --port 8080 >dashboard.log 2>&1 &
dashboard_pid=$!
for i in {1..100}; do
  kill -0 "$dashboard_pid"
  if curl -fsS --max-time 2 http://127.0.0.1:8080/healthz >/dev/null 2>&1; then break; fi
  sleep 0.2
done
curl -fsS http://127.0.0.1:8080/ | grep -q '<script'
echo 'Open GitOps Promoter at http://127.0.0.1:8080 while this run is active.'
