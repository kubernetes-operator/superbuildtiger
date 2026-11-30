#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Playce Kube air-gap installer — runs on the deploy server (Bastion), as root.

Generated into every installer bundle by SuperBuildTiger. Python 3.6+ standard library only.

Flow (interactive wizard, `sudo ./install.sh`):
  1. 번들 검증            SHA256SUMS
  2. Bastion 구성         container runtime (offline bootstrap if missing), file/OS repository (nginx :8080),
                          image registry (registry:2 :5000), image push, kubectl
  3. 클러스터별
     a. 설정 확인         nodes / IP / roles / SSH user — editable
     b. 접속 테스트       ping, TCP 22, SSH key, sudo, OS, CPU/메모리/디스크, 시간차, 노드→Bastion 저장소 접근
     c. 노드 준비         OS 저장소 전환, 필수 패키지 설치, 튜닝 (swap, 커널 모듈, sysctl, limits, 방화벽, SELinux, hosts, 시간)
     d. 클러스터 설치     Kubespray cluster.yml (공식 실행 이미지, 오프라인 설정)
     e. kubeconfig        ~/.kube/config 에 context=<클러스터 이름> 으로 병합 → kubectl config use-context <이름>

Every step can also be run alone:  sudo ./install.sh <verify|repo|check|prepare|deploy|kubeconfig|status|contexts|reset> [cluster]
"""
from __future__ import print_function

import argparse
import datetime
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUNDLE = json.load(open(os.path.join(HERE, "bundle.json")))
ASSUME_YES = False
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

B, R, G, Y, C, X = "\033[1m", "\033[31m", "\033[32m", "\033[33m", "\033[36m", "\033[0m"
if not sys.stdout.isatty():
    B = R = G = Y = C = X = ""


# --------------------------------------------------------------------------- console helpers
def title(t):
    print("\n" + B + C + "━━ " + t + " " + "━" * max(3, 60 - len(t)) + X)


def ok(t):
    print("  " + G + "✔" + X + " " + t)


def warn(t):
    print("  " + Y + "⚠" + X + " " + t)


def bad(t):
    print("  " + R + "✖" + X + " " + t)


class Abort(Exception):
    pass


def ask(prompt, default=None, validate=None):
    while True:
        if ASSUME_YES and default is not None:
            return default
        sfx = " [" + str(default) + "]" if default not in (None, "") else ""
        try:
            v = input("  ? " + prompt + sfx + ": ").strip()
        except EOFError:
            raise Abort("입력이 종료되었습니다")
        if not v and default is not None:
            v = str(default)
        if validate:
            err = validate(v)
            if err:
                bad(err)
                continue
        return v


def yes(prompt, default=True):
    if ASSUME_YES:
        return default
    d = "Y/n" if default else "y/N"
    while True:
        try:
            v = input("  ? " + prompt + " (" + d + "): ").strip().lower()
        except EOFError:
            raise Abort("입력이 종료되었습니다")
        if not v:
            return default
        if v in ("y", "yes", "예", "ㅛ"):
            return True
        if v in ("n", "no", "아니오", "ㅜ"):
            return False


def confirm_word(word, message):
    print("\n  " + Y + message + X)
    if ASSUME_YES:
        return
    v = input("  계속하려면 '" + word + "' 를 입력하세요: ").strip()
    if v != word:
        raise Abort("취소되었습니다")


def table(rows, header):
    w = [max(len(str(r[i])) for r in [header] + rows) for i in range(len(header))]
    line = "  " + "  ".join(str(h).ljust(w[i]) for i, h in enumerate(header))
    print(B + line + X)
    for r in rows:
        print("  " + "  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)))


def valid_ip(v):
    try:
        ipaddress.ip_address(v)
        return None
    except ValueError:
        return "IP 주소 형식이 아닙니다: " + v


def valid_host(v):
    if not valid_ip(v):
        return None
    if re.match(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$", v or ""):
        return None
    return "IP 또는 FQDN을 입력하세요"


# --------------------------------------------------------------------------- process helpers
class Ctx(object):
    def __init__(self, work_dir):
        self.work = work_dir
        self.logs = os.path.join(work_dir, "logs")
        self.state_path = os.path.join(work_dir, "state.json")
        self.rt = None
        for d in (self.work, self.logs):
            if not os.path.isdir(d):
                os.makedirs(d)
        self.state = json.load(open(self.state_path)) if os.path.exists(self.state_path) else {}
        self.state.setdefault("bundle_id", BUNDLE["bundle_id"])
        self.state.setdefault("bastion_host", BUNDLE["bastion"]["host"])
        self.state.setdefault("clusters", {})
        for c in BUNDLE["clusters"]:
            st = self.state["clusters"].setdefault(c["name"], {})
            st.setdefault("nodes", [dict(n) for n in c["nodes"]])
            st.setdefault("ssh_user", c["ssh_user"])
            st.setdefault("ssh_key", os.path.expanduser("~/.ssh/id_rsa"))
            st.setdefault("steps", {})
        self.save()

    def save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.state_path)

    def mark(self, cluster, step, value=True):
        if cluster is None:
            self.state.setdefault("steps", {})[step] = value
        else:
            self.state["clusters"][cluster]["steps"][step] = value
        self.save()

    @property
    def bastion(self):
        return self.state["bastion_host"]

    def logfile(self, name):
        return os.path.join(self.logs, datetime.datetime.now().strftime("%Y%m%d-%H%M%S-") + name + ".log")


def sh(cmd, check=True, capture=False, log=None, env=None, quiet=False, input_text=None):
    """Run a command. capture → return stdout; log → tee to file."""
    if not quiet and not capture:
        print("  " + C + "$ " + (cmd if isinstance(cmd, str) else " ".join(cmd)) + X)
    if capture:
        p = subprocess.Popen(cmd, shell=isinstance(cmd, str), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, env=env, stdin=subprocess.PIPE if input_text else None)
        out, err = p.communicate(input_text)
        if check and p.returncode != 0:
            raise RuntimeError("명령 실패 (" + str(p.returncode) + "): " + str(cmd) + "\n" + err[-1500:])
        return out
    lf = open(log, "a") if log else None
    p = subprocess.Popen(cmd, shell=isinstance(cmd, str), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True, env=env, bufsize=1)
    for line in p.stdout:
        sys.stdout.write(line)
        if lf:
            lf.write(line)
    p.wait()
    if lf:
        lf.close()
    if check and p.returncode != 0:
        raise RuntimeError("명령 실패 (" + str(p.returncode) + "): " + str(cmd) + (" — 로그: " + log if log else ""))
    return p.returncode


def os_release():
    d = {}
    try:
        for line in open("/etc/os-release"):
            if "=" in line:
                k, v = line.rstrip().split("=", 1)
                d[k] = v.strip('"')
    except IOError:
        pass
    return d


def local_os_key():
    d = os_release()
    i, v = d.get("ID", ""), d.get("VERSION_ID", "")
    if i == "ubuntu":
        return "ubuntu-" + v
    if i in ("rocky", "rhel", "almalinux", "centos", "ol") or "rhel" in d.get("ID_LIKE", ""):
        return "el" + v.split(".")[0]
    return None


def bpath(rel):
    return os.path.join(HERE, rel)


def cluster_def(name):
    for c in BUNDLE["clusters"]:
        if c["name"] == name:
            return c
    raise Abort("번들에 없는 클러스터: " + name)


def asset_set(c):
    for s in BUNDLE["asset_sets"]:
        if s["dir"] == c.get("asset_set"):
            return s
    return None


# --------------------------------------------------------------------------- 1. verify
def cmd_verify(ctx):
    title("1. 번들 무결성 검증 (SHA256SUMS)")
    bad_files = []
    lines = [l for l in open(bpath("SHA256SUMS")).read().splitlines() if l.strip()]
    for i, line in enumerate(lines, 1):
        digest, rel = line.split("  ", 1)
        p = bpath(rel)
        h = hashlib.sha256()
        try:
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(4 << 20), b""):
                    h.update(chunk)
        except IOError:
            bad_files.append(rel + " (없음)")
            continue
        if h.hexdigest() != digest:
            bad_files.append(rel)
        sys.stdout.write("\r  검사 %d/%d" % (i, len(lines)))
        sys.stdout.flush()
    print("")
    if bad_files:
        for b_ in bad_files:
            bad("체크섬 불일치: " + b_)
        raise Abort("번들이 손상되었거나 변경되었습니다. 다시 복사하세요.")
    ok("모든 파일 체크섬 일치 (%d개, 번들 %s)" % (len(lines), BUNDLE["bundle_id"]))
    ctx.mark(None, "verified")


# --------------------------------------------------------------------------- 2. Bastion repo/registry
def detect_runtime(ctx, bootstrap=True):
    if ctx.rt:
        return ctx.rt
    for rt in ("podman", "docker"):
        if shutil.which(rt):
            if rt == "docker" and subprocess.call(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
                continue
            ctx.rt = rt
            return rt
    if not bootstrap or BUNDLE["mode"] != "airgap":
        raise Abort("podman 또는 docker가 필요합니다")
    key = local_os_key()
    repo = next((r for r in BUNDLE["os_repos"] if r["key"] == key), None)
    if not repo:
        raise Abort("컨테이너 런타임이 없고, 이 Bastion OS(%s)용 오프라인 저장소가 번들에 없습니다. podman을 먼저 설치하세요." % key)
    warn("컨테이너 런타임이 없어 번들의 오프라인 저장소에서 podman을 설치합니다 (%s)" % key)
    if not yes("podman을 설치할까요?", True):
        raise Abort("podman이 필요합니다")
    path = extract_os_repo(ctx, repo)
    if repo["format"] == "deb":
        lst = os.path.join(ctx.work, "playce-local.list")
        open(lst, "w").write("deb [trusted=yes] file:%s ./\n" % path)
        opts = "-o Dir::Etc::SourceList=%s -o Dir::Etc::SourceParts=/dev/null" % lst
        sh("apt-get %s update" % opts)
        sh("DEBIAN_FRONTEND=noninteractive apt-get %s install -y --no-install-recommends podman" % opts)
    else:
        sh("dnf -y --disablerepo='*' --repofrompath=playce,file://%s --setopt=playce.gpgcheck=0 install podman" % path)
    ctx.rt = "podman"
    return "podman"


def extract_os_repo(ctx, repo):
    dest = os.path.join(ctx.work, "repo")
    target = os.path.join(dest, "os", repo["key"])
    if not os.path.isdir(target):
        with tarfile.open(bpath(repo["path"])) as tf:
            tf.extractall(dest)
    return target


def rt(ctx, args, **kw):
    return sh([ctx.rt] + args, **kw)


def running(ctx, name):
    out = sh([ctx.rt, "ps", "--format", "{{.Names}}"], capture=True, check=False)
    return name in out.split()


def cmd_repo(ctx):
    if BUNDLE["mode"] != "airgap":
        ok("Online 모드: 저장소·레지스트리 구성 생략")
        return
    title("2. Bastion 저장소·레지스트리 구성")
    ips = sh("hostname -I 2>/dev/null || true", capture=True, check=False).split()
    print("  이 서버의 IP: " + (", ".join(ips) or "확인 불가"))
    print("  노드들은 Bastion의 이 주소로 파일 저장소(:%d)와 레지스트리(:%d)에 접속합니다."
          % (BUNDLE["ports"]["files"], BUNDLE["ports"]["registry"]))
    host = ask("Bastion 주소 (노드에서 접근 가능한 IP/FQDN)", ctx.bastion, valid_host)
    if host != ctx.bastion:
        warn("Bastion 주소가 %s → %s 로 변경됩니다 (오프라인 설정에 반영)" % (ctx.bastion, host))
        ctx.state["bastion_host"] = host
        ctx.save()
    detect_runtime(ctx)
    ok("컨테이너 런타임: " + ctx.rt)
    repo = os.path.join(ctx.work, "repo")
    reg = os.path.join(ctx.work, "registry")
    for d in (repo, reg):
        if not os.path.isdir(d):
            os.makedirs(d)
    # files + OS repos
    for s in BUNDLE["asset_sets"]:
        marker = os.path.join(repo, ".extracted-" + s["dir"].replace("/", "_"))
        if not os.path.exists(marker):
            print("  파일 저장소 압축 해제: " + s["dir"])
            with tarfile.open(bpath(s["files"]["offline-files"])) as tf:
                tf.extractall(repo)
            open(marker, "w").write("ok")
    for r in BUNDLE["os_repos"]:
        extract_os_repo(ctx, r)
        ok("OS 패키지 저장소: /os/%s (%s)" % (r["key"], r["format"]))
    open(os.path.join(repo, "healthz"), "w").write("playce-repo-ok\n")
    infra = BUNDLE["asset_sets"][0]
    rt(ctx, ["load", "-i", bpath(infra["files"]["infra-images"])], quiet=True)
    sec = ["--security-opt", "label=disable"]
    if running(ctx, "playce-files"):
        rt(ctx, ["rm", "-f", "playce-files"], capture=True, check=False)
    rt(ctx, ["run", "-d", "--name", "playce-files", "--restart=always"] + sec +
       ["-p", "%d:80" % BUNDLE["ports"]["files"], "-v", repo + ":/usr/share/nginx/html:ro", infra["infra_images"]["nginx"]], capture=True)
    ok("파일·OS 저장소 기동: http://%s:%d/" % (ctx.bastion, BUNDLE["ports"]["files"]))
    if not running(ctx, "playce-registry"):
        rt(ctx, ["rm", "-f", "playce-registry"], capture=True, check=False)
        rt(ctx, ["run", "-d", "--name", "playce-registry", "--restart=always"] + sec +
           ["-p", "%d:5000" % BUNDLE["ports"]["registry"], "-v", reg + ":/var/lib/registry", infra["infra_images"]["registry"]], capture=True)
    ok("이미지 레지스트리 기동: %s:%d" % (ctx.bastion, BUNDLE["ports"]["registry"]))
    pushed = set(ctx.state.get("pushed_images", []))
    for s in BUNDLE["asset_sets"]:
        todo = [i for i in s["images"] if i not in pushed]
        if not todo:
            ok("이미지 등록 완료 상태 (%s)" % s["dir"])
            continue
        print("  클러스터 이미지 로드: " + s["dir"])
        rt(ctx, ["load", "-i", bpath(s["files"]["cluster-images"])], capture=True)
        for n, img in enumerate(todo, 1):
            dst = "localhost:%d/%s" % (BUNDLE["ports"]["registry"], strip_registry(img))
            rt(ctx, ["tag", img, dst], capture=True)
            push = ["push", "--tls-verify=false", dst] if ctx.rt == "podman" else ["push", dst]
            rt(ctx, push, capture=True)
            pushed.add(img)
            sys.stdout.write("\r  이미지 등록 %d/%d" % (n, len(todo)))
            sys.stdout.flush()
        print("")
        ctx.state["pushed_images"] = sorted(pushed)
        ctx.save()
    install_kubectl(ctx)
    ctx.mark(None, "repo")
    ok("Bastion 구성 완료")
    warn("방화벽: 모든 노드 → %s TCP %d, %d 허용 필요" % (ctx.bastion, BUNDLE["ports"]["files"], BUNDLE["ports"]["registry"]))


def strip_registry(img):
    first = img.split("/", 1)[0]
    if "/" in img and ("." in first or ":" in first or first == "localhost"):
        return img.split("/", 1)[1]
    return img


def install_kubectl(ctx):
    vers = sorted({c["kube_version"] for c in BUNDLE["clusters"] if c.get("kube_version")},
                  key=lambda v: [int(x) for x in v.split(".")])
    if not vers:
        return
    v, arch = vers[-1], BUNDLE["clusters"][0]["arch"]
    src = os.path.join(ctx.work, "repo", "offline-files", "dl.k8s.io", "release", "v" + v, "bin", "linux", arch, "kubectl")
    if not os.path.exists(src):
        warn("번들에서 kubectl을 찾지 못했습니다: " + src)
        return
    shutil.copy(src, "/usr/local/bin/kubectl")
    os.chmod("/usr/local/bin/kubectl", 0o755)
    ok("kubectl v%s 설치: /usr/local/bin/kubectl" % v)


# --------------------------------------------------------------------------- 3a. settings
def choose_clusters(ctx, arg):
    names = [c["name"] for c in BUNDLE["clusters"]]
    if arg:
        if arg == "all":
            return names
        cluster_def(arg)
        return [arg]
    if len(names) == 1:
        return names
    title("설치할 클러스터 선택")
    for i, n in enumerate(names, 1):
        st = ctx.state["clusters"][n]["steps"]
        print("  %d) %-20s %s" % (i, n, "설치됨" if st.get("deployed") else ""))
    v = ask("번호 (쉼표로 여러 개, all=전체)", "all")
    if v == "all":
        return names
    out = []
    for x in v.split(","):
        x = x.strip()
        if x.isdigit() and 1 <= int(x) <= len(names):
            out.append(names[int(x) - 1])
    return out or names


def review_settings(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    title("3a. [%s] 설정 확인" % name)
    print("  Kubespray %s · Kubernetes %s · %s · CNI %s · OS %s · 설치방식 %s"
          % (c["engine_release"], c.get("kube_version") or "기본", c["arch"], c.get("cni"), c.get("os_key"), BUNDLE["mode"]))
    if c.get("api_endpoint"):
        print("  외부 API 주소: " + c["api_endpoint"])
    while True:
        table([[i + 1, n["name"], n["ip"], ",".join(n["roles"])] for i, n in enumerate(st["nodes"])], ["#", "노드", "IP", "역할"])
        print("  SSH: %s@<IP>  키 %s" % (st["ssh_user"], st["ssh_key"]))
        if not yes("이 설정으로 진행할까요? (n = 수정)", True):
            for n in st["nodes"]:
                n["ip"] = ask("%s IP" % n["name"], n["ip"], valid_ip)
                n["name"] = ask("%s 이름(hostname)" % n["name"], n["name"],
                                lambda v: None if NAME_RE.match(v) else "소문자·숫자·하이픈만")
            st["ssh_user"] = ask("SSH 사용자", st["ssh_user"])
            st["ssh_key"] = ask("SSH 개인키 경로", st["ssh_key"], lambda v: None if os.path.isfile(os.path.expanduser(v)) else "파일이 없습니다")
            ips = [n["ip"] for n in st["nodes"]]
            if len(set(ips)) != len(ips):
                bad("IP가 중복됩니다")
                continue
            ctx.save()
            continue
        break
    key = os.path.expanduser(st["ssh_key"])
    if not os.path.isfile(key):
        warn("SSH 키가 없습니다: " + key)
        if yes("새 SSH 키를 생성할까요? (ed25519)", True):
            key = os.path.expanduser("~/.ssh/id_ed25519")
            if not os.path.exists(key):
                sh(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key])
            st["ssh_key"] = key
        else:
            st["ssh_key"] = ask("SSH 개인키 경로", st["ssh_key"], lambda v: None if os.path.isfile(os.path.expanduser(v)) else "파일이 없습니다")
    ctx.save()


# --------------------------------------------------------------------------- 3b. checks
PROBE = ("sudo -n true 2>/dev/null && echo SUDO=ok || echo SUDO=fail; . /etc/os-release; echo OS=$ID-$VERSION_ID; "
         "echo HOST=$(hostname); echo CPU=$(nproc); echo MEM=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo); "
         "echo DISK=$(df -Pm / | awk 'NR==2{print $4}'); echo TIME=$(date +%s); "
         "echo PY=$(command -v python3 >/dev/null && echo ok || echo none); "
         "echo SWAP=$(awk 'NR>1' /proc/swaps | wc -l); "
         "echo REPO=$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://BASTION:FPORT/healthz 2>/dev/null || echo 000); "
         "echo REG=$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://BASTION:RPORT/v2/ 2>/dev/null || echo 000)")


def ssh_base(st):
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new",
            "-i", os.path.expanduser(st["ssh_key"])]


def probe_node(ctx, st, n):
    r = {"ping": False, "port22": False, "ssh": False}
    r["ping"] = subprocess.call(["ping", "-c", "1", "-W", "2", n["ip"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    try:
        socket.create_connection((n["ip"], 22), timeout=4).close()
        r["port22"] = True
    except (socket.error, socket.timeout):
        pass
    if not r["port22"]:
        return r
    cmd = PROBE.replace("BASTION", ctx.bastion).replace("FPORT", str(BUNDLE["ports"]["files"])).replace("RPORT", str(BUNDLE["ports"]["registry"]))
    p = subprocess.Popen(ssh_base(st) + ["%s@%s" % (st["ssh_user"], n["ip"]), cmd], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, universal_newlines=True)
    try:
        out, _ = p.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        p.kill()
        return r
    if p.returncode != 0:
        return r
    r["ssh"] = True
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            r[k.lower()] = v
    return r


def cmd_check(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    while True:
        title("3b. [%s] IP·접속 사전 테스트" % name)
        rows, fails, now = [], [], int(time.time())
        for n in st["nodes"]:
            r = probe_node(ctx, st, n)
            issues = []
            if not r["port22"]:
                issues.append("SSH 포트 닫힘" + ("" if r["ping"] else "/ping 실패"))
            elif not r["ssh"]:
                issues.append("SSH 키 인증 실패")
            else:
                if r.get("sudo") != "ok":
                    issues.append("비밀번호 없는 sudo 불가")
                if r.get("py") != "ok":
                    issues.append("python3 없음")
                if c.get("os_key") and r.get("os") and local_key(r["os"]) != c["os_key"]:
                    issues.append("OS %s ≠ 설계 %s" % (r["os"], c["os_key"]))
                try:
                    if abs(int(r.get("time", now)) - now) > 30:
                        issues.append("시간차 %ss" % (int(r["time"]) - now))
                    if int(r.get("disk", 0)) < 20480:
                        issues.append("/ 여유 %sMiB < 20GiB" % r.get("disk"))
                    if int(r.get("mem", 0)) < 3800:
                        issues.append("메모리 %sMiB" % r.get("mem"))
                except ValueError:
                    pass
                if BUNDLE["mode"] == "airgap" and ctx.state.get("steps", {}).get("repo"):
                    if r.get("repo") != "200":
                        issues.append("Bastion 저장소 접근 불가(:%d)" % BUNDLE["ports"]["files"])
                    if r.get("reg") not in ("200", "401"):
                        issues.append("레지스트리 접근 불가(:%d)" % BUNDLE["ports"]["registry"])
            rows.append([n["name"], n["ip"], "✔" if r["ping"] else "✖", "✔" if r["ssh"] else "✖",
                         r.get("os", "-"), "%s/%sM" % (r.get("cpu", "-"), r.get("mem", "-")),
                         (G + "OK" + X) if not issues else (R + "; ".join(issues) + X)])
            if issues:
                fails.append((n, issues, r))
        table(rows, ["노드", "IP", "ping", "SSH", "OS", "CPU/MEM", "결과"])
        if not fails:
            ok("모든 노드 사전 테스트 통과")
            ctx.mark(name, "checked")
            return True
        if any(not r["ssh"] and r["port22"] for _, _, r in fails):
            print("\n  SSH 키가 노드에 등록되지 않았다면 다음 명령으로 등록할 수 있습니다 (노드 비밀번호 입력):")
            for n, _, r in fails:
                if r["port22"] and not r["ssh"]:
                    print("    ssh-copy-id -i %s.pub %s@%s" % (os.path.expanduser(st["ssh_key"]), st["ssh_user"], n["ip"]))
            if yes("지금 ssh-copy-id를 실행할까요?", False):
                for n, _, r in fails:
                    if r["port22"] and not r["ssh"]:
                        subprocess.call(["ssh-copy-id", "-o", "StrictHostKeyChecking=accept-new", "-i",
                                         os.path.expanduser(st["ssh_key"]) + ".pub", "%s@%s" % (st["ssh_user"], n["ip"])])
        print("")
        v = ask("r=다시 테스트, e=설정 수정, s=경고 무시하고 진행, q=중단", "r")
        if v == "e":
            review_settings(ctx, name)
        elif v == "s":
            if any(not r["ssh"] for _, _, r in fails):
                bad("SSH 접속이 안 되는 노드가 있어 진행할 수 없습니다")
                continue
            warn("경고를 무시하고 진행합니다")
            ctx.mark(name, "checked")
            return True
        elif v == "q":
            raise Abort("사용자 중단")


def local_key(os_str):
    i, _, v = os_str.partition("-")
    if i == "ubuntu":
        return "ubuntu-" + v
    if i in ("rocky", "rhel", "almalinux", "centos", "ol"):
        return "el" + v.split(".")[0]
    return os_str


# --------------------------------------------------------------------------- inventory rendering
def render_inventory(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    inv = os.path.join(ctx.work, "clusters", name, "inventory")
    src = bpath(os.path.join("clusters", name, "inventory"))
    if not os.path.isdir(inv):
        shutil.copytree(src, inv)
    # group_vars from bundle, with Bastion address substituted if it changed on site
    old = BUNDLE["bastion"]["host"]
    for root, _, files in os.walk(os.path.join(src, "group_vars")):
        for f in files:
            s = open(os.path.join(root, f)).read()
            if old and ctx.bastion != old:
                s = s.replace(old + ":", ctx.bastion + ":").replace("//" + old, "//" + ctx.bastion)
            dst = os.path.join(inv, os.path.relpath(root, src), f)
            if not os.path.isdir(os.path.dirname(dst)):
                os.makedirs(os.path.dirname(dst))
            open(dst, "w").write(s)
    hosts, cp, wk = {}, [], []
    for n in st["nodes"]:
        h = {"ansible_host": n["ip"], "ip": n["ip"], "access_ip": n["ip"]}
        extra = [r for r in n["roles"] if r in ("infra", "network")]
        if extra:
            h["node_labels"] = dict(("node-role.kubernetes.io/" + r, "") for r in extra)
        hosts[n["name"]] = h
        if "control-plane" in n["roles"]:
            cp.append(n["name"])
        if set(n["roles"]) & {"worker", "infra", "network"}:
            wk.append(n["name"])
    wk = wk or list(cp)
    doc = {"all": {"vars": {"ansible_user": st["ssh_user"], "ansible_become": True},
                   "hosts": hosts,
                   "children": {"kube_control_plane": {"hosts": dict((h, None) for h in cp)},
                                "etcd": {"hosts": dict((h, None) for h in cp)},
                                "kube_node": {"hosts": dict((h, None) for h in wk)},
                                "k8s_cluster": {"children": {"kube_control_plane": None, "kube_node": None}},
                                "calico_rr": {"hosts": {}}}}}
    with open(os.path.join(inv, "hosts.yaml"), "w") as f:
        f.write("# Rendered by playce_installer on %s (JSON is valid YAML)\n" % datetime.datetime.now().isoformat())
        json.dump(doc, f, indent=2)
    return inv


def runner(ctx, name, playbook_args, log_name, extra_mounts=()):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    detect_runtime(ctx)
    s = asset_set(c)
    img = c["runner_image"]
    if BUNDLE["mode"] == "airgap":
        loaded = ctx.state.setdefault("runner_loaded", [])
        if img not in loaded:
            rt(ctx, ["load", "-i", bpath(s["files"]["runner-image"])], capture=True)
            loaded.append(img)
            ctx.save()
    else:
        rt(ctx, ["pull", img])
    inv = render_inventory(ctx, name)
    known = os.path.expanduser("~/.ssh/known_hosts")
    args = [ctx.rt, "run", "--rm", "--network", "host", "--security-opt", "label=disable",
            "-v", inv + ":/inventory", "-v", os.path.expanduser(st["ssh_key"]) + ":/root/.ssh/id_rsa:ro",
            "-e", "ANSIBLE_FORCE_COLOR=1"]
    if os.path.exists(known):
        args += ["-v", known + ":/root/.ssh/known_hosts:ro"]
    else:
        args += ["-e", "ANSIBLE_HOST_KEY_CHECKING=False"]
    for m in extra_mounts:
        args += ["-v", m]
    if sys.stdin.isatty():
        args.append("-t")
    args += [img, "ansible-playbook", "-i", "/inventory/hosts.yaml", "--private-key", "/root/.ssh/id_rsa", "--become"] + playbook_args
    sh(args, log=ctx.logfile(name + "-" + log_name))


# --------------------------------------------------------------------------- 3c. prepare
def cmd_prepare(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    title("3c. [%s] 노드 준비: 저장소·패키지·튜닝" % name)
    repo = next((r for r in BUNDLE["os_repos"] if r["key"] == c.get("os_key")), None)
    if BUNDLE["mode"] == "airgap" and not repo:
        raise Abort("이 클러스터 OS(%s)용 오프라인 OS 저장소가 번들에 없습니다" % c.get("os_key"))
    opts = {
        "playce_mode": BUNDLE["mode"],
        "playce_repo_url": "http://%s:%d/os/%s" % (ctx.bastion, BUNDLE["ports"]["files"], c.get("os_key")) if repo else "",
        "playce_repo_format": repo["format"] if repo else "",
        "playce_packages": repo["packages"] if repo else [],
        "playce_set_hostname": True, "playce_manage_hosts": True, "playce_disable_firewall": True,
        "playce_selinux_permissive": True, "playce_ntp_servers": [],
    }
    print("  기본 작업: OS 저장소를 Bastion으로 전환(기존 설정은 /etc/playce-backup 에 보관), 필수 패키지 설치,")
    print("            swap 해제, 커널 모듈(overlay, br_netfilter, ip_vs…), sysctl·limits 튜닝")
    opts["playce_set_hostname"] = yes("노드 hostname을 인벤토리 이름으로 설정할까요?", True)
    opts["playce_manage_hosts"] = yes("/etc/hosts 에 클러스터 노드를 등록할까요?", True)
    opts["playce_disable_firewall"] = yes("firewalld/ufw를 비활성화할까요? (Kubernetes 포트 차단 방지)", True)
    opts["playce_selinux_permissive"] = yes("SELinux를 permissive로 설정할까요? (RHEL 계열)", True)
    ntp = ask("NTP 서버 (쉼표 구분, 비우면 변경 안 함)", "")
    opts["playce_ntp_servers"] = [x.strip() for x in ntp.split(",") if x.strip()]
    vars_path = os.path.join(ctx.work, "clusters", name, "prepare-vars.json")
    if not os.path.isdir(os.path.dirname(vars_path)):
        os.makedirs(os.path.dirname(vars_path))
    json.dump(opts, open(vars_path, "w"), indent=2)
    runner(ctx, name, ["/playce/prepare.yml", "-e", "@/playce-vars/prepare-vars.json"], "prepare",
           extra_mounts=[bpath("installer/playbooks") + ":/playce:ro", os.path.dirname(vars_path) + ":/playce-vars:ro"])
    ctx.mark(name, "prepared")
    ok("노드 준비 완료")


# --------------------------------------------------------------------------- 3d. deploy
def cmd_deploy(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    title("3d. [%s] Kubernetes 클러스터 설치 (Kubespray %s)" % (name, c["engine_release"]))
    if not st["steps"].get("checked"):
        warn("사전 테스트를 먼저 실행하는 것을 권장합니다")
    if not st["steps"].get("prepared"):
        warn("노드 준비 단계가 완료되지 않았습니다")
    table([[n["name"], n["ip"], ",".join(n["roles"])] for n in st["nodes"]], ["노드", "IP", "역할"])
    confirm_word(name, "위 노드에 Kubernetes를 설치합니다 (컨테이너 런타임·kubelet·etcd 설치, 커널/네트워크 설정 변경).")
    t0 = time.time()
    runner(ctx, name, ["cluster.yml"], "deploy")
    ctx.mark(name, "deployed", datetime.datetime.now().isoformat())
    ok("설치 완료 (%d분)" % ((time.time() - t0) // 60))
    cmd_kubeconfig(ctx, name)


# --------------------------------------------------------------------------- 3e. kubeconfig
def kube_json(path):
    out = sh(["kubectl", "--kubeconfig", path, "config", "view", "--raw", "-o", "json"], capture=True)
    return json.loads(out)


def cmd_kubeconfig(ctx, name):
    title("3e. [%s] kubeconfig 병합 (context = %s)" % (name, name))
    src = os.path.join(ctx.work, "clusters", name, "inventory", "artifacts", "admin.conf")
    if not os.path.exists(src):
        raise Abort("admin.conf가 없습니다: " + src + " (설치가 완료되었는지 확인)")
    if not shutil.which("kubectl"):
        install_kubectl(ctx)
    k = kube_json(src)
    cl, us, cx = k["clusters"][0], k["users"][0], k["contexts"][0]
    cl["name"], us["name"] = name, name + "-admin"
    cx["name"] = name
    cx["context"]["cluster"], cx["context"]["user"] = name, name + "-admin"
    targets = [os.path.expanduser("~")]
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != "root":
        home = os.path.expanduser("~" + sudo_user)
        if os.path.isdir(home) and yes("%s 사용자의 ~/.kube/config 에도 등록할까요?" % sudo_user, True):
            targets.append(home)
    for home in targets:
        kdir = os.path.join(home, ".kube")
        kcfg = os.path.join(kdir, "config")
        if not os.path.isdir(kdir):
            os.makedirs(kdir, 0o700)
        if os.path.exists(kcfg):
            shutil.copy(kcfg, kcfg + ".bak-" + datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
            cur = kube_json(kcfg)
        else:
            cur = {"apiVersion": "v1", "kind": "Config", "clusters": [], "users": [], "contexts": [], "preferences": {}}
        for key, item in (("clusters", cl), ("users", us), ("contexts", cx)):
            cur[key] = [x for x in (cur.get(key) or []) if x["name"] != item["name"]] + [item]
        if not cur.get("current-context"):
            cur["current-context"] = name
        fd, tmp = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(cur, f)
        yaml = sh(["kubectl", "--kubeconfig", tmp, "config", "view", "--raw", "--flatten"], capture=True)
        os.unlink(tmp)
        with open(kcfg + ".new", "w") as f:
            f.write(yaml)
        os.chmod(kcfg + ".new", 0o600)
        os.replace(kcfg + ".new", kcfg)
        if home != os.path.expanduser("~") and sudo_user:
            sh(["chown", "-R", "%s:" % sudo_user, kdir], capture=True, check=False)
        ok("context '%s' 등록: %s" % (name, kcfg))
    ctx.mark(name, "kubeconfig")
    out = sh(["kubectl", "--context", name, "get", "nodes", "-o", "wide"], capture=True, check=False)
    print(out)
    print("  클러스터 전환:  kubectl config use-context %s" % name)
    print("  목록 확인:      kubectl config get-contexts")


def cmd_contexts(ctx):
    title("kubectl context")
    sh(["kubectl", "config", "get-contexts"], check=False)


def cmd_status(ctx):
    title("상태 (번들 %s)" % BUNDLE["bundle_id"])
    print("  작업 디렉터리: " + ctx.work)
    print("  Bastion: %s · 저장소 구성 %s" % (ctx.bastion, "완료" if ctx.state.get("steps", {}).get("repo") else "미완료"))
    rows = []
    for c in BUNDLE["clusters"]:
        st = ctx.state["clusters"][c["name"]]["steps"]
        rows.append([c["name"], c["engine_release"], c.get("kube_version") or "-", len(c["nodes"]),
                     "✔" if st.get("checked") else "-", "✔" if st.get("prepared") else "-",
                     "✔" if st.get("deployed") else "-", "✔" if st.get("kubeconfig") else "-"])
    table(rows, ["클러스터", "Kubespray", "K8s", "노드", "테스트", "준비", "설치", "kubeconfig"])
    try:
        detect_runtime(ctx, bootstrap=False)
        sh([ctx.rt, "ps", "--filter", "name=playce-", "--format", "{{.Names}}\t{{.Status}}\t{{.Ports}}"], check=False, quiet=True)
    except Abort:
        pass


def cmd_reset(ctx, name):
    confirm_word("reset-" + name, "주의: %s 클러스터를 모든 노드에서 삭제합니다 (Kubespray reset.yml). 되돌릴 수 없습니다." % name)
    runner(ctx, name, ["-e", "reset_confirmation=yes", "reset.yml"], "reset")
    for s in ("deployed", "kubeconfig"):
        ctx.state["clusters"][name]["steps"].pop(s, None)
    ctx.save()


# --------------------------------------------------------------------------- wizard
def wizard(ctx, cluster_arg):
    title("Playce Kube Installer · 번들 %s" % BUNDLE["bundle_id"])
    print("  설치 방식: %s · Bastion: %s · 클러스터: %s"
          % (BUNDLE["mode"], ctx.bastion, ", ".join(c["name"] for c in BUNDLE["clusters"])))
    print("  순서: 번들 검증 → Bastion 저장소·레지스트리 → (클러스터별) 설정 확인 → 접속 테스트 → 노드 준비 → 설치 → kubeconfig")
    if not ctx.state.get("steps", {}).get("verified") or yes("번들 검증을 다시 할까요?", False):
        cmd_verify(ctx)
    if BUNDLE["mode"] == "airgap":
        if not ctx.state.get("steps", {}).get("repo") or yes("Bastion 저장소·레지스트리를 다시 구성할까요?", False):
            cmd_repo(ctx)
    for name in choose_clusters(ctx, cluster_arg):
        st = ctx.state["clusters"][name]["steps"]
        if st.get("deployed") and not yes("[%s]는 이미 설치되었습니다. 다시 진행할까요?" % name, False):
            continue
        review_settings(ctx, name)
        cmd_check(ctx, name)
        if not st.get("prepared") or yes("[%s] 노드 준비를 다시 실행할까요?" % name, False):
            cmd_prepare(ctx, name)
        cmd_deploy(ctx, name)
    title("완료")
    cmd_status(ctx)
    cmd_contexts(ctx)


def main():
    global ASSUME_YES
    ap = argparse.ArgumentParser(description="Playce Kube air-gap installer (run on the Bastion as root)")
    ap.add_argument("command", nargs="?", default="wizard",
                    choices=["wizard", "verify", "repo", "check", "prepare", "deploy", "kubeconfig", "status", "contexts", "reset"])
    ap.add_argument("cluster", nargs="?", help="cluster name (or 'all')")
    ap.add_argument("--work-dir", default=os.environ.get("WORK_DIR") or os.path.join(BUNDLE["work_dir_default"], BUNDLE["bundle_id"]))
    ap.add_argument("--yes", action="store_true", help="accept defaults (non-interactive); destructive confirmations still apply defaults")
    a = ap.parse_args()
    ASSUME_YES = a.yes
    if os.geteuid() != 0 and a.command not in ("verify", "status"):
        print(R + "root 권한이 필요합니다: sudo ./install.sh " + " ".join(sys.argv[1:]) + X)
        return 1
    ctx = Ctx(a.work_dir)
    try:
        if a.command == "wizard":
            wizard(ctx, a.cluster)
        elif a.command == "verify":
            cmd_verify(ctx)
        elif a.command == "repo":
            cmd_repo(ctx)
        elif a.command in ("check", "prepare", "deploy", "kubeconfig", "reset"):
            for name in choose_clusters(ctx, a.cluster):
                if a.command == "check":
                    review_settings(ctx, name)
                    cmd_check(ctx, name)
                else:
                    globals()["cmd_" + a.command](ctx, name)
        elif a.command == "status":
            cmd_status(ctx)
        elif a.command == "contexts":
            cmd_contexts(ctx)
    except Abort as e:
        print("\n" + R + "중단: " + str(e) + X)
        return 2
    except RuntimeError as e:
        print("\n" + R + "실패: " + str(e) + X)
        print("  원인을 해결한 뒤 같은 명령을 다시 실행하면 이어서 진행합니다 (상태: %s)" % ctx.state_path)
        return 3
    except KeyboardInterrupt:
        print("\n중단됨")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
