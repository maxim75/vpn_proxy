"""Configuration loading and validation."""
from __future__ import annotations

import base64
import binascii
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator


def _validate_wg_key(value: str, *, field: str) -> str:
    """Validate and normalise a WireGuard key (32 bytes, base64 = 44 chars)."""
    cleaned = value.strip()
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(
            f"{field} is not valid base64 — paste the value exactly as it appears "
            f"after '= ' in the WireGuard .conf, with no surrounding text"
        )
    if len(raw) != 32:
        raise ValueError(
            f"{field} decodes to {len(raw)} bytes, expected 32 — this is not a "
            f"valid WireGuard key (a real key is 44 base64 characters ending in '=')"
        )
    return cleaned


class CountryConfig(BaseModel):
    """A single country's WireGuard endpoint and the proxy port it is served on."""

    code: str = Field(..., description="Short country code, e.g. 'de'. Used to name the namespace.")
    name: str = Field(..., description="Human-readable country name.")
    port: int = Field(..., ge=1, le=65535, description="HTTP proxy port for this country.")
    endpoint: str = Field(..., description="ProtonVPN WireGuard endpoint 'host:port'.")
    server_public_key: str = Field(..., description="WireGuard public key of the Proton server.")
    address: str = Field("10.2.0.2/32", description="Client tunnel address (from Proton config).")
    dns: str = Field("10.2.0.1", description="DNS server reachable through the tunnel.")
    # Optional per-country override; falls back to the global client_private_key.
    private_key: str | None = Field(None, description="Override client private key for this country.")

    @field_validator("code")
    @classmethod
    def _normalise_code(cls, value: str) -> str:
        value = value.strip().lower()
        if not value.isalnum():
            raise ValueError("country code must be alphanumeric")
        return value

    @field_validator("endpoint")
    @classmethod
    def _check_endpoint(cls, value: str) -> str:
        if ":" not in value:
            raise ValueError("endpoint must be in 'host:port' form")
        return value

    @field_validator("server_public_key")
    @classmethod
    def _check_server_key(cls, value: str) -> str:
        return _validate_wg_key(value, field="server_public_key")

    @field_validator("private_key")
    @classmethod
    def _check_private_key(cls, value: str | None) -> str | None:
        return None if value is None else _validate_wg_key(value, field="private_key")


class Config(BaseModel):
    """Top-level service configuration."""

    max_connections: int = Field(3, ge=1, description="Maximum simultaneous VPN tunnels.")
    idle_timeout: int = Field(120, ge=1, description="Seconds a tunnel stays up after last use.")
    api_port: int = Field(4200, ge=1, le=65535, description="Port for the control REST API.")
    client_private_key: str | None = Field(
        None, description="Default WireGuard client private key (from a Proton-generated config)."
    )
    countries: list[CountryConfig] = Field(..., min_length=1)

    @field_validator("client_private_key")
    @classmethod
    def _check_client_key(cls, value: str | None) -> str | None:
        return None if value is None else _validate_wg_key(value, field="client_private_key")

    @field_validator("countries")
    @classmethod
    def _unique(cls, countries: list[CountryConfig]) -> list[CountryConfig]:
        codes = [c.code for c in countries]
        if len(codes) != len(set(codes)):
            raise ValueError("duplicate country codes in config")
        ports = [c.port for c in countries]
        if len(ports) != len(set(ports)):
            raise ValueError("duplicate proxy ports in config")
        return countries

    def key_for(self, country: CountryConfig) -> str:
        """Return the WireGuard private key to use for a country (per-country or global)."""
        key = country.private_key or self.client_private_key
        if not key:
            raise ValueError(
                f"no private key for country '{country.code}': set client_private_key "
                "globally or private_key on the country"
            )
        return key


def load_config(path: str | Path) -> Config:
    """Load and validate the YAML config file."""
    path = Path(path)
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return Config.model_validate(raw)
