"""Game-night commands: apply, configure, backup, status, and destroy.

Local-first: with ``enable_aws`` left false, apply only records that AWS is
off. A night sets ``enable_aws = true`` in the gitignored tfvars file.

The instance boots from cloud-init. ``up`` waits for the SSM agent, then
for that script. ``configure`` applies the game-night stack and re-runs the
boot script already stored on the instance. A new image pin is written
beside that script. The script itself is not a SendCommand parameter: it
contains the Clerk keys, and SSM keeps command parameters.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

from dutch_blitz_host.backup import BACKUP_STACK, NIGHT_STACK, destroy_plan
from dutch_blitz_host.cloudflare_dns import (
    CloudflareDns,
    CloudflareError,
    game_night_record,
    homelab_record,
    load_token,
)
from dutch_blitz_host.dns import wait_for_a_record
from dutch_blitz_host.envfile import assert_deployable, merged_env, redact
from dutch_blitz_host.hostname import dns_fqdn, https_origin
from dutch_blitz_host.instance_status import (
    PROJECT_TAG_VALUE,
    FinalBackup,
    LiveInstance,
    StateGameInstance,
    describe_instances_argv,
    describe_tagged_game_instances_argv,
    game_name_tag,
    parse_describe_instances,
    parse_described_instances,
    parse_game_instance_show,
    pick_tagged_instance,
    should_skip_backup,
    valid_instance_id,
    valid_region,
)

# Importing ssm loads botocore. A missing library has to stop here, with
# an install command, instead of a traceback from that import.
try:
    __import__("boto3")
    __import__("botocore")
except ImportError as exc:
    _missing = (exc.name or "").split(".", 1)[0]
    if _missing not in {"boto3", "botocore"}:
        raise
    print(
        "boto3 and botocore are not installed, so this controller cannot call SSM.\n"
        "pip install -r requirements-host.txt",
        file=sys.stderr,
    )
    raise SystemExit(1) from None

from botocore.exceptions import ClientError

from dutch_blitz_host.ssm import (
    BACKUP_COMMAND,
    BACKUP_TIMEOUT_SECONDS,
    CLOUD_INIT_WAIT_COMMAND,
    CLOUD_INIT_WAIT_TIMEOUT_SECONDS,
    CONFIGURE_TIMEOUT_SECONDS,
    SSM_ONLINE_TIMEOUT_SECONDS,
    CommandResult,
    ConfigureOverrides,
    configure_shell,
    describe_ping_status,
    run_shell_script,
    wait_for_ssm_online,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
NIGHT_DIR = REPO_ROOT / NIGHT_STACK
BACKUP_DIR = REPO_ROOT / BACKUP_STACK
TFVARS = NIGHT_DIR / "terraform.tfvars"
# Shared partial backend. Gitignored. The example file next to it is tracked.
BACKEND_CONFIG = NIGHT_DIR / "backend.hcl"
# A second apply (the Mac and the Linux box) waits this long for the
# S3 lock file instead of failing at once. The default Terraform wait is 0s.
LOCK_TIMEOUT = "120s"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Host a Dutch Blitz game night on EC2")
    subparsers = parser.add_subparsers(dest="command", required=True)

    up = subparsers.add_parser(
        "up", help="Create the bucket if needed, start the instance, configure it, print the URL"
    )
    _add_init(up)

    apply = subparsers.add_parser(
        "apply", help="Terraform apply the game-night instance (local no-op until enable_aws=true)"
    )
    apply.add_argument("--dry-run", action="store_true", help="terraform plan instead of apply")
    _add_init(apply)

    backup_apply = subparsers.add_parser(
        "backup-apply",
        help="Terraform apply the durable S3 backup bucket (not destroyed by down)",
    )
    backup_apply.add_argument(
        "--dry-run", action="store_true", help="terraform plan instead of apply"
    )
    _add_init(backup_apply)

    configure = subparsers.add_parser(
        "configure",
        help="Re-run the boot script already on the instance (retry S3, or apply a new image pin)",
    )
    configure.add_argument("--dry-run", action="store_true", help="print the SSM command only")

    backup = subparsers.add_parser("backup", help="Upload a consistent SQLite snapshot to S3")
    backup.add_argument("--dry-run", action="store_true", help="print the SSM command only")

    destroy = subparsers.add_parser(
        "destroy",
        help="Back up the score book, then terraform destroy the instance. The S3 bucket stays.",
    )
    destroy.add_argument("--dry-run", action="store_true", help="print the destroy plan only")
    destroy.add_argument(
        "--skip-backup",
        action="store_true",
        help=(
            "Destroy without a final snapshot. Safe when the server never "
            "finished booting, or the host is already gone. Scores since "
            "the last upload are not copied."
        ),
    )
    _add_init(destroy)

    dns = subparsers.add_parser(
        "dns",
        help="Switch the Cloudflare blitz record between the game-night host and the homelab tunnel",
    )
    dns.add_argument("target", choices=("game-night", "homelab"))
    dns.add_argument(
        "--dry-run", action="store_true", help="read Cloudflare and print the change only"
    )
    down = subparsers.add_parser("down", help="Same as destroy")
    down.add_argument("--dry-run", action="store_true")
    down.add_argument(
        "--skip-backup",
        action="store_true",
        help=(
            "Destroy without a final snapshot. Safe when the server never "
            "finished booting, or the host is already gone. Scores since "
            "the last upload are not copied."
        ),
    )
    _add_init(down)

    status = subparsers.add_parser(
        "status",
        help="Print public Terraform outputs and the SSM ping. Does not print cloud_init.",
    )
    _add_init(status)
    return parser


def _add_init(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--init",
        action="store_true",
        help="terraform init before plan, apply, or destroy. AWS nights init on every command either way, so the S3 backend config is applied.",
    )


def parse_tfvars(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        key, raw = line.split("=", 1)
        values[key.strip()] = raw.strip().strip('"').strip("'")
    return values


def aws_enabled(tfvars: dict[str, str]) -> bool:
    return tfvars.get("enable_aws", "false").strip().lower() == "true"


def _tfvars_file() -> Path:
    """Shared tfvars path. ``DUTCH_BLITZ_TFVARS`` overrides the repo file.

    The Game night workflow writes the secret tfvars under the runner
    temp directory and points this variable at that file. An unset
    variable keeps the gitignored ``terraform/terraform.tfvars``.
    """
    raw = os.environ.get("DUTCH_BLITZ_TFVARS", "").strip()
    return Path(raw) if raw else TFVARS


def _backend_file() -> Path:
    """Partial backend path. ``DUTCH_BLITZ_BACKEND_CONFIG`` overrides it."""
    raw = os.environ.get("DUTCH_BLITZ_BACKEND_CONFIG", "").strip()
    return Path(raw) if raw else BACKEND_CONFIG


def load_tfvars(path: Path | None = None) -> dict[str, str]:
    chosen = _tfvars_file() if path is None else path
    if not chosen.is_file():
        return {}
    return parse_tfvars(chosen.read_text(encoding="utf-8"))


def load_controller_env(repo_root: Path = REPO_ROOT) -> dict[str, str]:
    dotenv_path = repo_root / ".env"
    dotenv_text = dotenv_path.read_text(encoding="utf-8") if dotenv_path.is_file() else None
    return merged_env(os.environ, dotenv_text)


def clerk_terraform_env(env: dict[str, str]) -> dict[str, str]:
    """Terraform variables for the boot script. Not command-line arguments.

    ``TF_VAR_`` is read by Terraform and is not printed by this program.
    The keys are sensitive variables, so a plan redacts the rendered script.
    """
    return {
        "TF_VAR_clerk_publishable_key": env["CLERK_PUBLISHABLE_KEY"].strip(),
        "TF_VAR_clerk_secret_key": env["CLERK_SECRET_KEY"].strip(),
    }


def _fmt(cmd: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in cmd)


def _terraform() -> str:
    terraform = shutil.which("terraform")
    if not terraform:
        raise SystemExit(
            "terraform not found on PATH. Install Terraform 1.10 or newer "
            "(https://developer.hashicorp.com/terraform/install). "
            "1.10 is the first release that locks S3 state with use_lockfile. CI uses 1.16.5."
        )
    return terraform


def require_backend_config(path: Path | None = None) -> Path:
    """Return the gitignored backend file, or stop with a copy instruction.

    The bucket name cannot live in a committed backend block. Terraform
    reads that block before variables exist, so ``up`` and ``down`` pass
    this file as ``-backend-config``. ``DUTCH_BLITZ_BACKEND_CONFIG``
    selects a file outside the checkout, which is where the Game night
    workflow writes the secret.
    """
    chosen = _backend_file() if path is None else path
    if not chosen.is_file():
        raise SystemExit(
            "Remote state is not configured. Copy terraform/backend.hcl.example "
            "to terraform/backend.hcl and set the state bucket name. "
            "That file is gitignored. The one-time migration is docs/remote-state.md."
        )
    return chosen


def terraform_init_argv(terraform: str, backend_config: Path) -> list[str]:
    """Init the S3 backend without prompting.

    ``-backend-config`` fills in the bucket and region. ``-input=false``
    makes a missing value fail instead of waiting for a person, which
    matters when the assistant runs this. This does not pass
    ``-migrate-state``: copying local state into S3 is a one-time step
    the owner runs by hand.
    """
    return [
        terraform,
        "init",
        "-input=false",
        f"-backend-config={backend_config}",
    ]


def terraform_local_init_argv(terraform: str) -> list[str]:
    """Init without contacting S3.

    ``enable_aws`` false is the local no-op. It has no state bucket and
    no credentials. CI uses the same ``-backend=false`` flag.
    """
    return [terraform, "init", "-backend=false", "-input=false"]


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
    printable = redact(_fmt(cmd), _secret_values(env or {}))
    print("Launch:", printable)
    completed = subprocess.run(cmd, cwd=str(cwd), env=env, check=False)
    return completed.returncode


def _secret_values(env: dict[str, str]) -> list[str]:
    values = []
    for key in ("CLERK_SECRET_KEY", "CLERK_PUBLISHABLE_KEY"):
        value = env.get(key, "").strip()
        if value:
            values.append(value)
    return values


def terraform_outputs(tf_dir: Path) -> dict[str, Any]:
    raw = subprocess.check_output(
        [_terraform(), "output", "-json"],
        cwd=str(tf_dir),
        text=True,
        stderr=subprocess.PIPE,
    )
    return cast(dict[str, Any], json.loads(raw))


_STATUS_OUTPUTS = (
    "mode",
    "instance_id",
    "public_ip",
    "hostname",
    "public_url",
    "dns_fqdn",
    "backup_bucket",
    "app_image",
)


def _terraform_output_raw(tf_dir: Path, name: str) -> str:
    """One plain output. ``cloud_init`` is refused because it holds Clerk keys.

    ``terraform output -raw`` on a null value exits non-zero. That is an
    empty night field, so status prints it as unavailable. Any other
    failure stops the command. The stderr is redacted before it is shown.
    """
    if name == "cloud_init":
        raise SystemExit("Refusing to print cloud_init. It contains the Clerk keys.")
    completed = subprocess.run(
        [_terraform(), "output", "-raw", name],
        cwd=str(tf_dir),
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = f"{completed.stderr or ''}{completed.stdout or ''}"
        if "null" in detail.lower():
            return ""
        cleaned = redact(
            detail.strip(),
            _secret_values(
                {
                    "CLERK_SECRET_KEY": os.environ.get("CLERK_SECRET_KEY", ""),
                    "CLERK_PUBLISHABLE_KEY": os.environ.get("CLERK_PUBLISHABLE_KEY", ""),
                }
            ),
        )
        raise SystemExit(f"terraform output {name} failed: {cleaned}")
    return completed.stdout.strip()


def cmd_status(*, do_init: bool) -> int:
    """Print the night's public outputs and whether the SSM agent answers.

    This never requests ``cloud_init``. That output is the boot script,
    and the boot script contains the Clerk keys.
    """
    tfvars = load_tfvars()
    if not aws_enabled(tfvars):
        print("enable_aws is false. There is no game-night instance to describe.")
        return 0
    code = _init_terraform(NIGHT_DIR, var_file=_tfvars_file(), do_init=do_init)
    if code != 0:
        return code
    values = {name: _terraform_output_raw(NIGHT_DIR, name) for name in _STATUS_OUTPUTS}
    for name in _STATUS_OUTPUTS:
        shown = values[name] if values[name] else "unavailable"
        print(f"{name}: {shown}")
    instance_id = values["instance_id"]
    if not valid_instance_id(instance_id):
        print("ssm_ping: unavailable")
        return 0
    try:
        ping = describe_ping_status(instance_id, _night_region(tfvars))
    except ClientError as exc:
        error = exc.response.get("Error", {})
        raw_code = error.get("Code", "error") if isinstance(error, dict) else "error"
        code_name = raw_code if isinstance(raw_code, str) and raw_code else "error"
        print(f"ssm_ping: unavailable ({code_name})")
        return 0
    print(f"ssm_ping: {ping if ping else 'unavailable'}")
    return 0


def output_value(outputs: dict, name: str) -> str | None:
    value = (outputs.get(name) or {}).get("value")
    if value is None or value == "":
        return None
    return str(value)


def require_aws_outputs(outputs: dict) -> tuple[str, str, str, str]:
    mode = output_value(outputs, "mode")
    ip = output_value(outputs, "public_ip")
    hostname = output_value(outputs, "hostname")
    bucket = output_value(outputs, "backup_bucket")
    instance_id = output_value(outputs, "instance_id")
    if mode != "aws" or not ip or not hostname or not bucket or not instance_id:
        raise SystemExit(
            "AWS host unavailable. Set enable_aws=true in terraform/terraform.tfvars "
            "and run `PYTHONPATH=src python3 -m dutch_blitz_host up`."
        )
    if not valid_instance_id(instance_id):
        raise SystemExit(f"Terraform instance id {instance_id!r} is not an EC2 id.")
    return ip, hostname, bucket, instance_id


def _init_terraform(tf_dir: Path, *, var_file: Path | None, do_init: bool) -> int:
    terraform = _terraform()
    values = load_tfvars(var_file) if var_file is not None and var_file.is_file() else {}
    # An AWS night always inits. A previous local init would otherwise
    # keep using the Mac's terraform.tfstate after this repo grew a
    # backend block. The local no-op still skips S3.
    if aws_enabled(values):
        return _run(terraform_init_argv(terraform, require_backend_config()), tf_dir)
    if do_init or not (tf_dir / ".terraform").exists():
        return _run(terraform_local_init_argv(terraform), tf_dir)
    return 0


def cmd_terraform(
    tf_dir: Path,
    *,
    action: str,
    do_init: bool,
    var_file: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> int:
    if not (tf_dir / "main.tf").is_file():
        raise SystemExit(f"Terraform files missing under {tf_dir}")
    code = _init_terraform(tf_dir, var_file=var_file, do_init=do_init)
    if code != 0:
        return code
    cmd = [_terraform(), action, "-input=false", f"-lock-timeout={LOCK_TIMEOUT}"]
    if var_file is not None and var_file.is_file():
        cmd.extend(["-var-file", str(var_file)])
    if action == "apply":
        cmd.append("-auto-approve")
    if action == "destroy":
        cmd.append("-auto-approve")
    child = os.environ.copy()
    if extra_env:
        child.update(extra_env)
    return _run(cmd, tf_dir, env=child)


def night_terraform_env() -> dict[str, str] | None:
    """Clerk keys for an AWS night. A local no-op does not need them."""
    if not aws_enabled(load_tfvars()):
        return None
    env = load_controller_env()
    assert_deployable(env)
    return clerk_terraform_env(env)


def _minutes_from_tfvars(tfvars: dict[str, str], name: str, default: int) -> int:
    raw = tfvars.get(name, "").strip()
    if not raw:
        return default
    if not raw.isdigit():
        raise SystemExit(f"{name} in terraform.tfvars must be a whole number of minutes.")
    return int(raw)


def configure_overrides_from(tfvars: dict[str, str], app_image: str) -> ConfigureOverrides:
    """Image pin and idle numbers from outputs and tfvars. No Clerk keys."""
    try:
        return ConfigureOverrides(
            app_image=app_image,
            idle_warn_minutes=_minutes_from_tfvars(tfvars, "idle_warn_minutes", 60),
            idle_shutdown_minutes=_minutes_from_tfvars(tfvars, "idle_shutdown_minutes", 90),
            uptime_warn_minutes=_minutes_from_tfvars(tfvars, "uptime_warn_minutes", 420),
            uptime_shutdown_minutes=_minutes_from_tfvars(tfvars, "uptime_shutdown_minutes", 480),
            idle_snooze_minutes=_minutes_from_tfvars(tfvars, "idle_snooze_minutes", 120),
            idle_check_minutes=_minutes_from_tfvars(tfvars, "idle_check_minutes", 15),
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


def _command_exit(result: CommandResult) -> int:
    if result.status == "Success" and result.exit_code == 0:
        return 0
    if result.exit_code > 0:
        return result.exit_code
    return 1


def cmd_backup(
    *,
    dry_run: bool,
    instance_id: str | None = None,
    region: str | None = None,
) -> int:
    """Upload a snapshot over SSM.

    ``instance_id`` is set when Terraform outputs have none, which is what
    a tainted create leaves behind. The id has to look like an EC2 id.
    SSM does not use the public IP. The agent calls out to the service.
    """
    tfvars = load_tfvars()
    if instance_id is None:
        # Same fresh-runner init as down. terraform output cannot see the
        # S3 state until the backend is initialized.
        code = _init_terraform(NIGHT_DIR, var_file=_tfvars_file(), do_init=True)
        if code != 0:
            return code
        outputs = terraform_outputs(NIGHT_DIR)
        _ip, _hostname, _bucket, instance_id = require_aws_outputs(outputs)
    if region is None:
        region = _night_region(tfvars)
    if not valid_instance_id(instance_id):
        raise SystemExit(f"Refusing SSM backup to unexpected instance {instance_id!r}.")
    if not valid_region(region):
        raise SystemExit(f"Refusing SSM backup in unexpected region {region!r}.")
    print(f"Backup: SSM {instance_id} {BACKUP_COMMAND}")
    if dry_run:
        print("Dry run only; no backup was uploaded.")
        return 0
    result = run_shell_script(
        instance_id,
        region,
        BACKUP_COMMAND,
        timeout_seconds=BACKUP_TIMEOUT_SECONDS,
        comment="dutch-blitz backup",
        secrets=_secret_values(load_controller_env()),
    )
    return _command_exit(result)


def wait_for_ssm(instance_id: str, region: str, *, client: Any | None = None) -> bool:
    """Wait until the agent is Online. The budget is two minutes."""
    if wait_for_ssm_online(instance_id, region, client=client):
        return True
    print(
        f"The SSM agent on {instance_id} was not Online within "
        f"{SSM_ONLINE_TIMEOUT_SECONDS} seconds. "
        "Amazon Linux 2023 starts it at boot. When DescribeInstanceInformation "
        "shows PingStatus=Online, run: "
        "PYTHONPATH=src python3 -m dutch_blitz_host configure",
        file=sys.stderr,
    )
    return False


def wait_for_cloud_init(
    instance_id: str,
    region: str,
    *,
    require_success: bool,
    client: Any | None = None,
) -> bool:
    """Block until cloud-init finishes. First boot is what runs the script.

    ``require_success`` is for ``up``. ``configure`` only needs the first
    boot to be finished so a second run does not overlap it. A finished
    error still returns true in that case. A timeout does not: the script
    may still be running.
    """
    result = run_shell_script(
        instance_id,
        region,
        CLOUD_INIT_WAIT_COMMAND,
        timeout_seconds=CLOUD_INIT_WAIT_TIMEOUT_SECONDS,
        comment="dutch-blitz cloud-init status --wait",
        client=client,
        secrets=_secret_values(load_controller_env()),
    )
    if result.status == "Success" and result.exit_code == 0:
        print(f"cloud-init finished on {instance_id}.")
        return True
    finished_with_error = result.status == "Failed" and result.exit_code > 0
    if finished_with_error and not require_success:
        print(f"cloud-init on {instance_id} finished with an error. Running the boot script again.")
        return True
    if not finished_with_error:
        print(
            f"cloud-init on {instance_id} did not finish within "
            f"{CLOUD_INIT_WAIT_TIMEOUT_SECONDS} seconds. "
            "Read /var/log/cloud-init-output.log from Session Manager, then run configure.",
            file=sys.stderr,
        )
        return False
    print(
        f"cloud-init on {instance_id} failed. The boot script's own log is "
        "/var/log/cloud-init-output.log on the instance. "
        "When the instance role can reach S3, run: "
        "PYTHONPATH=src python3 -m dutch_blitz_host configure",
        file=sys.stderr,
    )
    return False


def _configure_script(tfvars: dict[str, str], app_image: str) -> str:
    try:
        return configure_shell(configure_overrides_from(tfvars, app_image))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


def cmd_configure(*, dry_run: bool) -> int:
    """Apply the night stack, then re-run the boot script already on the host.

    Apply does not replace the instance. user_data changes are ignored so
    a new image pin or idle limit does not stop the machine. The script
    cloud-init stored on first boot is what the host runs. ``configure``
    writes the current image pin and idle numbers to a file that script
    reads. Those values are not secrets. The Clerk keys stay in the
    on-instance script and are not SendCommand parameters.
    """
    env = load_controller_env()
    assert_deployable(env)
    tfvars = load_tfvars()
    outputs = terraform_outputs(NIGHT_DIR)
    ip, hostname, _bucket, instance_id = require_aws_outputs(outputs)
    region = _night_region(tfvars)
    app_image = output_value(outputs, "app_image") or ""
    script = _configure_script(tfvars, app_image)
    print(f"Hostname: {hostname}")
    print(f"Share URL: {https_origin(hostname)}")
    print(f"SSM {instance_id}: re-run the boot script already on the instance.")
    print("The boot script is not sent. It contains the Clerk keys.")
    if dry_run:
        print(script, end="")
        print("Dry run only; the host was not changed.")
        return 0
    if not point_dns_at_game_night(tfvars, ip, dry_run=False):
        return 1
    if not _dns_ready(tfvars, hostname=hostname, public_ip=ip, dry_run=False):
        return 1
    code = cmd_terraform(
        NIGHT_DIR,
        action="apply",
        do_init=False,
        var_file=_tfvars_file(),
        extra_env=clerk_terraform_env(env),
    )
    if code != 0:
        return code
    outputs = terraform_outputs(NIGHT_DIR)
    _ip, _hostname, _bucket, instance_id = require_aws_outputs(outputs)
    app_image = output_value(outputs, "app_image") or ""
    script = _configure_script(tfvars, app_image)
    if not wait_for_ssm(instance_id, region):
        return 1
    if not wait_for_cloud_init(instance_id, region, require_success=False):
        return 1
    result = run_shell_script(
        instance_id,
        region,
        script,
        timeout_seconds=CONFIGURE_TIMEOUT_SECONDS,
        comment="dutch-blitz configure",
        secrets=_secret_values(env),
    )
    return _command_exit(result)


def _dns_ready(tfvars: dict[str, str], *, hostname: str, public_ip: str, dry_run: bool) -> bool:
    """Wait for the Route 53 name before Caddy asks Let's Encrypt for a certificate.

    Unset DNS variables skip this. sslip.io does not need a lookup.
    """
    zone = tfvars.get("dns_zone_name", "")
    if not zone.strip():
        return True
    record_name = tfvars.get("dns_record_name")
    try:
        fqdn = dns_fqdn(zone, record_name)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not fqdn:
        return True
    if hostname != fqdn:
        raise SystemExit(
            f"Terraform hostname is {hostname}, expected {fqdn}. "
            "Re-apply the game-night stack so the Route 53 name is the public hostname."
        )
    if dry_run:
        print(f"Dry run: would wait for {fqdn} to resolve to {public_ip}.")
        return True
    print(f"Waiting for {fqdn} to resolve to {public_ip} before requesting a certificate.")
    try:
        ready = wait_for_a_record(fqdn, public_ip, zone=fqdn.split(".", 1)[1])
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if ready:
        return True
    print(
        f"{fqdn} did not resolve to {public_ip} on the authoritative nameservers "
        "and the public resolvers before the timeout. "
        "When the name resolves, run: PYTHONPATH=src python3 -m dutch_blitz_host configure",
        file=sys.stderr,
    )
    return False


def _cloudflare_dns_target(tfvars: dict[str, str]) -> tuple[str, str] | None:
    """(zone, fqdn) when the game-night name is managed in Cloudflare, else None."""
    zone = tfvars.get("dns_zone_name", "").strip().rstrip(".")
    if not zone:
        return None
    fqdn = dns_fqdn(zone, tfvars.get("dns_record_name"))
    if not fqdn:
        return None
    return zone, fqdn


def point_dns_at_game_night(tfvars: dict[str, str], public_ip: str, *, dry_run: bool) -> bool:
    """Make the Cloudflare ``blitz`` record a DNS-only A record for the instance.

    Runs before the DNS wait, so the boot script sees the instance IP.
    """
    target = _cloudflare_dns_target(tfvars)
    if target is None:
        return True
    zone, fqdn = target
    desired = game_night_record(fqdn, public_ip)
    if dry_run:
        print(f"Dry run: would set Cloudflare {desired.describe()}.")
        return True
    try:
        action = CloudflareDns(load_token()).set_record(zone, desired)
    except CloudflareError as exc:
        print(f"Cloudflare DNS was not updated: {exc}", file=sys.stderr)
        print(
            "The instance is up, but the name does not point at it. Fix the token "
            "and run: PYTHONPATH=src python3 -m dutch_blitz_host dns game-night",
            file=sys.stderr,
        )
        return False
    print(f"Cloudflare DNS {action}: {desired.describe()}.")
    return True


def restore_dns_to_homelab(tfvars: dict[str, str], *, dry_run: bool) -> bool:
    """Make the Cloudflare ``blitz`` record the proxied CNAME to the homelab tunnel."""
    target = _cloudflare_dns_target(tfvars)
    if target is None:
        return True
    zone, fqdn = target
    desired = homelab_record(fqdn)
    if dry_run:
        print(f"Dry run: would restore Cloudflare {desired.describe()}.")
        return True
    try:
        action = CloudflareDns(load_token()).set_record(zone, desired)
    except CloudflareError as exc:
        print(f"Cloudflare DNS was not restored to the homelab: {exc}", file=sys.stderr)
        print(
            "Run: PYTHONPATH=src python3 -m dutch_blitz_host dns homelab",
            file=sys.stderr,
        )
        return False
    print(f"Cloudflare DNS {action}: {desired.describe()}.")
    return True


def cmd_dns(target: str, *, dry_run: bool) -> int:
    """Manual DNS switch: ``dns game-night`` needs a running instance; ``dns homelab`` restores."""
    tfvars = load_tfvars()
    if _cloudflare_dns_target(tfvars) is None:
        print("dns_zone_name is not set, so there is no Cloudflare name to manage.")
        return 0
    if target == "homelab":
        return 0 if restore_dns_to_homelab(tfvars, dry_run=dry_run) else 1
    outputs = terraform_outputs(NIGHT_DIR)
    ip = output_value(outputs, "public_ip")
    if not ip:
        print("No game-night instance public IP in Terraform state.", file=sys.stderr)
        return 1
    return 0 if point_dns_at_game_night(tfvars, ip, dry_run=dry_run) else 1


def cmd_up(*, do_init: bool) -> int:
    tfvars = load_tfvars()
    if not aws_enabled(tfvars):
        raise SystemExit(
            "enable_aws is false, so no instance will be created. "
            "Copy terraform/terraform.tfvars.example to terraform/terraform.tfvars, "
            "set enable_aws = true and a backup bucket name, then re-run."
        )
    controller = load_controller_env()
    assert_deployable(controller)
    code = cmd_terraform(BACKUP_DIR, action="apply", do_init=do_init, var_file=_tfvars_file())
    if code != 0:
        return code
    # The instance profile is not created here. terraform/game-role is
    # owner-only. This apply looks the profile up by name and passes it
    # to RunInstances. It fails if that root has not been applied.
    # A host that already terminated itself is still in this state until
    # the refresh below. Refresh sees that the instance is gone and
    # creates a new one. The blitz A record moves to the new public IP.
    # user_data is the cloud-init script. The instance runs it on first boot.
    code = cmd_terraform(
        NIGHT_DIR,
        action="apply",
        do_init=do_init,
        var_file=_tfvars_file(),
        extra_env=clerk_terraform_env(controller),
    )
    if code != 0:
        return code
    outputs = terraform_outputs(NIGHT_DIR)
    ip, hostname, _bucket, instance_id = require_aws_outputs(outputs)
    region = _night_region(tfvars)
    if not wait_for_ssm(instance_id, region):
        return 1
    if not point_dns_at_game_night(tfvars, ip, dry_run=False):
        return 1
    if not _dns_ready(tfvars, hostname=hostname, public_ip=ip, dry_run=False):
        return 1
    if not wait_for_cloud_init(instance_id, region, require_success=True):
        return 1
    print(f"Game night is up. Share {https_origin(hostname)}")
    print(f"Image: {output_value(outputs, 'app_image')}")
    print("When the night is over: PYTHONPATH=src python3 -m dutch_blitz_host down")
    return 0


def describe_instance_state(
    instance_id: str, region: str, *, run: Any = subprocess.run
) -> tuple[str | None, bool]:
    """Read one instance's state. A missing AWS CLI is "could not tell"."""
    if shutil.which("aws") is None:
        return None, True
    completed = run(
        describe_instances_argv(instance_id, region),
        text=True,
        capture_output=True,
        check=False,
    )
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    return parse_describe_instances(stdout, stderr, completed.returncode)


