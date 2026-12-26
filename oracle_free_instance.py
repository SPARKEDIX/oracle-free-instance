#!/usr/bin/env python3
"""Oracle Cloud Always Free instance auto-retry script.

Kya karta hai:
- "Out of host capacity" aane par rukta nahi, har retry interval ke baad phir try karta hai.
- Saari config .env / environment variables se aati hai (code me koi key hardcoded nahi).
- Agar subnet OCID nahi diya, to khud VCN + public subnet + Internet Gateway + security rules bana leta hai.
- Agar SSH public key nahi diya, to khud keypair bana ke oracle_ssh_key.pem me save karta hai.
- Instance ban jaane par details JSON file me save karta hai aur optional Telegram/Discord notification bhejta hai.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

# .env load karo (agar exist kare). Botkeep.cloud par env vars pehle se set hote hain.
# override=False isliye hai taki platform ke env vars overwrite na ho.
load_dotenv(override=False)

import oci  # noqa: E402
from oci.exceptions import ClientError, RequestException, ServiceError  # noqa: E402


log = logging.getLogger("oracle-free-instance")

CAPACITY_ERROR_CODE = "OutOfHostCapacity"


class ConfigError(RuntimeError):
    """Configuration galat ya missing hai."""


# ---------------------------------------------------------------------------
# Env helpers
# ---------------------------------------------------------------------------


def env_str(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value != "" else default


def require_env(name: str) -> str:
    value = env_str(name)
    if not value:
        raise ConfigError(
            f"Required env var missing hai: {name}. "
            "Ise .env / botkeep.cloud environment variables me add karo."
        )
    return value


def env_int(name: str, default: int) -> int:
    raw = env_str(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} ek integer hona chahiye, mila: {raw!r}") from exc


def env_bool(name: str, default: bool) -> bool:
    raw = env_str(name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "y", "on"):
        return True
    if raw in ("0", "false", "no", "n", "off"):
        return False
    raise ConfigError(f"{name} true/false hona chahiye, mila: {raw!r}")


def configure_logging() -> None:
    level_name = env_str("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


# ---------------------------------------------------------------------------
# Credentials / settings
# ---------------------------------------------------------------------------


def load_private_key() -> str:
    b64 = env_str("OCI_PRIVATE_KEY_B64")
    raw = env_str("OCI_PRIVATE_KEY")
    key_path = env_str("OCI_PRIVATE_KEY_PATH")

    if b64:
        try:
            pem = base64.b64decode("".join(b64.split())).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise ConfigError("OCI_PRIVATE_KEY_B64 valid base64 nahi hai.") from exc
    elif raw:
        pem = raw
        # Single-line PEM with escaped newlines support
        if "\\n" in pem:
            pem = pem.replace("\\n", "\n")
        if "BEGIN" not in pem:
            # Shayad user ne base64 paste kar diya ho
            try:
                pem = base64.b64decode(pem).decode("utf-8")
            except Exception:
                pass
    elif key_path:
        p = Path(key_path).expanduser()
        if not p.exists():
            raise ConfigError(f"OCI_PRIVATE_KEY_PATH file nahi mili: {p}")
        pem = p.read_text(encoding="utf-8")
    else:
        raise ConfigError(
            "Private key missing hai. OCI_PRIVATE_KEY_B64 (recommended) ya OCI_PRIVATE_KEY set karo."
        )

    pem = pem.replace("\r\n", "\n").strip()
    if "BEGIN" not in pem or "PRIVATE KEY" not in pem:
        raise ConfigError(
            "Private key valid PEM nahi lag rahi. OCI_PRIVATE_KEY_B64 me private-key.pem ka base64 daalo."
        )
    return pem + "\n"


def build_oci_config() -> dict[str, str]:
    return {
        "user": require_env("OCI_USER_OCID"),
        "tenancy": require_env("OCI_TENANCY_OCID"),
        "fingerprint": require_env("OCI_FINGERPRINT"),
        "region": require_env("OCI_REGION"),
        "key_content": load_private_key(),
    }


@dataclass
class Settings:
    config: dict[str, str]
    region: str
    tenancy_ocid: str
    compartment_ocid: str
    subnet_ocid: str
    ad_override: str
    image_ocid: str
    image_os: str
    image_versions: list[str]
    shape: str
    ocpus: int
    memory_gb: int
    boot_volume_gb: int
    display_name: str
    hostname: str
    ssh_public_key: str
    ssh_key_path: Path
    assign_public_ip: bool
    check_existing: bool
    retry_interval: int
    retry_jitter: int
    max_attempts: int
    state_file: Path
    vcn_name: str
    subnet_name: str
    igw_name: str
    vcn_cidr: str
    subnet_cidr: str
    ingress_cidr: str
    ingress_ports: list[str]
    instance_wait_seconds: int
    telegram_bot_token: str
    telegram_chat_id: str
    discord_webhook_url: str


def parse_ingress_ports(raw: str) -> list[str]:
    raw = raw.strip()
    if not raw:
        return ["22"]
    if raw.lower() == "all":
        return ["all"]
    ports: list[str] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if part.lower() == "all":
            raise ConfigError("OCI_INGRESS_TCP_PORTS me ya 'all' likho ya ports (e.g. 22,80,443).")
        try:
            port = int(part)
        except ValueError as exc:
            raise ConfigError(f"OCI_INGRESS_TCP_PORTS me invalid port hai: {part!r}") from exc
        if not (1 <= port <= 65535):
            raise ConfigError(f"OCI_INGRESS_TCP_PORTS port 1-65535 ke beech hona chahiye: {port}")
        if str(port) not in ports:
            ports.append(str(port))
    if not ports:
        return ["22"]
    return ports


def load_settings() -> Settings:
    cfg = build_oci_config()
    tenancy = cfg["tenancy"]

    shape = env_str("OCI_SHAPE", "VM.Standard.A1.Flex")
    ocpus = env_int("OCI_OCPUS", 2)
    memory_gb = env_int("OCI_MEMORY_GB", 12)
    if ".Flex" in shape and (ocpus <= 0 or memory_gb <= 0):
        raise ConfigError("Flex shape ke liye OCI_OCPUS aur OCI_MEMORY_GB positive hone chahiye.")
    if shape == "VM.Standard.A1.Flex" and (ocpus > 2 or memory_gb > 12):
        log.warning(
            "OCI_OCPUS=%s / OCI_MEMORY_GB=%s current Always Free A1 limit (2 OCPU / 12 GB) se zyada hai; "
            "Always Free me fit nahi hoga / billable ho sakta hai.",
            ocpus,
            memory_gb,
        )

    retry_interval = env_int("OCI_RETRY_INTERVAL_SECONDS", 60)
    retry_jitter = env_int("OCI_RETRY_JITTER_SECONDS", 15)
    if retry_interval < 1:
        raise ConfigError("OCI_RETRY_INTERVAL_SECONDS kam se kam 1 hona chahiye.")
    if retry_jitter < 0:
        raise ConfigError("OCI_RETRY_JITTER_SECONDS negative nahi ho sakta.")
    if retry_interval < 20:
        log.warning(
            "OCI_RETRY_INTERVAL_SECONDS=%s bahut kam hai; Oracle API rate-limit kar sakta hai. 40-90 recommended hai.",
            retry_interval,
        )

    versions = [v.strip() for v in env_str("OCI_IMAGE_OS_VERSIONS", "24.04,22.04").split(",") if v.strip()]

    hostname = env_str("OCI_HOSTNAME", "free-instance")
    if len(hostname) > 15:
        raise ConfigError("OCI_HOSTNAME max 15 characters ka hona chahiye (e.g. free-instance).")
    if hostname.endswith("-") or not hostname[0].isalpha() or not all(
        ch.isalnum() or ch == "-" for ch in hostname
    ):
        raise ConfigError(
            "OCI_HOSTNAME letter se start ho, sirf letters/numbers/hyphens ho, aur hyphen par end na ho."
        )

    return Settings(
        config=cfg,
        region=cfg["region"],
        tenancy_ocid=tenancy,
        compartment_ocid=env_str("OCI_COMPARTMENT_OCID", tenancy),
        subnet_ocid=env_str("OCI_SUBNET_OCID"),
        ad_override=env_str("OCI_AVAILABILITY_DOMAIN"),
        image_ocid=env_str("OCI_IMAGE_OCID"),
        image_os=env_str("OCI_IMAGE_OPERATING_SYSTEM", "Canonical Ubuntu"),
        image_versions=versions,
        shape=shape,
        ocpus=ocpus,
        memory_gb=memory_gb,
        boot_volume_gb=env_int("OCI_BOOT_VOLUME_GB", 50),
        display_name=env_str("OCI_DISPLAY_NAME", "oracle-free-instance"),
        hostname=hostname,
        ssh_public_key=env_str("OCI_SSH_PUBLIC_KEY"),
        ssh_key_path=Path(env_str("OCI_SSH_KEY_PATH", "oracle_ssh_key.pem")).expanduser(),
        assign_public_ip=env_bool("OCI_ASSIGN_PUBLIC_IP", True),
        check_existing=env_bool("OCI_CHECK_EXISTING", True),
        retry_interval=retry_interval,
        retry_jitter=retry_jitter,
        max_attempts=env_int("OCI_MAX_ATTEMPTS", 0),
        state_file=Path(env_str("OCI_STATE_FILE", "oracle_instance.json")).expanduser(),
        vcn_name=env_str("OCI_VCN_NAME", "oracle-free-instance-vcn"),
        subnet_name=env_str("OCI_SUBNET_NAME", "oracle-free-instance-subnet"),
        igw_name=env_str("OCI_IGW_NAME", "oracle-free-instance-igw"),
        vcn_cidr=env_str("OCI_VCN_CIDR", "10.0.0.0/16"),
        subnet_cidr=env_str("OCI_SUBNET_CIDR", "10.0.0.0/24"),
        ingress_cidr=env_str("OCI_INGRESS_CIDR", "0.0.0.0/0"),
        ingress_ports=parse_ingress_ports(env_str("OCI_INGRESS_TCP_PORTS", "22")),
        instance_wait_seconds=env_int("OCI_INSTANCE_WAIT_SECONDS", 240),
        telegram_bot_token=env_str("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=env_str("TELEGRAM_CHAT_ID"),
        discord_webhook_url=env_str("DISCORD_WEBHOOK_URL"),
    )


# ---------------------------------------------------------------------------
# OCI helpers
# ---------------------------------------------------------------------------


def find_existing_instance(compute_client: Any, compartment_id: str, display_name: str) -> Optional[Any]:
    """Same display_name wali koi non-terminated instance pehle se hai kya?"""
    try:
        instances = compute_client.list_instances(
            compartment_id, display_name=display_name
        ).data
    except ServiceError as exc:
        log.warning(
            "Existing instance check nahi hua (%s %s): %s - continue kar rahe hain.",
            exc.code,
            getattr(exc, "status", ""),
            exc.message,
        )
        return None
    for instance in instances:
        if getattr(instance, "display_name", None) != display_name:
            continue
        state = (getattr(instance, "lifecycle_state", "") or "").upper()
        if state not in ("TERMINATED", "TERMINATING"):
            return instance
    return None


def wait_for_lifecycle(
    getter: Any,
    what: str,
    timeout: int = 300,
    interval: int = 5,
    target_states: tuple[str, ...] = ("AVAILABLE",),
    fail_states: tuple[str, ...] = ("FAILED", "TERMINATED"),
) -> Any:
    """Poll OCI resource until it reaches one of target_states."""
    deadline = time.monotonic() + timeout
    last_state = "UNKNOWN"
    while True:
        data = getter().data
        last_state = (getattr(data, "lifecycle_state", "") or "UNKNOWN").upper()
        if last_state in target_states:
            return data
        if last_state in fail_states:
            raise RuntimeError(f"{what} {last_state} state me chala gaya.")
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"{what} {timeout}s me {target_states} state me nahi aaya (last state: {last_state})."
            )
        time.sleep(interval)


def resolve_availability_domains(identity_client: Any, tenancy_ocid: str, override: str) -> list[str]:
    if override:
        log.info("Availability domain (env se): %s", override)
        return [override]
    try:
        ads = [ad.name for ad in identity_client.list_availability_domains(tenancy_ocid).data]
    except ServiceError as exc:
        raise ConfigError(
            f"Availability domains list nahi ho paye ({exc.status} {exc.code}): {exc.message}. "
            "Credentials / region check karo, ya OCI_AVAILABILITY_DOMAIN manually set karo."
        ) from exc
    if not ads:
        raise ConfigError("Is region me koi availability domain nahi mila.")
    log.info("Availability domains: %s", ", ".join(ads))
    return ads


def ssh_user_for(image_label: str) -> str:
    label = image_label.lower()
    if "ubuntu" in label:
        return "ubuntu"
    if "oracle linux" in label or "oracle-linux" in label:
        return "opc"
    if "debian" in label:
        return "debian"
    return "opc"


def resolve_image(
    compute_client: Any,
    compartment_id: str,
    shape: str,
    override_ocid: str,
    os_name: str,
    versions: list[str],
) -> tuple[str, str, str]:
    """Return (image_ocid, image_label, ssh_username)."""
    if override_ocid:
        try:
            image = compute_client.get_image(override_ocid).data
        except ServiceError as exc:
            raise ConfigError(
                f"OCI_IMAGE_OCID galat hai ya access nahi hai ({exc.status} {exc.code}): {exc.message}"
            ) from exc
        label = f"{image.operating_system} {image.operating_system_version}".strip()
        log.info("Image (env se): %s [%s]", image.display_name, image.id)
        return image.id, label, ssh_user_for(label)

    candidates: list[tuple[str, str]] = [(os_name, v) for v in versions if v]
    if os_name.lower() != "oracle linux":
        candidates += [("Oracle Linux", "9"), ("Oracle Linux", "8")]

    for os_candidate, version in candidates:
        try:
            images = compute_client.list_images(
                compartment_id=compartment_id,
                operating_system=os_candidate,
                operating_system_version=version,
                shape=shape,
                sort_by="TIMECREATED",
                sort_order="DESC",
            ).data
        except ServiceError as exc:
            log.warning(
                "Image lookup fail (%s %s): %s %s", os_candidate, version, exc.code, exc.message
            )
            continue
        if images:
            image = images[0]
            label = f"{image.operating_system} {image.operating_system_version}".strip()
            log.info("Image mil gayi: %s [%s]", image.display_name, image.id)
            return image.id, label, ssh_user_for(label)

    raise ConfigError(
        f"{shape} ke liye compatible image nahi mili. "
        ".env me OCI_IMAGE_OCID manually set karo."
    )


def _ensure_ingress_rules(settings: Settings, sec_list: Any) -> tuple[list[Any], list[Any], bool]:
    ingress = list(sec_list.ingress_security_rules or [])
    egress = list(sec_list.egress_security_rules or [])
    changed = False

    # Outbound internet (egress all) ensure karo
    has_egress_all = any(
        getattr(rule, "destination", None) == "0.0.0.0/0"
        and (getattr(rule, "protocol", "") or "").lower() == "all"
        for rule in egress
    )
    if not has_egress_all:
        egress.append(
            oci.core.models.EgressSecurityRule(
                destination="0.0.0.0/0",
                destination_type="CIDR_BLOCK",
                protocol="all",
                is_stateless=False,
            )
        )
        changed = True

    # Inbound rules (default: SSH port 22)
    if "all" in settings.ingress_ports:
        already = any(
            (getattr(r, "protocol", "") or "").lower() == "all"
            and getattr(r, "source", None) == settings.ingress_cidr
            for r in ingress
        )
        if not already:
            ingress.append(
                oci.core.models.IngressSecurityRule(
                    source=settings.ingress_cidr,
                    source_type="CIDR_BLOCK",
                    protocol="all",
                    is_stateless=False,
                )
            )
            changed = True
    else:
        for port_str in settings.ingress_ports:
            port = int(port_str)
            already = False
            for r in ingress:
                if (getattr(r, "protocol", "") or "") != "6":
                    continue
                if getattr(r, "source", None) != settings.ingress_cidr:
                    continue
                tcp = getattr(r, "tcp_options", None)
                rng = getattr(tcp, "destination_port_range", None) if tcp else None
                if rng is not None and rng.min <= port <= rng.max:
                    already = True
                    break
            if not already:
                ingress.append(
                    oci.core.models.IngressSecurityRule(
                        source=settings.ingress_cidr,
                        source_type="CIDR_BLOCK",
                        protocol="6",
                        is_stateless=False,
                        tcp_options=oci.core.models.TcpOptions(
                            destination_port_range=oci.core.models.PortRange(min=port, max=port)
                        ),
                    )
                )
                changed = True

    return ingress, egress, changed


def ensure_network(vnet_client: Any, settings: Settings, compartment_id: str) -> str:
    """Existing subnet OCID use karo ya naya public VCN + subnet bana do."""
    if settings.subnet_ocid:
        try:
            subnet = vnet_client.get_subnet(settings.subnet_ocid).data
        except ServiceError as exc:
            raise ConfigError(
                f"OCI_SUBNET_OCID galat hai ya access nahi hai ({exc.status} {exc.code}): {exc.message}"
            ) from exc
        if (getattr(subnet, "lifecycle_state", "") or "").upper() != "AVAILABLE":
            raise ConfigError(f"OCI_SUBNET_OCID wala subnet AVAILABLE nahi hai (state={subnet.lifecycle_state}).")
        if settings.assign_public_ip and getattr(subnet, "prohibit_public_ip_on_vnic", False):
            log.warning(
                "Diya gaya subnet public IP allow nahi karta (prohibit_public_ip_on_vnic=true). "
                "Instance ko public IP nahi milega."
            )
        log.info("Using configured subnet: %s [%s]", subnet.display_name, subnet.id)
        return subnet.id

    # 1) Reuse existing VCN created by this script, warna naya banao
    existing_vcns: list[Any] = []
    try:
        existing_vcns = [
            v
            for v in vnet_client.list_vcns(compartment_id).data
            if v.display_name == settings.vcn_name and v.lifecycle_state == "AVAILABLE"
        ]
    except ServiceError as exc:
        log.warning("VCN list nahi hua (%s): %s", exc.code, exc.message)

    if existing_vcns:
        vcn = existing_vcns[0]
        log.info("Reusing existing VCN: %s [%s]", vcn.display_name, vcn.id)
    else:
        created_vcn = vnet_client.create_vcn(
            oci.core.models.CreateVcnDetails(
                compartment_id=compartment_id,
                cidr_blocks=[settings.vcn_cidr],
                display_name=settings.vcn_name,
                dns_label="freeinstvcn",
            )
        ).data
        vcn = wait_for_lifecycle(lambda: vnet_client.get_vcn(created_vcn.id), "VCN")
        log.info("Naya VCN ban gaya: %s [%s]", vcn.display_name, vcn.id)

    # 2) Internet Gateway (existing reuse ya naya)
    igws = [
        g
        for g in vnet_client.list_internet_gateways(compartment_id, vcn_id=vcn.id).data
        if g.display_name == settings.igw_name
    ]
    if igws:
        igw = igws[0]
    else:
        created_igw = vnet_client.create_internet_gateway(
            oci.core.models.CreateInternetGatewayDetails(
                compartment_id=compartment_id,
                vcn_id=vcn.id,
                display_name=settings.igw_name,
                is_enabled=True,
            )
        ).data
        igw = wait_for_lifecycle(
            lambda: vnet_client.get_internet_gateway(created_igw.id), "Internet Gateway"
        )

    # 3) Default route table me 0.0.0.0/0 -> IGW route
    route_table = vnet_client.get_route_table(vcn.default_route_table_id).data
    rules = list(route_table.route_rules or [])
    has_default_route = any(
        r.destination == "0.0.0.0/0" and getattr(r, "network_entity_id", None) == igw.id
        for r in rules
    )
    if not has_default_route:
        rules = [r for r in rules if r.destination != "0.0.0.0/0"]
        rules.append(
            oci.core.models.RouteRule(
                destination="0.0.0.0/0",
                destination_type="CIDR_BLOCK",
                network_entity_id=igw.id,
            )
        )
        vnet_client.update_route_table(
            route_table.id, oci.core.models.UpdateRouteTableDetails(route_rules=rules)
        )
        wait_for_lifecycle(lambda: vnet_client.get_route_table(route_table.id), "Route Table")
        log.info("Default route (0.0.0.0/0 -> Internet Gateway) set ho gaya.")

    # 4) Default security list: egress all + ingress allowed ports
    sec_list = vnet_client.get_security_list(vcn.default_security_list_id).data
    ingress, egress, changed = _ensure_ingress_rules(settings, sec_list)
    if changed:
        vnet_client.update_security_list(
            sec_list.id,
            oci.core.models.UpdateSecurityListDetails(
                ingress_security_rules=ingress,
                egress_security_rules=egress,
            ),
        )
        wait_for_lifecycle(lambda: vnet_client.get_security_list(sec_list.id), "Security List")
        log.info(
            "Security list updated: allowed TCP ports=%s from %s",
            ",".join(settings.ingress_ports),
            settings.ingress_cidr,
        )

    # 5) Subnet reuse ya naya
    subnets = [
        s
        for s in vnet_client.list_subnets(compartment_id, vcn_id=vcn.id).data
        if s.display_name == settings.subnet_name and s.lifecycle_state == "AVAILABLE"
    ]
    if subnets:
        subnet = subnets[0]
        log.info("Reusing existing subnet: %s [%s]", subnet.display_name, subnet.id)
        return subnet.id

    created_subnet = vnet_client.create_subnet(
        oci.core.models.CreateSubnetDetails(
            compartment_id=compartment_id,
            vcn_id=vcn.id,
            cidr_block=settings.subnet_cidr,
            display_name=settings.subnet_name,
            dns_label="freeinstsub",
            route_table_id=vcn.default_route_table_id,
            security_list_ids=[vcn.default_security_list_id],
        )
    ).data
    subnet = wait_for_lifecycle(lambda: vnet_client.get_subnet(created_subnet.id), "Subnet")
    log.info("Public subnet ban gaya: %s [%s]", subnet.display_name, subnet.id)
    return subnet.id


def ensure_ssh_key(settings: Settings) -> tuple[str, Optional[str]]:
    """Return (authorized_keys_line, private_key_path_or_None)."""
    if settings.ssh_public_key:
        pub = " ".join(settings.ssh_public_key.split())
        log.info("OCI_SSH_PUBLIC_KEY env se SSH public key use ho rahi hai.")
        return pub, None

    key_path = settings.ssh_key_path
    pub_path = Path(str(key_path) + ".pub")
    if key_path.exists():
        try:
            from cryptography.hazmat.primitives import serialization

            data = key_path.read_bytes()
            try:
                private_key = serialization.load_ssh_private_key(data, password=None)
            except ValueError:
                private_key = serialization.load_pem_private_key(data, password=None)
            pub_line = (
                private_key.public_key()
                .public_bytes(
                    serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
                )
                .decode("ascii")
                + " oracle-free-instance"
            )
            try:
                pub_path.write_text(pub_line + "\n", encoding="ascii")
            except OSError:
                pass
            log.info("Existing SSH key reuse ho rahi hai: %s", key_path)
            return pub_line, str(key_path)
        except Exception as exc:  # noqa: BLE001
            raise ConfigError(
                f"SSH key file {key_path} padhi nahi ja saki ({exc}). "
                "Use delete karo ya OCI_SSH_PUBLIC_KEY env set karo."
            ) from exc

    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:
        raise ConfigError(
            "SSH key generate karne ke liye 'cryptography' package chahiye "
            "(pip install -r requirements.txt). Ya OCI_SSH_PUBLIC_KEY set karo."
        ) from exc

    key_path.parent.mkdir(parents=True, exist_ok=True)
    private_key = ed25519.Ed25519PrivateKey.generate()
    private_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_path.write_bytes(private_bytes)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    pub_line = (
        private_key.public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode("ascii")
        + " oracle-free-instance"
    )
    pub_path.write_text(pub_line + "\n", encoding="ascii")
    log.info("Naya SSH keypair ban gaya: %s (public: %s)", key_path, pub_path)
    return pub_line, str(key_path)


def build_launch_details(
    settings: Settings,
    availability_domain: str,
    subnet_id: str,
    image_id: str,
    ssh_public_key: str,
) -> Any:
    kwargs: dict[str, Any] = {}
    if ".Flex" in settings.shape:
        kwargs["shape_config"] = oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=settings.ocpus,
            memory_in_gbs=float(settings.memory_gb),
        )

    source_details = oci.core.models.InstanceSourceViaImageDetails(
        source_type="image",
        image_id=image_id,
        boot_volume_size_in_gbs=settings.boot_volume_gb,
    )
    create_vnic_details = oci.core.models.CreateVnicDetails(
        subnet_id=subnet_id,
        assign_public_ip=settings.assign_public_ip,
        hostname_label=settings.hostname,
        assign_private_dns_record=True,
    )
    return oci.core.models.LaunchInstanceDetails(
        compartment_id=settings.compartment_ocid,
        availability_domain=availability_domain,
        shape=settings.shape,
        display_name=settings.display_name,
        metadata={"ssh_authorized_keys": ssh_public_key},
        source_details=source_details,
        create_vnic_details=create_vnic_details,
        **kwargs,
    )


def is_capacity_error(exc: ServiceError) -> bool:
    code = (getattr(exc, "code", "") or "").strip().lower()
    message = (getattr(exc, "message", "") or "").lower()
    if code == CAPACITY_ERROR_CODE.lower():
        return True
    return "out of host capacity" in message or "outofhostcapacity" in message.replace(" ", "")


def sleep_with_jitter(base_seconds: float, jitter_seconds: float) -> float:
    delay = float(base_seconds)
    if jitter_seconds > 0:
        delay += random.uniform(-float(jitter_seconds), float(jitter_seconds))
    return max(1.0, delay)


def fetch_ips(
    compute_client: Any,
    vnet_client: Any,
    compartment_id: str,
    instance_id: str,
    expect_public_ip: bool,
    wait_seconds: int = 90,
) -> tuple[Optional[str], Optional[str]]:
    deadline = time.monotonic() + wait_seconds
    last_private: Optional[str] = None
    while True:
        try:
            attachments = compute_client.list_vnic_attachments(
                compartment_id, instance_id=instance_id
            ).data
            for attachment in attachments:
                vnic_id = getattr(attachment, "vnic_id", None)
                if not vnic_id:
                    continue
                vnic = vnet_client.get_vnic(vnic_id).data
                private_ip = getattr(vnic, "private_ip", None)
                public_ip = getattr(vnic, "public_ip", None)
                if public_ip:
                    return public_ip, private_ip
                if private_ip:
                    last_private = private_ip
                if not expect_public_ip:
                    return public_ip, private_ip
        except ServiceError as exc:
            log.debug("VNIC fetch retry: %s %s", exc.code, exc.message)

        if time.monotonic() >= deadline:
            return None, last_private
        time.sleep(5)


def collect_instance_info(
    settings: Settings,
    compute_client: Any,
    vnet_client: Any,
    instance: Any,
    subnet_id: str,
    image_id: str,
    image_label: str,
    ssh_user: str,
    ssh_key_path: Optional[str],
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "instance_id": instance.id,
        "display_name": getattr(instance, "display_name", None) or settings.display_name,
        "shape": getattr(instance, "shape", None) or settings.shape,
        "availability_domain": getattr(instance, "availability_domain", None),
        "region": settings.region,
        "compartment_id": getattr(instance, "compartment_id", None) or settings.compartment_ocid,
        "subnet_id": subnet_id,
        "image_id": image_id,
        "image": image_label,
        "ssh_user": ssh_user,
        "ssh_key_path": ssh_key_path,
        "state": getattr(instance, "lifecycle_state", None),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "public_ip": None,
        "private_ip": None,
    }

    # RUNNING hone tak wait karo (best effort)
    try:
        current = wait_for_lifecycle(
            lambda: compute_client.get_instance(instance.id),
            "Instance",
            timeout=settings.instance_wait_seconds,
            interval=5,
            target_states=("RUNNING",),
            fail_states=("FAILED", "TERMINATED"),
        )
        info["state"] = current.lifecycle_state
    except Exception as exc:  # noqa: BLE001
        log.warning("Instance RUNNING state ka wait pura nahi hua: %s", exc)
        try:
            info["state"] = compute_client.get_instance(instance.id).data.lifecycle_state
        except Exception:  # noqa: BLE001
            pass

    try:
        public_ip, private_ip = fetch_ips(
            compute_client,
            vnet_client,
            settings.compartment_ocid,
            instance.id,
            expect_public_ip=settings.assign_public_ip,
        )
        info["public_ip"] = public_ip
        info["private_ip"] = private_ip
    except Exception as exc:  # noqa: BLE001
        log.warning("Public/private IP fetch nahi hua: %s", exc)
    return info


# ---------------------------------------------------------------------------
# Output / notifications
# ---------------------------------------------------------------------------


def save_state(path: Path, info: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
        log.info("Instance details saved: %s", path)
    except OSError as exc:
        log.warning("State file save nahi hui (%s): %s", path, exc)


def _post_json(url: str, payload: dict[str, Any], timeout: int = 15) -> None:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read()


def send_telegram(settings: Settings, message: str) -> None:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        return
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    try:
        _post_json(
            url,
            {
                "chat_id": settings.telegram_chat_id,
                "text": message,
                "disable_web_page_preview": True,
            },
        )
        log.info("Telegram notification bhej di.")
    except Exception as exc:  # noqa: BLE001
        # URL me bot token hota hai, isliye sirf error type/code log karo
        log.warning("Telegram notification fail ho gayi (%s).", getattr(exc, "code", type(exc).__name__))


def send_discord(settings: Settings, message: str) -> None:
    if not settings.discord_webhook_url:
        return
    try:
        _post_json(settings.discord_webhook_url, {"content": message})
        log.info("Discord notification bhej di.")
    except Exception as exc:  # noqa: BLE001
        # Webhook URL secret hota hai, isliye poori exception log mat karo
        log.warning("Discord notification fail ho gayi (%s).", getattr(exc, "code", type(exc).__name__))


def notify_success(settings: Settings, info: dict[str, Any]) -> None:
    public_ip = info.get("public_ip")
    lines = [
        "Oracle free instance READY!",
        f"State: {info.get('state')}",
        f"Instance OCID: {info.get('instance_id')}",
        f"Public IP: {public_ip or 'not assigned yet'}",
        f"Shape: {info.get('shape')}",
        f"Availability Domain: {info.get('availability_domain')}",
        f"Region: {info.get('region')}",
        f"Image: {info.get('image')}",
    ]
    if public_ip:
        key_path = info.get("ssh_key_path")
        user = info.get("ssh_user") or "opc"
        if key_path:
            lines.append(f"SSH: ssh -i {key_path} {user}@{public_ip}")
        else:
            lines.append(f"SSH user: {user}@{public_ip} (apni SSH key se login karo)")
    message = "\n".join(lines)
    send_telegram(settings, message)
    send_discord(settings, message)


# ---------------------------------------------------------------------------
# Main retry loop
# ---------------------------------------------------------------------------


def run(settings: Settings) -> int:
    identity_client = oci.identity.IdentityClient(settings.config)
    compute_client = oci.core.ComputeClient(settings.config)
    vnet_client = oci.core.VirtualNetworkClient(settings.config)

    log.info(
        "Starting Oracle free instance retry | region=%s | shape=%s | compartment=%s",
        settings.region,
        settings.shape,
        settings.compartment_ocid,
    )
    if ".Flex" in settings.shape:
        log.info("Shape config: %s OCPU / %s GB RAM", settings.ocpus, settings.memory_gb)

    if settings.check_existing:
        existing = find_existing_instance(
            compute_client, settings.compartment_ocid, settings.display_name
        )
        if existing is not None:
            existing_state = (getattr(existing, "lifecycle_state", "") or "").upper()
            log.warning(
                "Instance pehle se exist karti hai: %s | OCID=%s | state=%s",
                getattr(existing, "display_name", settings.display_name),
                existing.id,
                existing_state,
            )
            public_ip, private_ip = fetch_ips(
                compute_client,
                vnet_client,
                settings.compartment_ocid,
                existing.id,
                expect_public_ip=settings.assign_public_ip,
                wait_seconds=15,
            )
            if public_ip:
                log.info("Existing instance public IP: %s (private: %s)", public_ip, private_ip)
            log.warning(
                "Naya instance create nahi kar raha. "
                "Dusra banana ho to OCI_DISPLAY_NAME badlo ya OCI_CHECK_EXISTING=false karo."
            )
            return 0

    ads = resolve_availability_domains(identity_client, settings.tenancy_ocid, settings.ad_override)
    image_id, image_label, ssh_user = resolve_image(
        compute_client,
        settings.compartment_ocid,
        settings.shape,
        settings.image_ocid,
        settings.image_os,
        settings.image_versions,
    )
    try:
        subnet_id = ensure_network(vnet_client, settings, settings.compartment_ocid)
    except ServiceError as exc:
        log.error(
            "Network setup OCI error (HTTP %s, code=%s): %s [request_id=%s]",
            exc.status,
            exc.code,
            exc.message,
            getattr(exc, "request_id", None),
        )
        return 2
    ssh_public_key, ssh_key_path = ensure_ssh_key(settings)

    log.info("Setup complete. Retry loop start (interval=%ss +/- %ss).", settings.retry_interval, settings.retry_jitter)

    attempt = 0
    ad_offset = random.randrange(len(ads))

    while True:
        if settings.max_attempts and attempt >= settings.max_attempts:
            log.error("Max attempts (%s) pura ho gaya, instance nahi bana.", settings.max_attempts)
            return 3

        attempt += 1
        availability_domain = ads[(ad_offset + attempt - 1) % len(ads)]
        details = build_launch_details(
            settings, availability_domain, subnet_id, image_id, ssh_public_key
        )

        try:
            log.info("Attempt #%d | AD=%s | launch_instance...", attempt, availability_domain)
            response = compute_client.launch_instance(details)
        except ServiceError as exc:
            if is_capacity_error(exc):
                delay = sleep_with_jitter(settings.retry_interval, settings.retry_jitter)
                log.warning(
                    "Out of host capacity (AD=%s) [attempt %d]. %.0fs baad phir try karunga...",
                    availability_domain,
                    attempt,
                    delay,
                )
            elif exc.status == 429:
                delay = sleep_with_jitter(max(settings.retry_interval * 2, 120), settings.retry_jitter)
                log.warning(
                    "Rate limited (HTTP 429) [attempt %d]. %.0fs baad retry...",
                    attempt,
                    delay,
                )
            elif exc.status and exc.status >= 500:
                delay = sleep_with_jitter(settings.retry_interval, settings.retry_jitter)
                log.warning(
                    "OCI server error (HTTP %s, code=%s) [attempt %d]. %.0fs baad retry... (request_id=%s)",
                    exc.status,
                    exc.code,
                    attempt,
                    delay,
                    getattr(exc, "request_id", None),
                )
            else:
                log.error(
                    "Fatal OCI error (HTTP %s, code=%s): %s [request_id=%s]",
                    exc.status,
                    exc.code,
                    exc.message,
                    getattr(exc, "request_id", None),
                )
                return 2
            time.sleep(delay)
            continue
        except (ClientError, RequestException) as exc:
            delay = sleep_with_jitter(settings.retry_interval, settings.retry_jitter)
            log.warning(
                "Network/OCI client error (%s) [attempt %d]. %.0fs baad retry...",
                type(exc).__name__,
                attempt,
                delay,
            )
            time.sleep(delay)
            continue

        # Instance create ho gaya! Ab koi bhi error retry loop me na jaye.
        instance = response.data
        log.info(
            "SUCCESS! Instance create ho gaya: %s | OCID=%s | state=%s",
            getattr(instance, "display_name", None) or settings.display_name,
            instance.id,
            getattr(instance, "lifecycle_state", None),
        )

        try:
            info = collect_instance_info(
                settings,
                compute_client,
                vnet_client,
                instance,
                subnet_id,
                image_id,
                image_label,
                ssh_user,
                ssh_key_path,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Instance ban gaya lekin details fetch me issue: %s", exc)
            info = {
                "instance_id": instance.id,
                "display_name": getattr(instance, "display_name", None) or settings.display_name,
                "shape": getattr(instance, "shape", None) or settings.shape,
                "availability_domain": getattr(instance, "availability_domain", None),
                "region": settings.region,
                "compartment_id": getattr(instance, "compartment_id", None) or settings.compartment_ocid,
                "subnet_id": subnet_id,
                "image_id": image_id,
                "image": image_label,
                "ssh_user": ssh_user,
                "ssh_key_path": ssh_key_path,
                "state": getattr(instance, "lifecycle_state", None),
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "public_ip": None,
                "private_ip": None,
            }

        save_state(settings.state_file, info)
        notify_success(settings, info)

        log.info("Instance ID : %s", info.get("instance_id"))
        log.info("Public IP   : %s", info.get("public_ip") or "not assigned yet")
        if info.get("ssh_key_path") and info.get("public_ip"):
            log.info(
                "SSH command : ssh -i %s %s@%s",
                info["ssh_key_path"],
                info.get("ssh_user") or "opc",
                info["public_ip"],
            )
        return 0


def run_check(settings: Settings) -> int:
    """Live credentials + permission check. Koi resource create nahi karta."""
    identity_client = oci.identity.IdentityClient(settings.config)
    compute_client = oci.core.ComputeClient(settings.config)
    vnet_client = oci.core.VirtualNetworkClient(settings.config)

    log.info(
        "CHECK MODE: credentials verify kar rahe hain (koi resource create nahi hoga) | region=%s | shape=%s",
        settings.region,
        settings.shape,
    )

    try:
        ads = [
            ad.name
            for ad in identity_client.list_availability_domains(settings.tenancy_ocid).data
        ]
    except ServiceError as exc:
        log.error(
            "AUTH FAIL (HTTP %s, code=%s): %s [request_id=%s]",
            exc.status,
            exc.code,
            exc.message,
            getattr(exc, "request_id", None),
        )
        log.error("OCI_USER_OCID / OCI_TENANCY_OCID / OCI_FINGERPRINT / private key / OCI_REGION check karo.")
        return 2
    if not ads:
        log.error("Is region me koi availability domain nahi mila. OCI_REGION home region hai?")
        return 2
    log.info("AUTH OK! Availability domains: %s", ", ".join(ads))

    if settings.ad_override and settings.ad_override not in ads:
        log.warning(
            "OCI_AVAILABILITY_DOMAIN=%s is region me nahi hai. Valid ADs: %s",
            settings.ad_override,
            ", ".join(ads),
        )
    else:
        log.info("AD to use: %s", settings.ad_override or "saare ADs par rotate")

    try:
        image_id, image_label, ssh_user = resolve_image(
            compute_client,
            settings.compartment_ocid,
            settings.shape,
            settings.image_ocid,
            settings.image_os,
            settings.image_versions,
        )
    except (ConfigError, ServiceError) as exc:
        log.error("IMAGE LOOKUP FAIL: %s", exc)
        return 2
    log.info("IMAGE OK: %s | image_id=%s | ssh_user=%s", image_label, image_id, ssh_user)

    existing = find_existing_instance(compute_client, settings.compartment_ocid, settings.display_name)
    if existing is not None:
        log.warning(
            "Existing instance mili: %s | OCID=%s | state=%s (script naya create nahi karegi)",
            getattr(existing, "display_name", settings.display_name),
            existing.id,
            getattr(existing, "lifecycle_state", None),
        )
    else:
        log.info("Existing instance nahi mili (display_name=%s) - naya banega.", settings.display_name)

    if settings.subnet_ocid:
        try:
            subnet = vnet_client.get_subnet(settings.subnet_ocid).data
        except ServiceError as exc:
            log.error(
                "SUBNET FAIL (HTTP %s, code=%s): %s",
                exc.status,
                exc.code,
                exc.message,
            )
            return 2
        log.info("SUBNET OK: %s", getattr(subnet, "display_name", settings.subnet_ocid))
        if getattr(subnet, "prohibit_public_ip_on_vnic", False):
            log.warning(
                "Ye subnet public IP allow nahi karta. OCI_ASSIGN_PUBLIC_IP=false karo ya public subnet do."
            )
    else:
        try:
            vcns = vnet_client.list_vcns(settings.compartment_ocid).data
            log.info(
                "NETWORK READ OK: compartment me %d VCN(s) hain (script zarurat par naya VCN/subnet bana legi).",
                len(vcns),
            )
        except ServiceError as exc:
            log.error(
                "NETWORK permission fail (HTTP %s, code=%s): %s. "
                "Ya to user ko VCN manage permission do, ya pehle se bane public subnet ka OCI_SUBNET_OCID daalo.",
                exc.status,
                exc.code,
                exc.message,
            )
            return 2

    log.info("CHECK PASSED: credentials aur basic permissions sahi hain.")
    log.info("Ab full run ke liye chalao: python oracle_free_instance.py")
    return 0


def main() -> int:
    configure_logging()
    check_only = "--check" in sys.argv[1:]
    try:
        settings = load_settings()
        if check_only:
            return run_check(settings)
        return run(settings)
    except ConfigError as exc:
        log.error("Config error: %s", exc)
        return 2
    except ClientError as exc:
        log.error("OCI client/config error: %s", exc)
        return 2
    except RequestException as exc:
        log.error("Network error: %s", exc)
        return 1
    except KeyboardInterrupt:
        log.warning("User ne interrupt kiya (Ctrl+C).")
        return 130
    except Exception:  # noqa: BLE001
        log.exception("Unexpected fatal error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
