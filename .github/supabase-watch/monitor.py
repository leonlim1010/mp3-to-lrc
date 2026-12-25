"""Only use the Supabase control plane. Never access database contents."""
import json
import os
import sys
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ORG = "dcfdqmphbnslmqcutjpv"
PROJECTS = {
    "owvtmutglinriwqjzacn": "Music Management",
    "fztlawimhtzrqlpaetmp": "soniscript-uat",
}
STARTING = {"COMING_UP", "RESTORING", "RESTARTING"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(method, path):
    token = os.environ.get("SUPABASE_ACCESS_TOKEN", "").strip()
    if not token:
        raise ValueError("Missing environment secret SUPABASE_ACCESS_TOKEN")
    request = Request("https://api.supabase.com/v1/" + path, method=method,
                      headers={"Authorization": "Bearer " + token,
                               "User-Agent": "SoniScript-Recovery/1"})
    try:
        with build_opener(NoRedirect).open(request, timeout=12) as response:
            return json.load(response) if method == "GET" else None
    except HTTPError as exc:
        detail = ""
        if exc.code == 403:
            body = exc.read(4096).lower()
            if b"privilege" in body or b"permission" in body or b"scope" in body:
                detail = " (insufficient permissions)"
            elif b"<html" in body:
                detail = " (HTML access block)"
        raise RuntimeError(f"Supabase {method} {path} returned HTTP {exc.code}{detail}") from None


def status(ref):
    project = api("GET", "projects/" + ref)
    if (project["id"], project["organization_id"], project["name"]) != (
            ref, ORG, PROJECTS[ref]):
        raise ValueError("Unexpected project identity")
    return project["status"]


def free_plan():
    org = api("GET", "organizations/" + ORG)
    if org["id"] != ORG or org["plan"] != "free":
        raise ValueError("Free plan could not be confirmed")


def check(ref, allow):
    state = status(ref)
    print(f"{PROJECTS[ref]}: {state}", flush=True)
    if state == "ACTIVE_HEALTHY":
        return False
    if state in STARTING:
        return True
    if state != "INACTIVE" or not allow:
        raise ValueError("No restore authorized for this status or run mode")
    free_plan()
    state = status(ref)
    if state == "ACTIVE_HEALTHY":
        return False
    if state in STARTING:
        return True
    if state != "INACTIVE":
        raise ValueError("Status changed before restore")
    api("POST", "projects/" + ref + "/restore")
    print(f"{PROJECTS[ref]}: restore accepted", flush=True)
    return True


def main():
    # Report project read access independently of organization read access.
    # Every potential restore must still pass the free-plan check in check().
    if os.getenv("ALLOW_RESTORE") != "true":
        failed = False
        for ref, name in PROJECTS.items():
            try:
                check(ref, False)
            except Exception as exc:
                print(f"::error::{name}: {safe_message(exc)}")
                failed = True
        free_plan()
        print("Organization plan: free")
        return int(failed)
    free_plan()
    pending = set()
    failed = False
    for ref, name in PROJECTS.items():
        try:
            if check(ref, os.getenv("ALLOW_RESTORE") == "true"):
                pending.add(ref)
        except Exception as exc:
            print(f"::error::{name}: {safe_message(exc)}")
            failed = True
    # Initiate both recoveries before waiting, with no repeated POST.
    deadline = time.monotonic() + 360
    while pending and time.monotonic() < deadline:
        time.sleep(20)
        for ref in pending.copy():
            state = status(ref)
            print(f"{PROJECTS[ref]}: {state}", flush=True)
            if state == "ACTIVE_HEALTHY":
                pending.remove(ref)
            elif state not in STARTING | {"INACTIVE"}:
                pending.remove(ref)
                failed = True
    if pending:
        print("::error::Recovery not confirmed before the deadline")
    return int(failed or bool(pending))


def safe_message(exc):
    return str(exc) if type(exc) in (ValueError, RuntimeError) else type(exc).__name__


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"::error::{safe_message(exc)}")
        sys.exit(1)
