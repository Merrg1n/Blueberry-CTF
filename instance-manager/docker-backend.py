import docker
from psycopg_pool import ConnectionPool
from psycopg.rows import dict_row
import dotenv
import os
import json
import hashlib
from traceback import format_exc
from time import sleep
from rich import print
from random import shuffle
from Cryptodome.Cipher import AES
import struct
import subprocess
import shutil
from copy import deepcopy
from pathlib import Path

dotenv.load_dotenv()

container_name_prefix = None
db_pool = None
client = None
problems_root = Path(os.getenv("PROBLEMS_ROOT", "/problems")).resolve()
state_root = Path(os.getenv("INSTANCE_STATE_ROOT", "/app/.instances"))
manager_label = "blueberry.manager"
instance_label = "blueberry.instance"

port_start = int(os.getenv("INSTANCE_PORT_START", "25000"))
port_end = int(os.getenv("INSTANCE_PORT_END", "26000"))
if port_end <= port_start:
    raise ValueError("INSTANCE_PORT_END must be greater than INSTANCE_PORT_START")
avaliable_ports = list(range(port_start, port_end))
shuffle(avaliable_ports)


def get_port_from_pool():
    if not avaliable_ports:
        raise RuntimeError("No available instance ports")
    p = avaliable_ports.pop(0)
    print(f"Get port number {p} from pool")
    return p


def put_port_to_pool(p):
    p = int(p)
    if not port_start <= p < port_end or p in avaliable_ports:
        return
    print(f"Put port number {p} to pool")
    avaliable_ports.append(p)


def instance_name(pid, uid):
    return f"{container_name_prefix}-u{uid}-p{pid}"


def instance_labels(name):
    return {manager_label: container_name_prefix, instance_label: name}


def ensure_instance_absent(name):
    if client.containers.list(all=True, filters={"label": f"{instance_label}={name}"}):
        raise RuntimeError(f"Instance already exists: {name}")
    if client.networks.list(filters={"label": f"{instance_label}={name}"}):
        raise RuntimeError(f"Instance already exists: {name}")
    if client.volumes.list(filters={"label": f"{instance_label}={name}"}):
        raise RuntimeError(f"Instance already exists: {name}")
    try:
        client.containers.get(name)
    except docker.errors.NotFound:
        return
    raise RuntimeError(f"Instance already exists: {name}")


def destroy_instance(pid, uid):
    name = instance_name(pid, uid)
    directory = state_root / name
    manifest = directory / "compose.json"
    ports = set()
    if manifest.exists():
        try:
            document = json.loads(manifest.read_text(encoding="utf-8"))
            ports.update(int(port["published"]) for service in document["services"].values() for port in service.get("ports", []))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    containers = client.containers.list(all=True, filters={"label": f"{instance_label}={name}"})
    try:
        single = client.containers.get(name)
        if all(c.id != single.id for c in containers):
            containers.append(single)
    except docker.errors.NotFound:
        pass
    errors = []
    for c in containers:
        try:
            c.reload()
            for bindings in (c.ports or {}).values():
                for binding in bindings or []:
                    ports.add(int(binding["HostPort"]))
            c.remove(v=True, force=True)
        except docker.errors.NotFound:
            pass
        except Exception as error:
            errors.append(error)
    for network in client.networks.list(filters={"label": f"{instance_label}={name}"}):
        try:
            network.remove()
        except docker.errors.NotFound:
            pass
        except Exception as error:
            errors.append(error)
    for volume in client.volumes.list(filters={"label": f"{instance_label}={name}"}):
        try:
            volume.remove(force=True)
        except docker.errors.NotFound:
            pass
        except Exception as error:
            errors.append(error)
    if errors:
        raise RuntimeError(f"Failed to remove all resources for {name}") from errors[0]
    for port in ports:
        put_port_to_pool(port)
    if directory.exists():
        shutil.rmtree(directory)


