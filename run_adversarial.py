#!/usr/bin/env python3
"""Adversarial mock simulations for hotel_manager.py.

Runs the manager against mock_hotel.py in three scenarios and checks
the outcomes in the manager log — no API key, no real practice day.

  default : the scripted day (assign, clean, repair, notice move, refund)
  flaky   : first /reply and first /repair return HTTP 500 — the
            message and the repair must still complete, from the
            persistent queues, not be lost
  wifi    : "What is the Wi-Fi password?" must be answered as a
            question with no repair; "The Wi-Fi is not working"
            must be a fault with a repair

Usage:  python3 run_adversarial.py
Exit code 0 only if every scenario passes.
"""
import os
import re
import subprocess
import sys
import time
import json
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def run_scenario(name, env_extra, checks):
    port = {"default": 8001, "flaky": 8002, "wifi": 8003}[name]
    env = dict(os.environ)
    env.update(env_extra)
    env["MOCK_PORT"] = str(port)
    state = os.path.join(HERE, "state", f"adversarial_{name}.json")
    log = os.path.join(HERE, f"adversarial_{name}.log")
    for path in (state, log):
        if os.path.exists(path):
            os.unlink(path)
    mock = subprocess.Popen(
        [sys.executable, "mock_hotel.py"], cwd=HERE, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        time.sleep(1)
        mgr_env = dict(os.environ)
        mgr_env["HOTEL_BASE_URL"] = f"http://127.0.0.1:{port}/api/hotel/v1"
        mgr_env["HOTEL_API_KEY"] = "test"
        result = subprocess.run(
            [sys.executable, "hotel_manager.py", "--poll", "0.5",
             "--state", state, "--log", log],
            cwd=HERE, env=mgr_env, capture_output=True, text=True,
            timeout=180)
        text = open(log).read()
        failures = []
        if result.returncode != 0:
            failures.append(f"manager process exited {result.returncode}")
            print(result.stderr[-1000:])
        if mock.poll() is not None:
            failures.append(f"mock process exited early {mock.returncode}")
        for label, pattern in checks:
            if not re.search(pattern, text):
                failures.append(label)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/_inspection") as response:
            actual = json.load(response)
        if not actual["finished"]:
            failures.append("simulator day not finished")
        if actual["violations"]:
            failures.extend(actual["violations"])
        if actual["waiting"]:
            failures.append("arrivals still waiting")
        if any(actual["bookings"][bid]["status"] == "left" for bid in ("B1", "B2", "B3")):
            failures.append("a guest left without a valid room")
        if {"M1", "M2"} - set(actual["replied"]):
            failures.append("actual replies missing")
        if not actual["operations"]["clean"] or not actual["operations"]["repair"]:
            failures.append("actual cleaning or repair missing")
        if actual["bookings"]["B2"].get("room") == 105:
            failures.append("notice guest stayed in blocked room")
        if name == "wifi":
            replies = {x["message_id"]: x for x in actual["operations"]["reply"]}
            if replies.get("M1", {}).get("topics") != ["question"]:
                failures.append("password question misclassified in simulator")
            if replies.get("M2", {}).get("topics") != ["room_problem"]:
                failures.append("wifi fault misclassified in simulator")
        elif not any(x["message_id"] == "M2" and x["escalate"]
                     for x in actual["operations"]["reply"]):
            failures.append("refund reply was not escalated in simulator")
        summary = re.search(r"Summary: (.*)", text)
        print(f"[{name}] exit={result.returncode} "
              f"summary: {summary.group(1) if summary else 'NONE'}")
        if failures:
            print(f"[{name}] FAILED checks: {failures}")
            return False
        print(f"[{name}] PASS")
        return True
    finally:
        mock.terminate()
        try:
            mock.wait(timeout=5)
        except subprocess.TimeoutExpired:
            mock.kill()


def main():
    os.makedirs(os.path.join(HERE, "state"), exist_ok=True)
    selected = sys.argv[1] if len(sys.argv) > 1 else "all"
    if selected not in ("all", "default", "flaky", "wifi"):
        print("Usage: run_adversarial.py [all|default|flaky|wifi]")
        return 2
    ok = True
    if selected in ("all", "default"):
        ok &= run_scenario("default", {}, [
        ("all guests assigned", r"ASSIGNED B1.*101"),
        ("family guest housed", r"ASSIGNED B2.*105"),
        ("quiet guest housed high", r"ASSIGNED B3.*403"),
        ("repair started", r"REPAIR started room 105"),
        ("repair finished", r"REPAIR finished room 105"),
        ("cleaning started", r"CLEANING started room 101"),
        ("notice moved guest", r"MOVED B2 room 105 -> 205"),
        ("refund escalated", r"REPLIED to M2 topics=\['refund', 'noise'\] escalate=True"),
        ("summary", r"messages_replied=2 escalated=1 guests_moved=1 notices=1"),
        ])
    if selected in ("all", "flaky"):
        ok &= run_scenario("flaky", {"MOCK_FLAKY": "1"}, [
        # A 500 is ambiguous, not a definite failure: the reply/repair
        # are held, reconciled, then retried — and still complete.
        ("reply held as ambiguous after 500", r"REPLY ambiguous M1"),
        ("message still replied", r"REPLIED to M1"),
        ("repair held as ambiguous after 500", r"REPAIR ambiguous room 105"),
        ("repair still started", r"REPAIR started room 105"),
        ("both messages replied", r"messages_replied=2"),
        ])
    if selected in ("all", "wifi"):
        ok &= run_scenario("wifi", {"MOCK_SCENARIO": "wifi"}, [
        ("wifi password is a question, no repair",
         r"REPLIED to M1 topics=\['question'\] escalate=False"),
        ("wifi not working is a fault",
         r"REPLIED to M2 topics=\['room_problem'\] escalate=False"),
        ("repair only for the fault", r"REPAIR started room 403"),
        ("no escalations", r"escalated=0"),
        ])
    print("ADVERSARIAL: " + ("ALL PASS" if ok else "FAILURES — see above"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
