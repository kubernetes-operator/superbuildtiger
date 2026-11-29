#!/usr/bin/env bash
# Playce Kube Installer · Upgrade Discovery / Read-only Assessment v0.5
# - Uses only read-only kubectl GET and optional Helm LIST.
# - Never captures Secret contents, kubeconfig, environment variables, or raw node manifests in output.
# - Review internal metadata and obtain customer approval before sharing results.
set -Eeuo pipefail
umask 077

show_help(){ cat <<'USAGE'
Usage:
  bash playce-kube-discovery.sh --context <kubeconfig-context> --output <directory> [--include-network]

Options:
  --context            Mandatory context name, prevents accidental cross-cluster collection.
  --output             Output directory for sanitized report (default: ./playce-assessment).
  --include-network    Opt-in inclusion of node InternalIP/ExternalIP, podCIDR and node PodCIDRs.
  -h, --help           Show this help.

Permissions: read-only kubectl GET on nodes, storageclasses, csidrivers,
             namespaces, kube-system daemonsets/deployments. Optional Helm LIST.
No patch/install/delete/update command is used. It does not determine the
original installation engine conclusively; ownership must be verified separately.
USAGE
}
CONTEXT=""; OUTPUT="./playce-assessment"; INCLUDE_NETWORK=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --context) [[ $# -ge 2 ]] || { echo 'Missing --context argument' >&2; exit 2; }; CONTEXT="$2"; shift 2;;
    --output) [[ $# -ge 2 ]] || { echo 'Missing --output argument' >&2; exit 2; }; OUTPUT="$2"; shift 2;;
    --include-network) INCLUDE_NETWORK=true; shift;;
    -h|--help) show_help; exit 0;;
    *) echo "Unknown argument: $1" >&2; show_help >&2; exit 2;;
  esac
done
[[ -n "$CONTEXT" ]] || { echo 'ERROR: --context is required.' >&2; exit 2; }
command -v kubectl >/dev/null || { echo 'ERROR: kubectl not found.' >&2; exit 3; }
command -v python3 >/dev/null || { echo 'ERROR: python3 not found.' >&2; exit 3; }
kubectl config get-contexts -o name | grep -Fx -- "$CONTEXT" >/dev/null || { echo "ERROR: context not found: $CONTEXT" >&2; exit 4; }
mkdir -p -- "$OUTPUT"
OUTPUT="$(cd -- "$OUTPUT" && pwd -P)"
TEMP="$(mktemp -d)"
trap 'rm -rf -- "$TEMP"' EXIT
export PK_CONTEXT="$CONTEXT" PK_INCLUDE_NETWORK="$INCLUDE_NETWORK"

# Read-only commands only. Keep raw source JSON only in protected temporary directory.
collect() {
  local name="$1"; shift
  if kubectl --context "$CONTEXT" --request-timeout=15s "$@" >"$TEMP/$name.json" 2>"$TEMP/$name.err"; then
    printf 'OK  %s\n' "$name"
  else
    rm -f -- "$TEMP/$name.json"
    printf 'SKIP %s (RBAC/API/timeout, see limitations in report)\n' "$name"
  fi
}
collect version version -o json
collect nodes get nodes -o json
collect namespaces get namespaces -o json
collect storageclasses get storageclasses -o json
collect csidrivers get csidrivers -o json
collect kube_system_ds -n kube-system get daemonsets -o json
collect kube_system_deploy -n kube-system get deployments -o json
collect monitoring_deploy -n monitoring get deployments -o json
collect capi_machines get machines.cluster.x-k8s.io -A -o json
if command -v helm >/dev/null; then
  helm --kube-context "$CONTEXT" list --all-namespaces -o json >"$TEMP/helm.json" 2>"$TEMP/helm.err" || rm -f -- "$TEMP/helm.json"
fi

python3 - "$TEMP" "$OUTPUT" <<'PY'
import datetime, hashlib, json, os, pathlib, sys
src, out = map(pathlib.Path, sys.argv[1:3])
def data(name):
    p = src / (name + '.json')
    if not p.exists(): return None
    try: return json.loads(p.read_text(encoding='utf-8'))
    except Exception: return None
def items(name): return (data(name) or {}).get('items', [])
def meta(o): return (o or {}).get('metadata', {})
def keep_image(container): return {'name':container.get('name'), 'image':container.get('image')}
def system_workloads(name):
    out = []
    for obj in items(name):
        m = meta(obj); template=((obj.get('spec') or {}).get('template') or {}).get('spec') or {}
        containers = template.get('containers') or []
        out.append({'namespace':m.get('namespace','kube-system' if name.startswith('kube_system') else 'monitoring'),
                    'kind':obj.get('kind'),'name':m.get('name'),'images':[keep_image(c) for c in containers]})
    return out
