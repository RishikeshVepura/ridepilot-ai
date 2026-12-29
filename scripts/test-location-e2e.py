"""Run the L8 browser/service suite with a disposable PostgreSQL cluster."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
if sys.prefix == sys.base_prefix:
    raise SystemExit("Run with .venv/bin/python scripts/test-location-e2e.py")

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--headed", action="store_true", help="Open a visible Chrome window")
parser.add_argument("--slow-ms", type=int, default=0, help="Pause between browser actions in milliseconds")
parser.add_argument("--replay-captures", action="store_true", help="Use saved Geoapify responses only")
options = parser.parse_args()
if options.slow_ms < 0:
    parser.error("--slow-ms must be zero or greater")


def run(*args, env=None):
    subprocess.run(args, env=env, check=True)


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


if options.replay_captures:
    preflight_env = {**os.environ, "PYTHONPATH": "services/ai-service:services/ai-service/tests"}
    run(sys.executable, "-c", "import asyncio; from support.captured_geoapify import preflight; asyncio.run(preflight())", env=preflight_env)

with tempfile.TemporaryDirectory(prefix="ridepilot-l8-", dir="/private/tmp") as directory:
    tmp = Path(directory)
    pg = str(tmp / "pg")
    pg_port, ai_port, quote_port, web_port = (port() for _ in range(4))
    run("initdb", "-D", pg, "-U", "ridepilot_test", "-A", "trust", "--no-instructions")
    run("pg_ctl", "-D", pg, "-l", str(tmp / "postgres.log"), "-o",
        f"-h 127.0.0.1 -p {pg_port} -k {tmp}", "start")
    children = []
    logs = []
    try:
        run("createdb", "-h", "127.0.0.1", "-p", str(pg_port), "-U",
            "ridepilot_test", "ridepilot_l3_test_l8")
        url = f"postgresql+asyncpg://ridepilot_test@127.0.0.1:{pg_port}/ridepilot_l3_test_l8"
        ai_url, quote_url, web_url = (f"http://127.0.0.1:{p}" for p in (ai_port, quote_port, web_port))
        env = {**os.environ, "DATABASE_URL": url, "TEST_DATABASE_URL": url,
               "LANGFUSE_TRACING_ENABLED": "false", "TRACE_TO_FILE": "false",
               "MOCK_PROVIDERS_URL": "http://mock-providers:8004",
               "NEXT_PUBLIC_USER_ID": "demo_user",
               "GEOAPIFY_BASE_URL": "https://api.geoapify.com",
               "LLM_PROVIDER": "ollama", "GEOAPIFY_API_KEY": "mock-key",
               "QUOTE_SERVICE_URL": quote_url, "L8_JOURNAL": str(tmp / "journal.jsonl"),
               "L8_AI_URL": ai_url, "L8_QUOTE_URL": quote_url, "L8_FRONTEND_URL": web_url,
               "NEXT_PUBLIC_AI_SERVICE_URL": ai_url, "NEXT_TELEMETRY_DISABLED": "1",
               "L8_REPLAY_CAPTURES": "1" if options.replay_captures else "0",
               "L8_HEADED": "1" if options.headed else "0",
               "L8_SLOW_MS": str(options.slow_ms)}
        env["PYTHONPATH"] = "services/ai-service"
        run(".venv/bin/alembic", "-c", "services/ai-service/alembic.ini", "upgrade", "head", env=env)
        env["PYTHONPATH"] = "services/quote-service"
        run(sys.executable, "-c",
            "import asyncio; from db.database import database; asyncio.run(database.init_db())", env=env)
        run("psql", "-h", "127.0.0.1", "-p", str(pg_port), "-U", "ridepilot_test",
            "-d", "ridepilot_l3_test_l8", "-v", "ON_ERROR_STOP=1", "-f",
            "services/quote-service/migrations/0001_confirmed_locations.sql")

        def start(args, paths, name):
            log = open(tmp / (name + ".log"), "w+")
            logs.append(log)
            child_env = {**env, "PYTHONPATH": paths}
            children.append(subprocess.Popen(args, env=child_env, stdout=log, stderr=log))

        start([sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", str(quote_port)],
              "services/quote-service/tests/e2e:services/quote-service", "quote")
        start([sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", str(ai_port)],
              "services/ai-service/tests/e2e:services/ai-service:services/ai-service/tests", "ai")
        # The production bundle must use this run's isolated API port.
        run("npm", "--prefix", "frontend", "run", "build", env=env)
        start(["node", "frontend/node_modules/next/dist/bin/next", "start", "frontend", "-H", "127.0.0.1", "-p", str(web_port)],
              "", "frontend")
        for address in (ai_url + "/test/health", web_url):
            for attempt in range(100):
                try:
                    with urlopen(address, timeout=1) as response:
                        if response.status == 200:
                            break
                except Exception:
                    time.sleep(.1)
            else:
                raise AssertionError(f"Service failed to start at {address}")
        run("node", "frontend/tests/e2e/captured-location-flow.mjs" if options.replay_captures else "frontend/tests/e2e/location-flow.mjs", env=env)
        env["PYTHONPATH"] = "services/ai-service"
        run(sys.executable, "-c", """
