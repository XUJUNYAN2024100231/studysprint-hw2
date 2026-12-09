"""Run a blue-green redeployment with the two original HW3 Docker Hub images."""

from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread
import time
from urllib.request import ProxyHandler, build_opener
from zoneinfo import ZoneInfo

BLUE = "69a0cbac8b0aa53611ccd1d33b452abc4662a684"
GREEN = "63c8986ebc4e885e43f4764845adf13e28e365a5"
BLUE_IMAGE = "docker.io/xjyyy/studysprint@sha256:d9a000c8550a942cc81112c760f69941ce4b4abb9d3fdded724e359a8bcaf05b"
GREEN_IMAGE = "docker.io/xjyyy/studysprint@sha256:f02c7b956a800832c5ece51c03266aa7fe912062d5d66ba22a956af1fadf9e9f"
ENTRY = "http://127.0.0.1:18080/api/health"
CONFIG = Path("evidence-nginx").resolve()
OUTPUT = Path("hw3-evidence")
NETWORK = "study-hw3-evidence"
PROXY = "study-hw3-edge"
SECONDS_BETWEEN_REQUESTS = 0.1


def docker(*args, **kwargs):
    return subprocess.run(
        ["docker", *args], check=True, text=True, timeout=180, **kwargs,
    )


def endpoint(opener, url):
    with opener.open(url, timeout=2) as response:
        result = json.load(response)
        if response.status != 200 or result["status"] != "ok" or result["service"] != "StudySprint":
            raise ValueError("Unhealthy response")
        revision = result["revision_full"]
        if revision not in (BLUE, GREEN):
            raise ValueError("Unexpected revision")
        return revision


def wait_revision(url, expected):
    opener = build_opener(ProxyHandler({}))
    end = time.monotonic() + 25
    while time.monotonic() < end:
        try:
            if endpoint(opener, url) == expected:
                return
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.1)
    raise RuntimeError(f"Expected {expected[:12]} at {url}")


def backend(name, image, port):
    docker("run", "-d", "--name", name, "--network", NETWORK,
           "-p", f"127.0.0.1:{port}:8000", image)


def route_to(name):
    temporary = CONFIG / "next.conf.tmp"
    temporary.write_text(
        f"upstream study {{ server {name}:8000; }}\n"
        "server {\n"
        "  listen 8080;\n"
        "  location / {\n"
        "    proxy_pass http://study;\n"
        "    proxy_next_upstream off;\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    temporary.replace(CONFIG / "study.conf")


def worker_pids():
    process = docker("top", PROXY, "-eo", "pid,args", capture_output=True)
    return {line.split(maxsplit=1)[0] for line in process.stdout.splitlines()
            if "nginx: worker process" in line}


def stamp():
    return datetime.now(ZoneInfo("Asia/Seoul")).isoformat(timespec="milliseconds")


def main():
    OUTPUT.mkdir(exist_ok=True)
    CONFIG.mkdir(exist_ok=True)
    samples = []
    events = []
    lock = Lock()
    stop = Event()
    clients = []

    def record(stage):
        event = {"stage": stage, "at": stamp()}
        events.append(event)
        print(f"{event['at']} {stage}", flush=True)

    def observe(client):
        opener = build_opener(ProxyHandler({}))
        while not stop.is_set():
            sample = {"at": stamp(), "client": client, "started": time.monotonic()}
            try:
                sample.update(status=200, revision=endpoint(opener, ENTRY))
            except (OSError, ValueError, KeyError) as error:
                sample.update(error=type(error).__name__)
            with lock:
                samples.append(sample)
            stop.wait(SECONDS_BETWEEN_REQUESTS)

    docker("network", "create", NETWORK)
    try:
        docker("pull", BLUE_IMAGE)
        docker("pull", GREEN_IMAGE)
        backend("study-blue", BLUE_IMAGE, 18081)
        wait_revision("http://127.0.0.1:18081/api/health", BLUE)
        route_to("study-blue")
        docker("run", "-d", "--name", PROXY, "--network", NETWORK,
               "-p", "127.0.0.1:18080:8080",
               "--mount", f"type=bind,source={CONFIG},target=/etc/nginx/conf.d,readonly",
               "nginx:1.28-alpine")
        wait_revision(ENTRY, BLUE)
        record("Blue serves the shared endpoint")
        for n in range(4):
            client = Thread(target=observe, args=(n,))
            client.start()
            clients.append(client)
        time.sleep(4)

        record("Starting green while blue serves traffic")
        backend("study-green", GREEN_IMAGE, 18082)
        wait_revision("http://127.0.0.1:18082/api/health", GREEN)
        record("Green health and full revision verified")
        old_workers = worker_pids()
        if not old_workers:
            raise RuntimeError("Could not identify the old Nginx workers")
        route_to("study-green")
        docker("exec", PROXY, "nginx", "-t")
        record("Reloading Nginx with healthy green upstream")
        docker("exec", PROXY, "nginx", "-s", "reload")
        wait_revision(ENTRY, GREEN)
        record("Green serves the same endpoint")
        deadline = time.monotonic() + 20
        while old_workers & worker_pids():
            if time.monotonic() >= deadline:
                raise RuntimeError("Old proxy workers did not drain")
            time.sleep(0.2)
        docker("stop", "study-blue")
        record("Old workers drained and blue stopped")
        time.sleep(4)
        record("Observation finished")
    finally:
        stop.set()
        for client in clients:
            client.join()
        for name in (PROXY, "study-blue", "study-green"):
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        subprocess.run(["docker", "network", "rm", NETWORK], capture_output=True, check=False)
        (OUTPUT / "requests.json").write_text(
            json.dumps({"endpoint": ENTRY, "events": events, "samples": samples}, indent=2),
            encoding="utf-8",
        )

    counts = Counter(sample.get("revision") for sample in samples)
    failed = sum("error" in sample for sample in samples)
    assert counts[BLUE] >= 100 and counts[GREEN] >= 100 and failed == 0, (counts, failed)
    for n in range(4):
        revisions = [sample["revision"] for sample in samples if sample["client"] == n]
        assert BLUE in revisions and GREEN in revisions
    summary = [
        "## StudySprint HW3 무중단 재배포 검증",
        "",
        f"동일한 접속 주소 `{ENTRY}`에 4개 클라이언트가 각각 100ms 간격으로 요청했습니다.",
        "",
        "| 기존 Docker 버전 | 새 Docker 버전 | 총 요청 | 성공 | 실패 |",
        "| --- | --- | ---: | ---: | ---: |",
        f"| 1.2.2 (`{BLUE[:12]}`) | 1.2.3 (`{GREEN[:12]}`) | {len(samples)} | {counts[BLUE] + counts[GREEN]} | **{failed}** |",
        "",
        f"기존 버전 HTTP 200 **{counts[BLUE]}건**, 새 버전 HTTP 200 **{counts[GREEN]}건**. "
        "총 요청은 고정 주소로 보낸 관측 요청만 집계합니다.",
        "",
        "| 시간 (KST) | 배포 단계 |",
        "| --- | --- |",
        *[f"| {e['at']} | {e['stage']} |" for e in events],
        "",
        "GitHub-hosted runner의 독립 Docker 환경에서 원본 HW3 두 이미지로 추가 검증했습니다.",
    ]
    content = "\n".join(summary) + "\n"
    (OUTPUT / "summary.md").write_text(content, encoding="utf-8")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
        output.write(content)
    print(content, flush=True)


if __name__ == "__main__":
    main()