include_network=os.environ.get('PK_INCLUDE_NETWORK') == 'true'
version = data('version') or {}
node_list=[]
for node in items('nodes'):
    m=meta(node); status=node.get('status') or {}; info=status.get('nodeInfo') or {}
    roles=sorted(k.removeprefix('node-role.kubernetes.io/') for k in (m.get('labels') or {}) if k.startswith('node-role.kubernetes.io/'))
    addrs=[{'type':i.get('type'),'address':i.get('address')} for i in status.get('addresses') or [] if i.get('type') in ('InternalIP','ExternalIP')]
    rec={'name':m.get('name'),'roles':roles,'osImage':info.get('osImage'),
         'kernelVersion':info.get('kernelVersion'),'kubeletVersion':info.get('kubeletVersion'),
         'containerRuntimeVersion':info.get('containerRuntimeVersion'),
         'architecture':info.get('architecture'),'operatingSystem':info.get('operatingSystem'),
         'allocatable':{k:status.get('allocatable',{}).get(k) for k in ('cpu','memory','pods')},
         'taints':[{'key':t.get('key'),'effect':t.get('effect')} for t in (node.get('spec') or {}).get('taints',[])]}
    if include_network:
         rec['nodeIPAddresses']=addrs
         rec['podCIDR']=(node.get('spec') or {}).get('podCIDR')
         rec['podCIDRs']=(node.get('spec') or {}).get('podCIDRs')
    node_list.append(rec)
sc=[]
for obj in items('storageclasses'):
    sc.append({'name':meta(obj).get('name'),'provisioner':obj.get('provisioner'),
               'reclaimPolicy':obj.get('reclaimPolicy'),'volumeBindingMode':obj.get('volumeBindingMode'),
               'allowVolumeExpansion':obj.get('allowVolumeExpansion')})
helm=[]
for h in data('helm') or []:
    helm.append({k:h.get(k) for k in ('name','namespace','chart','app_version','status','revision')})
report={
    'schemaVersion':'playce.discovery/v0.5','collectedAt':datetime.datetime.now(datetime.timezone.utc).isoformat(),
    'kubeContextReference':os.environ['PK_CONTEXT'],'installationEngine':'UNKNOWN (must be independently verified)',
    'source':'READ_ONLY_KUBECTL_DISCOVERY',
    'kubernetesVersion':(version.get('serverVersion') or {}).get('gitVersion'),
    'nodes':node_list,
    'namespaces':[meta(i).get('name') for i in items('namespaces')],
    'storageClasses':sc,
    'csiDrivers':[{'name':meta(i).get('name')} for i in items('csidrivers')],
    'systemWorkloads':system_workloads('kube_system_ds')+system_workloads('kube_system_deploy')+system_workloads('monitoring_deploy'),
    'helmReleases':helm,
    'capiMachineNames':[{'namespace':meta(i).get('namespace'),'name':meta(i).get('name')} for i in items('capi_machines')],
    'includeNodeNetworkIdentifiers':include_network,
    'missingSources':[name for name in ('version','nodes','namespaces','storageclasses','csidrivers','kube_system_ds','kube_system_deploy','monitoring_deploy','capi_machines','helm') if data(name) is None],
    'limitations':[ 'No Secrets, kubeconfig material, ConfigMaps, passwords, credentials, or raw manifests exported.',
                   'Does not prove installation engine (Kubespray/kubeadm/Cluster API) or full upgrade compatibility.',
                   'API server cert/SANs, OS package inventory, IP/VLAN/firewall and etcd restore ability require separate assessment.',
                   'Collected image references can expose internal registry names: obtain customer approval before transferring.',
                   'Node IP addresses and pod CIDRs require --include-network opt-in.']}
raw=json.dumps(report,ensure_ascii=False,indent=2)
p=(out/'playce-discovery.json');p.write_text(raw+'\n',encoding='utf-8');p.chmod(0o600)
md=['# Playce Kube Upgrade Discovery — Read-only Assessment',
    '','- Context: `'+report['kubeContextReference']+'`','- Kubernetes: `'+str(report['kubernetesVersion'])+'`',
    '- Nodes: '+str(len(node_list)),'- StorageClasses: '+str(len(sc)),
    '- Helm releases: '+str(len(helm)),'- Install engine: **UNKNOWN — 현장 담당자 확인 필요**',
    '','## Incomplete Sources']
md.extend('- '+n for n in report['missingSources'])
md+=['','## Important','업그레이드 가능 여부나 지원 OS 판정은 수행하지 않았습니다. 실제 업그레이드는 별도 승인, 백업/복원 검증, 엔진별 계획이 필요합니다.']
mdfile=out/'README-assessment.md';mdfile.write_text('\n'.join(md)+'\n',encoding='utf-8');mdfile.chmod(0o600)
sha=hashlib.sha256(p.read_bytes()).hexdigest();checksum=out/'SHA256SUMS.txt'
checksum.write_text(sha+'  playce-discovery.json\n',encoding='utf-8');checksum.chmod(0o600)
print('Sanitized discovery report:', p)
print('Kubernetes version:', report['kubernetesVersion'] or 'UNKNOWN')
print('Missing sources:',len(report['missingSources']))
PY
