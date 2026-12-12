"""Start the disposable Compose replica set and fail if any tests are skipped."""
import os
from pathlib import Path
import sys
import time
import unittest

from pymongo import MongoClient


def main():
    if os.getenv("QUESTLY_TEST_MONGO_URI") != "mongodb://mongo:27017/?replicaSet=rs0":
        raise SystemExit("Run inside compose.test.yml")
    with MongoClient("mongodb://mongo:27017/?directConnection=true",
                     serverSelectionTimeoutMS=10000) as client:
        client.admin.command("replSetInitiate", {
            "_id": "rs0", "members": [{"_id": 0, "host": "mongo:27017"}]})
        for _ in range(60):
            if client.admin.command("hello").get("isWritablePrimary"):
                break
            time.sleep(1)
        else:
            raise SystemExit("No writable test primary")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    suite = unittest.defaultTestLoader.discover("tests")
    results = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if results.testsRun and results.wasSuccessful() and not results.skipped else 1


if __name__ == "__main__":
    sys.exit(main())