def game_instance_from_state(tf_dir: Path = NIGHT_DIR) -> tuple[StateGameInstance | None, bool]:
    """Read ``aws_instance.game`` from ``terraform show -json``.

    Returns ``(instance, read_failed)``. ``(None, False)`` means state
    was read and the resource is absent. The JSON is not printed: user
    data in that document contains the Clerk keys.
    """
    terraform = shutil.which("terraform")
    if not terraform:
        return None, True
    try:
        raw = subprocess.check_output(
            [terraform, "show", "-json"],
            cwd=str(tf_dir),
            text=True,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError:
        return None, True
    try:
        document = json.loads(raw)
    except json.JSONDecodeError:
        return None, True
    return parse_game_instance_show(document), False


def find_instances_by_tag(
    region: str, *, run: Any = subprocess.run
) -> tuple[list[LiveInstance], bool]:
    """DescribeInstances for ``Project=dutch-blitz``.

    Returns ``(instances, describe_failed)``. A missing AWS CLI is a
    failure, not an empty night. The Name tag is applied later, and only
    to choose among more than one running instance.
    """
    if shutil.which("aws") is None:
        return [], True
    completed = run(
        describe_tagged_game_instances_argv(region),
        text=True,
        capture_output=True,
        check=False,
    )
    return parse_described_instances(
        completed.stdout or "",
        completed.stderr or "",
        completed.returncode,
    )


def _night_region(tfvars: dict[str, str]) -> str:
    return tfvars.get("aws_region", "").strip() or "us-east-2"


def _describe_known_instance(
    instance_id: str,
    region: str,
    *,
    prefix: str,
) -> FinalBackup:
    """Describe one id and decide whether SSM still has somewhere to go.

    ``prefix`` is empty for a normal id, or ``"tainted "`` when state
    marked the object tainted. The id is enough. SSM does not need a
    public address. A missing address used to block the SSH backup.
    """
    if not valid_region(region):
        return FinalBackup(
            False,
            "aws_region is not a region name; trying the SSM backup",
            instance_id,
        )
    state, failed = describe_instance_state(instance_id, region)
    if should_skip_backup(state, describe_failed=failed):
        label = state or "missing"
        return FinalBackup(True, f"{instance_id} is {label}")
    if failed:
        return FinalBackup(
            False,
            "could not describe the instance; trying the SSM backup",
            instance_id,
        )
    noun = f"{prefix}instance"
    return FinalBackup(False, f"{noun} is {state}", instance_id)


def _backup_without_output_id(tfvars: dict[str, str]) -> FinalBackup:
    """Outputs have no instance id. State or the Project tag may still name one.

    An empty state really is an empty night: skip the backup and destroy.
    A tainted or un-id'd ``aws_instance.game`` is not empty. Find the
    instance and back it up over SSM. A describe failure is not proof it
    is gone.
    """
    state_instance, state_failed = game_instance_from_state()
    region = _night_region(tfvars)
    if state_instance is not None and state_instance.instance_id:
        prefix = "tainted " if state_instance.tainted else ""
        return _describe_known_instance(
            state_instance.instance_id,
            region,
            prefix=prefix,
        )

    if state_instance is None and not state_failed:
        return FinalBackup(True, "Terraform state has no instance id")

    if state_instance is not None and state_instance.tainted:
        why = "tainted instance has no id"
    elif state_instance is not None:
        why = "instance in state has no id"
    else:
        why = "Terraform state could not be read"
    if not valid_region(region):
        return FinalBackup(
            False,
            f"{why}; aws_region is not a region name. "
            "The final backup was not uploaded, and the instance was left up.",
            refuse=True,
        )
    name_tag = game_name_tag(tfvars.get("name_prefix", ""))
    tagged, tag_failed = find_instances_by_tag(region)
    if tag_failed:
        return FinalBackup(
            False,
            f"{why}; could not describe instances by tag. "
            "The final backup was not uploaded, and the instance was left up.",
            refuse=True,
        )
    choice = pick_tagged_instance(tagged, name_tag=name_tag)
    if choice.ambiguous:
        return FinalBackup(
            False,
            f"{why}. More than one running instance is tagged "
            f"Project={PROJECT_TAG_VALUE}. "
            "The final backup was not uploaded, and the instance was left up.",
            refuse=True,
        )
    if choice.instance is None:
        if state_failed:
            return FinalBackup(
                False,
                "Terraform state could not be read, and no running instance is tagged "
                f"Project={PROJECT_TAG_VALUE}. "
                "The final backup was not uploaded, and the instance was left up.",
                refuse=True,
            )
        return FinalBackup(
            True,
            f"{why}, and no running instance is tagged Project={PROJECT_TAG_VALUE}",
        )
    return FinalBackup(
        False,
        f"{why}; {choice.instance.instance_id} is {choice.instance.state}, "
        f"found by tag Project={PROJECT_TAG_VALUE}",
        choice.instance.instance_id,
    )


def instance_already_gone(tfvars: dict[str, str]) -> FinalBackup:
    """Whether ``down`` should skip the backup because the host already terminated.

    ``skip`` is false when describe fails or the id looks wrong. Those
    cases still try SSM, so a blip does not destroy a night whose latest
    scores never reached S3.

    No id in the outputs is not, by itself, proof the instance is gone.
    A tainted or un-id'd ``aws_instance.game`` is looked up in state and
    then by tag before the backup is skipped.
    """
    try:
        outputs = terraform_outputs(NIGHT_DIR)
    except subprocess.CalledProcessError:
        outputs = {}
    instance_id = output_value(outputs, "instance_id")
    if instance_id and not valid_instance_id(instance_id):
        return FinalBackup(
            False,
            f"instance id {instance_id!r} is unexpected. "
            "The final backup was not uploaded, and the instance was left up.",
            refuse=True,
        )
    if not instance_id:
        return _backup_without_output_id(tfvars)
    return _describe_known_instance(instance_id, _night_region(tfvars), prefix="")


def cmd_destroy(*, dry_run: bool, skip_backup: bool, do_init: bool) -> int:
    print(f"The backup bucket stack ({BACKUP_STACK}) is not destroyed.")
    print("The instance role and the idle SNS topic (terraform/game-role) are not destroyed.")
    if dry_run:
        steps = destroy_plan(skip_backup=skip_backup)
        print("Destroy plan:", ", ".join(steps))
        print(
            "If the instance already terminated itself, down skips the backup "
            "and still restores the blitz DNS record to the homelab tunnel."
        )
        restore_dns_to_homelab(load_tfvars(), dry_run=True)
        print(
            "If state has a tainted or un-id'd instance, down looks it up by the "
            "Project=dutch-blitz tag and still uploads the final snapshot over SSM."
        )
        print("Dry run only; nothing was destroyed.")
        return 0
    tfvars = load_tfvars()
    if not aws_enabled(tfvars):
        print("enable_aws is false. There is no game-night instance to destroy.")
        return 0
    gone = False
    if not skip_backup:
        # A new machine, including a GitHub runner, has no .terraform
        # directory. terraform output and terraform show both fail until
        # the S3 backend is initialized, and that failure is reported as
        # "Terraform state could not be read" even when up already wrote
        # the state. The working directory is this night stack. Init
        # here, then read. The destroy below inits again.
        code = _init_terraform(NIGHT_DIR, var_file=_tfvars_file(), do_init=do_init)
        if code != 0:
            return code
        plan = instance_already_gone(tfvars)
        if plan.refuse:
            print(plan.detail, file=sys.stderr)
            return 1
        gone = plan.skip
        if gone:
            print(
                f"The instance is already gone ({plan.detail}). Skipping the backup. "
                "The on-server shutdown uploads a snapshot before it powers off. "
                "DNS and Terraform state are still removed."
            )
        else:
            print(f"{plan.detail}. Uploading a final snapshot.")
            code = cmd_backup(
                dry_run=False,
                instance_id=plan.instance_id,
                region=_night_region(tfvars),
            )
            if code != 0:
                print(
                    "Final backup failed, so the instance was left up. "
                    "Fix SSM or S3, or re-run with --skip-backup when the host "
                    "is already gone or the server never finished booting.",
                    file=sys.stderr,
                )
                return code
    steps = destroy_plan(skip_backup=skip_backup, instance_gone=gone)
    print("Destroy plan:", ", ".join(steps))
    code = cmd_terraform(NIGHT_DIR, action="destroy", do_init=do_init, var_file=_tfvars_file())
    if code != 0:
        print(
            "Terraform destroy failed. The blitz DNS record was left as it is, "
            "so it still points at the game-night host if one was set.",
            file=sys.stderr,
        )
        return code
    # The instance is gone. Put blitz back on the homelab tunnel.
    if not restore_dns_to_homelab(tfvars, dry_run=False):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "up":
        return cmd_up(do_init=args.init)
    if args.command == "status":
        return cmd_status(do_init=args.init)
    if args.command == "apply":
        return cmd_terraform(
            NIGHT_DIR,
            action="plan" if args.dry_run else "apply",
            do_init=args.init,
            var_file=_tfvars_file(),
            extra_env=night_terraform_env(),
        )
    if args.command == "backup-apply":
        return cmd_terraform(
            BACKUP_DIR,
            action="plan" if args.dry_run else "apply",
            do_init=args.init,
            var_file=_tfvars_file(),
        )
    if args.command == "configure":
        return cmd_configure(dry_run=args.dry_run)
    if args.command == "backup":
        return cmd_backup(dry_run=args.dry_run)
    if args.command == "dns":
        return cmd_dns(args.target, dry_run=args.dry_run)
    if args.command in {"destroy", "down"}:
        return cmd_destroy(
            dry_run=args.dry_run,
            skip_backup=args.skip_backup,
            do_init=args.init,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
