import argparse
import json
import selectors
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from release.closeout import serve_workshop


def request(base, method, path, body=None, *, status=200, discard_reply=False, **query):
    url = base + path + ("?" + urlencode(query) if query else "")
    data = None if body is None else json.dumps(body).encode("utf-8")
    outgoing = Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        reply = urlopen(outgoing, timeout=5)
    except HTTPError as error:
        reply = error
    with reply:
        if reply.getcode() != status:
            raise AssertionError((method, path, status, reply.getcode(), reply.read()))
        if discard_reply:
            return None
        return json.load(reply)


def serve(database, port):
    with serve_workshop(database, port) as server:
        original = server.RequestHandlerClass

        class Handler(original):
            def do_GET(self):
                if self.path == "/ready":
                    self._send_json(200, {"ready": True})
                else:
                    super().do_GET()

        server.RequestHandlerClass = Handler
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return


@contextmanager
def running(database):
    argv = [sys.executable, "-B", str(Path(__file__).resolve()), "serve",
            "--port", "0", "--database", str(database)]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, encoding="utf-8") as child:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(child.stdout, selectors.EVENT_READ)
                if not ready.select(8):
                    raise TimeoutError("Workshop did not report a listening address")
                base = child.stdout.readline().strip()
            if not base.startswith("http://127.0.0.1:"):
                raise RuntimeError(f"Workshop did not start: {base!r}")
            if request(base, "GET", "/ready") != {"ready": True}:
                raise RuntimeError("Workshop readiness response is incorrect")
            yield base
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=4)


def publish(base, name, start, samples):
    draft = request(base, "POST", "/drafts", {"name": name, "start": start, "samples": samples})
    return request(base, "POST", "/programs", {"draft_id": draft["id"], "revision": draft["revision"],
                                              "start": start, "stop": start + len(samples)})


def legacy_contrast(main, station):
    request(station, "POST", "/stations", {"shift": "现场台", "position": "耳机"})
    request(main, "GET", "/closeout", status=404, shift="现场台")
    station_id = request(main, "POST", "/stations", {"shift": "试听班", "position": "话筒"})["id"]
    old = publish(main, "初始底声", 5, [2, 2, 2])["id"]
    later = publish(main, "随后底声", 5, [6, 6, 6])["id"]
    silent = publish(main, "静音底声", 5, [0, 0, 0])["id"]

    def send(program_id, start):
        return request(main, "POST", "/runs", {"station_id": station_id, "program_id": program_id,
                                              "start": start, "stop": 8, "effective_offset": 0})["run"]["id"]

    def capture(run_id, sample_start, samples):
        return request(main, "POST", "/takes", {"run_id": run_id, "start": 5, "stop": 8,
                                               "sample_start": sample_start, "samples": samples})["take"]["id"]

    first_run = send(old, 5)
    new_run = send(later, 6)
    split = capture(first_run, 5, [3])
    wrong = request(main, "PATCH", "/takes", {"take_id": split, "run_id": new_run,
                                              "start": 6, "samples": [8, 9]}, status=409)
    gap = request(main, "POST", "/seals", {"take_id": split}, status=409)
    original_run = send(old, 5)
    whole = capture(original_run, 6, [8, 9])
    request(main, "PATCH", "/takes", {"take_id": whole, "run_id": original_run, "start": 5, "samples": [3]})
    seal = request(main, "POST", "/seals", {"take_id": whole})
    retirement = request(main, "POST", "/retirements", {"take_id": whole})
    preview = request(main, "POST", "/auditions", {"seal_id": seal["id"], "program_id": silent,
                                                   "start": 5, "stop": 8})
    issued = request(main, "POST", "/films", {"request_id": "旧流程对照", "audition_id": preview["id"]})
    actual = {"wrong_run": wrong["error"]["code"], "gap": gap["error"]["missing"],
              "readback": seal["actual"], "film": issued["film"]["samples"], "retired": retirement["retired"]}
    expected = {"wrong_run": "run_mismatch", "gap": [6, 7],
                "readback": [2, 2, 2], "film": [1, 6, 7], "retired": True}
    if actual != expected:
        raise AssertionError((expected, actual))
    return actual, seal, issued


def baseline():
    with TemporaryDirectory(prefix="workshop-monitor-") as directory:
        main_db, station_db = (Path(directory) / name for name in ("main.sqlite", "station.sqlite"))
        with running(station_db) as station:
            with running(main_db) as main:
                actual, seal, issued = legacy_contrast(main, station)
            request(station, "GET", "/closeout", shift="现场台")
            with running(main_db) as main:
                if request(main, "GET", "/seals", seal_id=seal["id"]) != seal:
                    raise AssertionError("Sealed readback changed after restart")
                if request(main, "GET", "/films", film_id=issued["film"]["id"]) != issued:
                    raise AssertionError("Original delivery changed after restart")
    print(json.dumps({"case": "legacy-monitor-binding", "actual": actual}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description="Workshop HTTP fixture")
    commands = parser.add_subparsers(dest="command", required=True)
    launcher = commands.add_parser("serve")
    launcher.add_argument("--database", type=Path, default=Path("workshop.sqlite"))
    launcher.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    launcher.add_argument("--port", type=int, default=0)
    commands.add_parser("baseline")
    args = parser.parse_args()
    if args.command == "baseline":
        baseline()
    else:
        serve(args.database, args.port)


if __name__ == "__main__":
    main()
