"""
IVACS V-TRACE VAHAN / Parivahan Vehicle Registry Connector & Resource Catalog
Provides:
  1. Env-driven adapter interface for authorized MoRTH/NIC VAHAN 4.0 or API Setu endpoints
  2. DPDP Act 2023 PII masking on owner names & identifiers (never stores raw personal data)
  3. Structured catalog of official government & authorized commercial API integration resources

NOTE: No scraping, no fake credentials, and no unauthorized bypass of government portals.
"""

import os
import logging
from typing import Optional, Dict, Any, List
from backend.vehicle_registry.base_registry import VehicleRegistry
from backend.vehicle_registry.schemas import VehicleRegistryRecord
from backend.security import mask_pii_name

logger = logging.getLogger("vtrace.vahan_registry")

# Verified official government portals & authorized commercial RC verification providers
PARIVAHAN_RESOURCES: Dict[str, Any] = {
    "policy": "Authorized APIs only — zero scraping, strict DPDP Act 2023 PII masking.",
    "official_government": [
        {
            "name": "API Setu (MeitY, Government of India)",
            "url": "https://apisetu.gov.in",
            "capabilities": ["Vehicle RC Verification", "Driving License", "DigiLocker consent-based fetch"],
            "access_type": "Official Open API Portal (Organization registration required)"
        },
        {
            "name": "Parivahan Sewa (MoRTH / NIC)",
            "url": "https://parivahan.gov.in",
            "capabilities": ["Know Your Vehicle Details", "VAHAN 4.0 enterprise onboarding", "e-Challan / Permit verification"],
            "access_type": "Institutional / MoRTH Enterprise Gateway (mTLS + DSC + OAuth2)"
        }
    ],
    "authorized_commercial_providers": [
        {
            "name": "Cashfree Verification Suite (Vehicle RC API)",
            "url": "https://www.cashfree.com/verification/",
            "capabilities": ["RC Owner (masked)", "Insurance validity", "Maker/Model", "Fuel", "Hypothecation", "Blacklist"],
            "pricing_model": "Pay-as-you-go prepaid credits (sandbox available)"
        },
        {
            "name": "Surepass VAHAN / RC API",
            "url": "https://surepass.io/rc-verification-api/",
            "capabilities": ["Full RC details", "Insurance policy & expiry", "PUCC", "Fitness", "Permit status"],
            "pricing_model": "Volume-tiered per successful lookup"
        },
        {
            "name": "Signzy Vehicle RC & KYC API",
            "url": "https://www.signzy.com/",
            "capabilities": ["Enterprise RC verification", "Fleet compliance", "NBFC/Insurance KYC bundles"],
            "pricing_model": "Enterprise contract / prepaid credits"
        },
        {
            "name": "IDfy Vehicle Verification API",
            "url": "https://www.idfy.com/",
            "capabilities": ["RC authenticity", "RTO status", "Owner & hypothecation checks"],
            "pricing_model": "Enterprise API pricing"
        }
    ],
    "env_configuration": {
        "REGISTRY_BACKEND": "demo | vahan | apisetu",
        "VAHAN_API_GATEWAY": "Authorized provider HTTPS endpoint URL",
        "VAHAN_API_KEY": "Server-side API key / Bearer token (never commit to Git)",
        "VAHAN_CLIENT_ID": "Authorized Client ID (for NIC / API Setu)"
    },
    "data_fields_mapped": [
        "rc_regn_no -> plate",
        "rc_owner_name -> masked owner summary (DPDP compliant, not stored raw)",
        "rc_vh_class -> vehicle_type",
        "rc_maker_model -> manufacturer / model",
        "rc_color -> colour",
        "rc_fuel_desc -> fuel_type",
        "rc_insurance_upto -> insurance_status",
        "rc_fit_upto -> fitness_status",
        "rc_pucc_upto -> pucc_status"
    ]
}