def compose_command(arguments, *, environment=None, cwd=None):
    docker_environment = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "DOCKER_API_VERSION")
        if key in os.environ
    }
    result = subprocess.run(
        ["docker", "compose", *arguments],
        env={**docker_environment, **(environment or {})},
        cwd=cwd, capture_output=True, text=True,
        timeout=int(os.getenv("INSTANCE_COMPOSE_TIMEOUT", "240")),
    )
    if result.returncode:
        raise RuntimeError(f"Docker Compose failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout


def host_bind_path(source):
    source = Path(source)
    if not source.is_relative_to(problems_root):
        return str(source)
    try:
        manager = client.containers.get(os.getenv("HOSTNAME", ""))
    except docker.errors.NotFound:
        return str(source)
    for mount in manager.attrs.get("Mounts", []):
        if mount["Destination"] == str(problems_root):
            return str(Path(mount["Source"]) / source.relative_to(problems_root))
    return str(source)


def start_compose(config, pid, uid, environment):
    source = (problems_root / config["compose_file"]).resolve()
    if not source.is_relative_to(problems_root) or not source.is_file():
        raise ValueError("compose_file must be an existing file inside PROBLEMS_ROOT")
    document = json.loads(compose_command(
        ["--project-directory", str(source.parent), "-f", str(source), "config", "--format", "json"],
        environment=environment, cwd=source.parent,
    ))
    name = instance_name(pid, uid)
    ensure_instance_absent(name)
    image_project = document["name"]
    document["name"] = name
    labels = instance_labels(name)
    for kind in ("networks", "volumes"):
        for key, resource in document.get(kind, {}).items():
            if resource.get("external"):
                raise ValueError(f"External {kind} cannot be isolated per instance: {key}")
            if kind == "networks" and resource.get("ipam", {}).get("config"):
                raise ValueError("Use service DNS names and automatic subnets instead of fixed IPAM subnets")
            resource["name"] = f"{name}-{key}"
            resource.setdefault("labels", {}).update(labels)
    for service_name, service in document["services"].items():
        network_mode = service.get("network_mode", "none")
        if network_mode != "none" and not network_mode.startswith("service:"):
            raise ValueError("Services must use instance-local Compose networks")
        for network in service.get("networks", {}).values():
            if network and ("ipv4_address" in network or "ipv6_address" in network):
                raise ValueError("Use service DNS names instead of static container IPs")
        service.pop("container_name", None)
        service.setdefault("labels", {}).update(labels)
        if "image" not in service:
            service["image"] = f"{image_project}-{service_name}"
        limits = service.setdefault("deploy", {}).setdefault("resources", {}).setdefault("limits", {})
        if not any(key in service for key in ("cpus", "cpu_quota", "cpu_count")):
            limits.setdefault("cpus", "0.25")
        if "mem_limit" not in service:
            limits.setdefault("memory", "256M")
        declared = service.get("environment", {})
        declared.update({key: value for key, value in environment.items() if key in declared})
        if declared:
            service["environment"] = declared
        for volume in service.get("volumes", []):
            if volume["type"] == "bind":
                volume["source"] = host_bind_path(volume["source"])
    allocated = []
    directory = state_root / name
    try:
        for service in document["services"].values():
            for port in service.get("ports", []):
                port["published"] = str(get_port_from_pool())
                allocated.append(int(port["published"]))
                port.setdefault("host_ip", "0.0.0.0")
        if not allocated:
            raise ValueError("Compose must publish at least one entry port")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        manifest = directory / "compose.json"
        manifest.write_text(json.dumps(document), encoding="utf-8")
        compose_command([
            "--project-name", name, "-f", str(manifest), "up", "--detach",
            "--no-build", "--pull", "never", "--wait", "--wait-timeout",
            os.getenv("INSTANCE_START_TIMEOUT", "180"),
        ])
    except Exception:
        try:
            destroy_instance(pid, uid)
        except Exception:
            print(format_exc())
        else:
            for port in allocated:
                put_port_to_pool(port)
        raise
    return " , ".join(f"platform_ip:{port}" for port in allocated)


def start_container(config, pid, uid, environment=None):
    config = deepcopy(config)
    environment = environment or {}
    if "compose_file" in config:
        return start_compose(config, pid, uid, environment)
    ensure_instance_absent(instance_name(pid, uid))
    configured_environment = config.get("environment", {})
    if isinstance(configured_environment, list):
        configured_environment = dict(item.split("=", 1) if "=" in item else (item, None) for item in configured_environment)
    config["environment"] = {**configured_environment, **environment}
    config["name"] = f"{container_name_prefix}-u{uid}-p{pid}"
    config["detach"] = True
    config["labels"] = {**config.get("labels", {}), **instance_labels(config["name"])}

    image_name = config["image"]

    if "ports" in config:
        print("ports from config:", config["ports"])
        exposed_port = config["ports"]
        config.pop("ports")
    elif "port" in config:
        print("port from config:", config["port"])
        exposed_port = [config["port"]]
        config.pop("port")
    else:
        img = client.images.get(image_name)
        image_config = img.attrs.get("Config") or img.attrs.get("ContainerConfig") or {}
        exposed_port = list(image_config.get("ExposedPorts") or {})

    print('ports:', exposed_port)

    port_map = {}
    try:
        for port in exposed_port:
            port_map[port] = get_port_from_pool()
        config["ports"] = port_map
        config.setdefault("cpu_quota", 25000)
        config.setdefault("cpu_period", 100000)
        c = client.containers.run(**config)
        c.reload()
    except Exception:
        try:
            destroy_instance(pid, uid)
        except Exception:
            print(format_exc())
        else:
            for port in port_map.values():
                put_port_to_pool(port)
        raise

    remote = ' , '.join(f"platform_ip:{p}" for p in port_map.values())
    print("remote", remote)

    return remote


def start_shared_instance(pid):
    with db_pool.connection() as conn:
        prob_info = conn.execute(
            "SELECT * FROM problem WHERE id = %s", [pid]
        ).fetchone()

    remote = start_container(json.loads(prob_info["docker_config"]), pid, "shared")

    with db_pool.connection() as conn:
        conn.execute(
            "INSERT INTO instance(problem_id, status, connection_info, start_time, end_time) VALUES (%s, 'running', %s, current_timestamp(0), '2099-01-01')",
            [pid, remote],
        )

def gen_flag(tid, uid):
    engine = AES.new(os.getenv("FLAG_GEN_KEY").encode(), AES.MODE_ECB)
    plaintext = b'BerryCTF' + struct.pack('II', uid, tid)
    ciphertext = engine.encrypt(plaintext)

    return 'flag{' + ciphertext.hex() + '}'


def init():
    filters = {"label": f"{manager_label}={container_name_prefix}"}
    for container in client.containers.list(all=True, filters=filters):
        container.remove(v=True, force=True)
    for collection in (client.networks, client.volumes):
        for resource in collection.list(filters=filters):
            resource.remove()
    if state_root.exists():
        for directory in state_root.glob(f"{container_name_prefix}-u*-p*"):
            shutil.rmtree(directory)
    avaliable_ports[:] = range(port_start, port_end)
    shuffle(avaliable_ports)
    c_list = client.containers.list(all=True)

    for c in c_list:
        name = c.name

        if name.startswith(container_name_prefix):
            print(f"[red]- destroy {name}[/red]")
            c.remove(v=True, force=True)

    with db_pool.connection() as conn:
        conn.execute(
            "UPDATE instance SET status = 'destroyed', end_time = current_timestamp(0) WHERE status = 'running'"
        )
        conn.execute(
            "UPDATE instance SET status = 'failed', message = 'Instance manager restart' WHERE status = 'pending'"
        )

        probs = conn.execute(
            "SELECT id FROM problem WHERE instance_type = 'shared'"
        ).fetchall()

    for p in probs:
        start_shared_instance(p["id"])


def handle_launch_request():
    with db_pool.connection() as conn:
        reqs = list(
            conn.execute("SELECT * FROM instance WHERE status = 'pending' limit 1")
        )

    for r in reqs:
        try:
            pid = r["problem_id"]
            uid = r["user_id"]

            with db_pool.connection() as conn:
                config = json.loads(
                    conn.execute(
                        "SELECT docker_config FROM problem WHERE id = %s", [pid]
                    ).fetchone()["docker_config"]
                )
                tasks = conn.execute(
                    "SELECT * FROM view_task_in_problem WHERE problem_id = %s", [pid]
                ).fetchall()

            environment = {
                f'FLAG{x["task_order"]}': gen_flag(x["task_id"], uid) for x in tasks
            }
            remote = start_container(config, pid, uid, environment)
        except Exception:
            err = format_exc()
            print(err)

            with db_pool.connection() as conn:
                conn.execute(
                    "UPDATE instance SET status = 'failed', message = %s WHERE id = %s",
                    [err, r["id"]],
                )
        else:
            with db_pool.connection() as conn:
                conn.execute(
                    "UPDATE instance SET status = 'running', connection_info = %s, start_time=current_timestamp(0), end_time=current_timestamp(0) + interval '2 hours' WHERE id = %s",
                    [remote, r["id"]],
                )


def destroy_outdated():
    with db_pool.connection() as conn:
        reqs = list(
            conn.execute(
                "SELECT * FROM instance WHERE status = 'running' AND end_time < current_timestamp(0)"
            )
        )

    for r in reqs:
        pid = r["problem_id"]
        uid = r["user_id"]

        try:
            destroy_instance(pid, uid)
        except Exception:
            print(format_exc())
            continue

        with db_pool.connection() as conn:
            conn.execute(
                "UPDATE instance SET status = 'destroyed' WHERE id = %s", [r["id"]]
            )


if __name__ == "__main__":
    container_name_prefix = 'bbctf-' + hashlib.md5(os.environ["PGSQL_URI"].encode()).hexdigest()[:10]
    db_pool = ConnectionPool(os.environ["PGSQL_URI"], min_size=1, kwargs={"row_factory": dict_row})
    client = docker.from_env()
    init()

    while True:
        handle_launch_request()
        destroy_outdated()

        sleep(1)
