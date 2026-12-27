"""CI entry point for local route contract checks, not an Nginx/staging or release receipt."""
from pathlib import Path
import hashlib
import json
import sys
import unittest

import route_candidate
import test_route_candidate

HERE = Path(__file__).resolve().parent


def checked_bytes(path):
    return path.read_bytes().replace(b"\r\n", b"\n")


def main():
    root = HERE.parent.parent
    locks = json.loads((HERE / "reviewed-source.sha256.json").read_text(encoding="utf-8"))
    if set(locks) != set(route_candidate.SOURCE):
        raise ValueError("pinned source list is incomplete")
    for name, expected in locks.items():
        if hashlib.sha256(checked_bytes(root / name)).hexdigest() != expected:
            raise ValueError("reviewed route source drift: " + name)
    config = checked_bytes(HERE / "candidate.nginx.locations.conf")
    if config != route_candidate.render().encode("utf-8"):
        raise ValueError("route configuration differs from renderer")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_route_candidate.Routes)
    # Refuse empty discovery and accidental loss of any of the reviewed tests.
    mandatory = set(json.loads((HERE / "required-tests.json").read_text(encoding="utf-8")))
    live = {case._testMethodName for case in suite}
    if not mandatory or not mandatory.issubset(live) or len(mandatory) < 16:
        raise ValueError("required route tests missing")
    result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(suite)
    if not result.wasSuccessful() or result.skipped or result.expectedFailures or result.testsRun != len(live):
        raise ValueError("offline route tests failed, skipped or incomplete")
    print(json.dumps({"offline_route_contract": "PASS", "source_locks": len(locks),
                      "tests": result.testsRun, "config_sha256": hashlib.sha256(config).hexdigest(),
                      "release_readiness": "UNVERIFIED", "live_smoke": "NOT_RUN", "deployment_permitted": False}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError) as exc:
        sys.exit("Offline route contract failed: " + str(exc))
