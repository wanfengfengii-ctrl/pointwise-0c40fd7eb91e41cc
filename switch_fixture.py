import argparse
import json
import os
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
from switch.policy import set_cli_policy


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


def serve(database, port, policy=None):
    if policy:
        set_cli_policy(policy)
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
def running(database, policy=None):
    argv = [sys.executable, "-B", str(Path(__file__).resolve()), "serve",
            "--port", "0", "--database", str(database)]
    if policy:
        argv += ["--policy", policy]
    env = os.environ.copy()
    if policy:
        env["POINTWISE_MONITOR_POLICY"] = policy
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, encoding="utf-8", env=env) as child:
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


def run_canonical_scenario(policy, directory=None):
    """Drive the TAKE_MONITOR.md [5,8) scenario over two independent services.

    Covers both fixed policies, out-of-order meter/send evidence, the 202
    pending/evidence responses, 409 binding/parameter conflicts, sealing with
    segmented provenance, retirement, silent-bed audition to [1,2,3], film
    signing and main-desk restart readback.  Raises AssertionError on any
    contract mismatch.  Returns the observed fact dictionary.
    """
    temp_dir = None
    if directory is None:
        temp_dir = TemporaryDirectory(prefix="switch-scenario-")
        directory = Path(temp_dir.name)
    else:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
    main_db = directory / "main.sqlite"
    station_db = directory / "station.sqlite"
    facts = {"policy": policy}

    with running(station_db, policy=policy) as station:
        with running(main_db, policy=policy) as main:
            old = publish(main, "原底", 5, [2, 2, 2])
            new = publish(main, "新底", 5, [6, 6, 6])
            silent = publish(main, "静底", 5, [0, 0, 0])
            station_row = request(main, "POST", "/stations",
                                  {"shift": "配音工坊", "position": "单话筒"})
            opened = request(main, "POST", "/switch-takes", {
                "request_id": "open-1", "station_id": station_row["id"],
                "program_id": old["id"], "start": 5, "stop": 8,
                "effective_offset": 0})
            take_id = opened["take_id"]
            facts["take_id"] = take_id
            if set(opened) != {"take_id", "documents"}:
                raise AssertionError(("switch-takes shape", opened))
            request(station, "POST", "/monitor-exchange",
                    {"take_id": take_id, "document": opened["documents"][0]})

            request(station, "POST", "/monitor-sends",
                    {"take_id": 999999, "send_id": "ghost", "start": 5, "stop": 6},
                    status=404)

            sent_5 = request(station, "POST", "/monitor-sends",
                              {"take_id": take_id, "send_id": "send-5",
                               "start": 5, "stop": 6})
            receipt_5 = sent_5["receipt"]
            expected_5 = {"take_id": take_id, "send_id": "send-5",
                          "program_id": old["id"], "start": 5, "stop": 6,
                          "samples": [2], "sequence": 1}
            if receipt_5 != expected_5:
                raise AssertionError(("receipt-5", expected_5, receipt_5))
            replayed_5 = request(station, "POST", "/monitor-sends",
                                 {"take_id": take_id, "send_id": "send-5",
                                  "start": 5, "stop": 6})
            if replayed_5["receipt"] != receipt_5:
                raise AssertionError("Re-claimed send-5 receipt changed")
            request(station, "POST", "/monitor-sends",
                    {"take_id": take_id, "send_id": "send-5", "start": 5, "stop": 7},
                    status=409)
            request(main, "POST", "/monitor-exchange",
                    {"take_id": take_id, "document": sent_5["documents"][0]})

            switch = request(main, "POST", "/monitor-switches", {
                "request_id": "sw-1", "take_id": take_id,
                "program_id": new["id"], "effective_offset": 0, "earliest": 6})
            if switch["policy"] != policy:
                raise AssertionError(("policy publish", policy, switch["policy"]))
            if switch["status"] != "pending" or switch["cut"] is not None:
                raise AssertionError(("initial switch state", switch))
            if switch["missing"] != [6, 7] or [s["send_id"] for s in switch["sends"]] != ["send-5"]:
                raise AssertionError(("initial query progress", switch["missing"], switch["sends"]))
            if len(switch["documents"]) != 1:
                raise AssertionError("switch query must carry the intent original")
            if request(main, "GET", "/monitor-switches", request_id="sw-1") != switch:
                raise AssertionError("GET switch query differs from registration response")
            request(main, "POST", "/monitor-switches",
                    {"request_id": "sw-1", "take_id": take_id, "program_id": new["id"],
                     "effective_offset": 1, "earliest": 6}, status=409)
            request(main, "GET", "/monitor-switches", status=404, request_id="unknown-sw")

            decision_document = None
            if policy == "main":
                pending_decision = request(
                    main, "POST", "/monitor-decisions",
                    {"request_id": "dec-1", "take_id": take_id, "approve": True},
                    status=202)
                if pending_decision["error"]["code"] != "switch_pending":
                    raise AssertionError(("decision before hold", pending_decision))

            ingested = request(station, "POST", "/monitor-exchange",
                               {"take_id": take_id, "document": switch["documents"][0]})
            facts["intent_ingest"] = {k: ingested.get(k)
                                      for k in ("status", "cut", "hold")}
            if policy == "station":
                if ingested["status"] != "approved" or ingested["cut"] != 6:
                    raise AssertionError(("station fixing", ingested))
                cut_document = ingested["documents"][0]
                if cut_document["kind"] != "cut":
                    raise AssertionError(("cut document", cut_document))
                cut_reply = request(main, "POST", "/monitor-exchange",
                                    {"take_id": take_id, "document": cut_document})
                if cut_reply["ingested"] != "cut":
                    raise AssertionError(cut_reply)
                after_cut = request(main, "GET", "/monitor-switches", request_id="sw-1")
                if after_cut["status"] != "approved" or after_cut["cut"] != 6:
                    raise AssertionError(("main after cut relay", after_cut))
            else:
                if ingested["status"] != "pending" or ingested["hold"] != 6:
                    raise AssertionError(("main hold", ingested))
                hold_document = ingested["documents"][0]
                if hold_document["kind"] != "hold":
                    raise AssertionError(("hold document", hold_document))
                blocked = request(station, "POST", "/monitor-sends",
                                  {"take_id": take_id, "send_id": "send-held",
                                   "start": 6, "stop": 8}, status=202)
                if blocked["error"]["code"] != "switch_pending":
                    raise AssertionError(("send into hold", blocked))
                request(main, "POST", "/monitor-exchange",
                        {"take_id": take_id, "document": hold_document})
                held_query = request(main, "GET", "/monitor-switches", request_id="sw-1")
                if held_query["status"] != "pending" or held_query["cut"] is not None:
                    raise AssertionError(("main while pending", held_query))
                decision = request(main, "POST", "/monitor-decisions",
                                   {"request_id": "dec-1", "take_id": take_id,
                                    "approve": True})
                if decision["status"] != "approved" or decision["cut"] != 6:
                    raise AssertionError(("decision", decision))
                decision_document = decision["documents"][0]
                if request(main, "POST", "/monitor-decisions",
                           {"request_id": "dec-1", "take_id": take_id,
                            "approve": True}) != decision:
                    raise AssertionError("Decision replay changed")
                request(main, "POST", "/monitor-decisions",
                        {"request_id": "dec-1", "take_id": take_id, "approve": False},
                        status=409)
                decision_reply = request(station, "POST", "/monitor-exchange",
                                         {"take_id": take_id, "document": decision_document})
                if decision_reply["ingested"] != "decision" or decision_reply["status"] != "approved":
                    raise AssertionError(decision_reply)

            # Back header [8,9] arrives before the back send original is relayed.
            back_meter = request(main, "POST", "/switch-meter",
                                 {"take_id": take_id, "send_id": "send-67",
                                  "start": 6, "samples": [8, 9]})
            coverage = back_meter["coverage"]
            if coverage["missing_meter"] != [5]:
                raise AssertionError(("back meter missing_meter", coverage))
            if coverage["missing_sends"] != [
                    {"position": 6, "send_id": "send-67"},
                    {"position": 7, "send_id": "send-67"}]:
                raise AssertionError(("back meter missing_sends", coverage))

            pending_seal = request(main, "POST", "/seals", {"take_id": take_id}, status=202)
            if pending_seal["error"]["code"] != "evidence_pending":
                raise AssertionError(("pending seal", pending_seal))
            if pending_seal["error"]["missing_meter"] != [5]:
                raise AssertionError(("pending seal missing_meter", pending_seal))
            if len(pending_seal["error"]["missing_sends"]) != 2:
                raise AssertionError(("pending seal missing_sends", pending_seal))

            sent_67 = request(station, "POST", "/monitor-sends",
                               {"take_id": take_id, "send_id": "send-67",
                                "start": 6, "stop": 8})
            receipt_67 = sent_67["receipt"]
            expected_67 = {"take_id": take_id, "send_id": "send-67",
                           "program_id": new["id"], "start": 6, "stop": 8,
                           "samples": [6, 6], "sequence": 2}
            if receipt_67 != expected_67:
                raise AssertionError(("receipt-67", expected_67, receipt_67))
            request(main, "POST", "/monitor-exchange",
                    {"take_id": take_id, "document": sent_67["documents"][0]})

            front_meter = request(main, "POST", "/switch-meter",
                                   {"take_id": take_id, "send_id": "send-5",
                                    "start": 5, "samples": [3]})
            if front_meter["coverage"]["missing_meter"] != [] or \
                    front_meter["coverage"]["missing_sends"] != []:
                raise AssertionError(("front meter coverage", front_meter["coverage"]))
            request(main, "POST", "/switch-meter",
                    {"take_id": take_id, "send_id": "send-5", "start": 5, "samples": [3]})
            conflict_value = request(main, "POST", "/switch-meter",
                                      {"take_id": take_id, "send_id": "send-5",
                                       "start": 5, "samples": [4]}, status=409)
            if conflict_value["error"]["code"] != "sample_conflict" or \
                    conflict_value["error"].get("position") != 5:
                raise AssertionError(("meter value conflict", conflict_value))
            conflict_binding = request(main, "POST", "/switch-meter",
                                        {"take_id": take_id, "send_id": "other-attempt",
                                         "start": 6, "samples": [8]}, status=409)
            if conflict_binding["error"]["code"] != "meter_send_conflict":
                raise AssertionError(("meter binding conflict", conflict_binding))
            current_coverage = request(main, "GET", "/takes", take_id=take_id)["coverage"]
            if current_coverage["missing_meter"] != [] or current_coverage["missing_sends"] != []:
                raise AssertionError(("coverage after conflicts", current_coverage))

            seal = request(main, "POST", "/seals", {"take_id": take_id})
            if seal["meter"] != [3, 8, 9]:
                raise AssertionError(("seal meter", seal["meter"]))
            if seal["actual"] != [2, 6, 6]:
                raise AssertionError(("seal actual", seal["actual"]))
            provenance = seal["provenance"]
            if provenance.get("kind") != "switch" or provenance.get("policy") != policy \
                    or provenance.get("cut") != 6:
                raise AssertionError(("seal provenance header", provenance))
            segment_facts = [
                (segment["send_id"], segment["program_id"], segment["start"],
                 segment["stop"], segment["samples"])
                for segment in provenance["segments"]
            ]
            expected_segments = [
                ("send-5", old["id"], 5, 6, [2]),
                ("send-67", new["id"], 6, 8, [6, 6]),
            ]
            if segment_facts != expected_segments:
                raise AssertionError(("seal segments", expected_segments, segment_facts))
            facts["seal"] = {"id": seal["id"], "meter": seal["meter"],
                             "actual": seal["actual"], "segments": provenance["segments"]}
            if request(main, "POST", "/seals", {"take_id": take_id}) != seal:
                raise AssertionError("Seal retry did not return the original seal")
            if request(main, "GET", "/seals", seal_id=seal["id"]) != seal:
                raise AssertionError("GET seal differs from POST seal")

            retired = request(main, "POST", "/retirements", {"take_id": take_id})
            if retired["retired"] is not True:
                raise AssertionError(("retirement", retired))
            if request(main, "POST", "/retirements", {"take_id": take_id}) != retired:
                raise AssertionError("Retirement retry changed")
            after_retire = request(main, "GET", "/monitor-switches", request_id="sw-1")
            if [s["send_id"] for s in after_retire["sends"]] != ["send-5", "send-67"]:
                raise AssertionError("Send originals must remain readable after retirement")

            audition = request(main, "POST", "/auditions", {
                "seal_id": seal["id"], "program_id": silent["id"],
                "start": 5, "stop": 8})
            if audition["samples"] != [1, 2, 3]:
                raise AssertionError(("correct film mix", audition["samples"]))
            film = request(main, "POST", "/films", {
                "request_id": "film-switch-1", "audition_id": audition["id"]})
            if film["film"]["samples"] != [1, 2, 3]:
                raise AssertionError(("film", film["film"]["samples"]))
            if request(main, "POST", "/films",
                       {"request_id": "film-switch-1", "audition_id": audition["id"]}) != film:
                raise AssertionError("Film request replay changed")
            if request(main, "GET", "/films", film_id=film["film"]["id"]) != film:
                raise AssertionError("Collected film differs")
            ledger = request(main, "GET", "/closeout", shift="配音工坊")
            if [entry["request_id"] for entry in ledger["entries"]] != ["film-switch-1"]:
                raise AssertionError(("ledger", ledger))
            facts["film"] = film["film"]["samples"]
            facts["film_id"] = film["film"]["id"]
            facts["station_id"] = station_row["id"]

        # Restart the main desk against the same database and read everything back.
        with running(main_db, policy=policy) as main_reopened:
            if request(main_reopened, "GET", "/seals", seal_id=facts["seal"]["id"])["meter"] != [3, 8, 9]:
                raise AssertionError("Seal did not survive main restart")
            collected = request(main_reopened, "GET", "/films", film_id=facts["film_id"])
            if collected["film"]["samples"] != [1, 2, 3]:
                raise AssertionError("Film did not survive main restart")
            reopened_switch = request(main_reopened, "GET", "/monitor-switches", request_id="sw-1")
            if reopened_switch["status"] != "approved":
                raise AssertionError(("Switch state after restart", reopened_switch["status"]))
            if [s["send_id"] for s in reopened_switch["sends"]] != ["send-5", "send-67"]:
                raise AssertionError("Sends did not survive main restart")
            replayed_open = request(main_reopened, "POST", "/switch-takes", {
                "request_id": "open-1", "station_id": facts["station_id"],
                "program_id": old["id"], "start": 5, "stop": 8,
                "effective_offset": 0})
            if replayed_open["take_id"] != take_id:
                raise AssertionError("Open original did not re-claim the same take")

    facts["result"] = "PASS"
    return facts


def main():
    parser = argparse.ArgumentParser(description="Workshop HTTP fixture")
    commands = parser.add_subparsers(dest="command", required=True)
    launcher = commands.add_parser("serve")
    launcher.add_argument("--database", type=Path, default=Path("workshop.sqlite"))
    launcher.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    launcher.add_argument("--port", type=int, default=0)
    launcher.add_argument("--policy", choices=("station", "main"), default=None)
    commands.add_parser("baseline")
    switch_demo = commands.add_parser("switch-demo")
    switch_demo.add_argument("--policy", choices=("station", "main", "both"), default="both")
    switch_demo.add_argument("--directory", type=Path, default=None)
    args = parser.parse_args()
    if args.command == "baseline":
        baseline()
    elif args.command == "switch-demo":
        policies = ("station", "main") if args.policy == "both" else (args.policy,)
        results = []
        for policy in policies:
            directory = args.directory / policy if args.directory is not None else None
            results.append(run_canonical_scenario(policy, directory))
        print(json.dumps({"case": "switch-monitor-demo", "results": results},
                         ensure_ascii=False))
    else:
        serve(args.database, args.port, policy=args.policy)


if __name__ == "__main__":
    main()