import asyncio
import os
from sqlalchemy import text
from db.database import database
async def check():
    async with database.engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT status, confirmed_version, quote_session_id FROM trip_locations"
        ))).all()
        assert rows
        assert all(row.status != 'CONFIRMED' for row in rows)
        assert all(row.confirmed_version is None and row.quote_session_id is None for row in rows)
        quote_links = (await conn.execute(text(
            "SELECT quote_session_id FROM chat_sessions"
        ))).scalars().all()
        assert len(quote_links) == (1 if os.environ["L8_REPLAY_CAPTURES"] == "1" else 2)
        assert all(link is None for link in quote_links)
    await database.engine.dispose()
asyncio.run(check())
""", env=env)
        events = [json.loads(line) for line in (tmp / "journal.jsonl").read_text().splitlines()]
        geo = [event for event in events if event["kind"] == "geoapify"]
        if options.replay_captures:
            assert all(event["path"] in {"/v1/geocode/search", "/v2/places"} for event in geo)
        else:
            assert any(event["params"].get("filter", "").startswith("circle:") for event in geo)
        assert any(event["params"].get("filter", "").startswith("place:") for event in geo)
        expected_address = "699 S Mill Ave, Tempe, AZ, USA" if options.replay_captures else "123 Main St, Phoenix"
        assert any(event["params"].get("text") == expected_address for event in geo)
        providers = [event for event in events if event["kind"] == "provider"]
        assert providers
        assert all(float(event["params"]["pickup_lat"]) == (33.4233767 if options.replay_captures else 33.4) for event in providers)
        assert all(float(event["params"]["dropoff_lat"]) == (33.5980522 if options.replay_captures else 33.45 + 2 * .001) for event in providers)
        assert all(float(event["params"]["pickup_lng"]) == (-111.9397847 if options.replay_captures else -111.9) for event in providers)
        assert all(float(event["params"]["dropoff_lng"]) == (-111.9764103 if options.replay_captures else -112.0) for event in providers)
        scope = "saved Phoenix boundary" if options.replay_captures else "nearby scope and Phoenix boundary"
        print(f"PASS recorded HTTP requests confirm {scope} and exact selected coordinates")
        for service, test_path in (
            ("ai-service", "services/ai-service/tests/unit"),
            ("ai-service", "services/ai-service/tests/integration"),
            ("quote-service", "services/quote-service/tests"),
        ):
            env["PYTHONPATH"] = f"services/{service}:services/{service}/tests"
            run(sys.executable, "-m", "unittest", "discover", "-s", test_path, env=env)
    except Exception:
        for log in logs:
            log.flush()
            log.seek(0)
            print(log.read()[-12000:], file=sys.stderr)
        raise
    finally:
        for child in children:
            child.terminate()
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        for log in logs:
            log.close()
        run("pg_ctl", "-D", pg, "stop", "-m", "fast")