class VahanVehicleRegistry(VehicleRegistry):
    """
    Interface/adapter for authorized Government VAHAN / API Setu / licensed RC provider APIs.
    Returns None gracefully when credentials are not provisioned.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        client_id: Optional[str] = None,
        endpoint_url: Optional[str] = None,
        timeout_seconds: float = 5.0
    ):
        self.api_key = api_key or os.getenv("VAHAN_API_KEY", "").strip()
        self.client_id = client_id or os.getenv("VAHAN_CLIENT_ID", "").strip()
        self.endpoint_url = endpoint_url or os.getenv("VAHAN_API_GATEWAY", "").strip()
        self.timeout_seconds = timeout_seconds
        self.is_connected = bool(self.api_key and self.endpoint_url and self.endpoint_url.startswith("https://"))

    def map_vahan_payload(self, plate: str, payload: Dict[str, Any]) -> VehicleRegistryRecord:
        """Maps authorized VAHAN/provider JSON fields to internal schema with DPDP PII masking."""
        raw_owner = payload.get("rc_owner_name") or payload.get("owner_name")
        if raw_owner:
            logger.info(f"Mapped authorized RC record for {plate} (owner: {mask_pii_name(raw_owner)})")

        maker_model = str(payload.get("rc_maker_model") or "").strip()
        manufacturer = payload.get("manufacturer") or (maker_model.split("/")[0].strip() if "/" in maker_model else maker_model or None)
        model = payload.get("model") or (maker_model.split("/", 1)[1].strip() if "/" in maker_model else None)

        return VehicleRegistryRecord(
            plate=plate.strip().upper(),
            registration_date=payload.get("rc_regn_dt") or payload.get("registration_date"),
            manufacturer=manufacturer,
            model=model,
            colour=payload.get("rc_color") or payload.get("colour"),
            vehicle_type=payload.get("rc_vh_class") or payload.get("vehicle_type"),
            fuel_type=payload.get("rc_fuel_desc") or payload.get("fuel_type"),
            insurance_status=payload.get("rc_insurance_upto") or payload.get("insurance_status"),
            fitness_status=payload.get("rc_fit_upto") or payload.get("fitness_status"),
            pucc_status=payload.get("rc_pucc_upto") or payload.get("pucc_status"),
            source="VAHAN_AUTHORIZED_API",
            is_demo=False
        )

    def get_vehicle_by_plate(self, plate: str) -> Optional[VehicleRegistryRecord]:
        """Queries configured authorized HTTPS gateway, or returns None when unconfigured."""
        if not self.is_connected:
            logger.info(
                f"VahanVehicleRegistry unconfigured for plate '{plate}'. "
                "Set VAHAN_API_GATEWAY and VAHAN_API_KEY env vars for live lookup."
            )
            return None

        try:
            import httpx
            headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
            if self.client_id:
                headers["X-Client-Id"] = self.client_id
            with httpx.Client(timeout=self.timeout_seconds, verify=True) as client:
                resp = client.post(self.endpoint_url, json={"reg_no": plate.strip().upper()}, headers=headers)
                if resp.status_code != 200:
                    logger.warning(f"VAHAN API returned HTTP {resp.status_code} for {plate}")
                    return None
                data = resp.json()
                return self.map_vahan_payload(plate, data.get("data", data))
        except Exception as e:
            logger.error(f"VAHAN API lookup failed for '{plate}': {e}")
            return None


def get_parivahan_resources() -> Dict[str, Any]:
    """Returns official Parivahan/VAHAN/API Setu integration resources & current connector status."""
    gateway = os.getenv("VAHAN_API_GATEWAY", "").strip()
    has_key = bool(os.getenv("VAHAN_API_KEY", "").strip())
    return {
        "active_backend": os.getenv("REGISTRY_BACKEND", "demo").lower(),
        "live_vahan_configured": bool(gateway.startswith("https://") and has_key),
        **PARIVAHAN_RESOURCES
    }
