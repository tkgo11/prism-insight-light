git fetch --prune origin
git reset --hard @{u}
pip install -r requirements.txt

# Keep the process timeout separate from the checker's RPC timeout.
readiness_status=0
readiness_output=$(python - 2>&1 <<'PY'
import math
import os
import subprocess
import sys

from dotenv import load_dotenv

load_dotenv(".env")  # Match subscriber.py: exported settings take precedence.
strict = os.environ.get("PRISM_STRICT_READINESS") == "1"
default_timeout = 20.0
try:
    timeout = float(os.environ.get("PRISM_READINESS_TIMEOUT_SECONDS", default_timeout))
except ValueError:
    timeout = default_timeout
if not math.isfinite(timeout) or timeout <= 0:
    timeout = default_timeout

try:
    check = subprocess.run(
        [sys.executable, "-u", "check_pubsub_readiness.py"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )
except subprocess.TimeoutExpired as exc:
    if exc.output:
        print(exc.output.decode(errors="replace").rstrip())
    print(f"NOT READY: Pub/Sub readiness check timed out after {timeout:g}s.")
except (OSError, OverflowError) as exc:
    print(f"NOT READY: Pub/Sub readiness check could not run ({type(exc).__name__}).")
else:
    output = check.stdout.decode(errors="replace").rstrip()
    if check.returncode == 0:
        print(next(
            (line for line in output.splitlines() if line.startswith("READY:")),
            "READY: Pub/Sub consume permission confirmed.",
        ))
        sys.exit(0)
    print(output or f"NOT READY: Pub/Sub readiness check exited with status {check.returncode}.")

# Reserve 78 for a deliberate strict-mode cancellation.
sys.exit(78 if strict else 1)
PY
) || readiness_status=$?

if [ "$readiness_status" -eq 0 ]; then
    printf '%s\n' "${readiness_output##*$'\n'}"
else
    strict_readiness=0
    if [ "$readiness_status" -eq 78 ] || [ "${PRISM_STRICT_READINESS:-}" = 1 ]; then
        strict_readiness=1
    fi
    {
        printf '%s\n' '=== WARNING: Pub/Sub subscription readiness failed ==='
        printf '%s\n' "${readiness_output:-NOT READY: Pub/Sub readiness check did not produce a diagnosis.}"
        printf '%s\n' 'Verify the credential path (GCP_CREDENTIALS_PATH), the project/subscription pair, and roles/pubsub.subscriber (pubsub.subscriptions.consume).'
        if [ "$strict_readiness" -eq 1 ]; then
            printf '%s\n' 'PRISM_STRICT_READINESS=1: runtime startup cancelled.'
        else
            printf '%s\n' 'Starting the runtime despite the Pub/Sub readiness failure.'
        fi
        printf '%s\n' '=== END PUB/SUB READINESS WARNING ==='
    } >&2
    if [ "$strict_readiness" -eq 1 ]; then
        exit 1
    fi
fi

python subscriber.py
