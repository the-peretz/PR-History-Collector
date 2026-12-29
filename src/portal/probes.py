"""Admin-triggered connectivity checks from the local portal. Never invoke a model."""

import os

import httpx
from fastapi import HTTPException

from providers.ai import _endpoint
from .auth import secret


def check(provider):
    if provider not in ("bedrock", "gateway"):
        raise HTTPException(404, "Unknown provider")
    if os.getenv("PORTAL_RUNNER") == "kubernetes":
        raise HTTPException(409, "The portal cannot test the identity or secrets of a separate Kubernetes worker.")
    if provider == "gateway":
        try:
            base, _ = _endpoint("gateway")
        except ValueError:
            raise HTTPException(422, "Configure a valid GATEWAY_BASE_URL.") from None
        key = secret("GATEWAY_API_KEY")
        if not key:
            raise HTTPException(422, "Configure GATEWAY_API_KEY.")
        try:
            request = httpx.Request(
                "GET",
                base + "/models",
                headers={"Authorization": "Bearer " + key},
                extensions={"timeout": httpx.Timeout(5).as_dict()},
            )
            with httpx.HTTPTransport(trust_env=False, retries=0) as transport:
                response = transport.handle_request(request)
                response.close()
                if not response.is_success:
                    raise ValueError
        except Exception:
            raise HTTPException(
                502, "Could not list gateway models. Check connectivity, key and /models support."
            ) from None
        return {"message": "Gateway /models responded successfully. No inference request was made."}

    region = os.getenv("AWS_REGION")
    if not region:
        raise HTTPException(422, "Configure AWS_REGION.")
    try:
        import boto3
        from botocore.config import Config

        config = Config(
            ignore_configured_endpoint_urls=True, connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1}
        )
        client = boto3.client("bedrock", region_name=region, config=config)
        try:
            client.list_foundation_models()
        finally:
            client.close()
    except Exception:
        raise HTTPException(
            502, "Could not list Bedrock models. Check region, credentials and ListFoundationModels."
        ) from None
    return {"message": "Bedrock model listing succeeded. Model invocation permissions were not tested."}
