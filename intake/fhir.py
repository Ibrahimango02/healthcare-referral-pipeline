"""Build FHIR R4 resources and write them as one transaction Bundle.

Idempotency: Patient and Practitioner use conditional create (`ifNoneExist`) on
their identifiers, and the ServiceRequest is keyed on the HL7 message control
ID. If the activity is retried after a network failure, the server doesn't
create duplicates.

If FHIR_BASE_URL isn't set, the bundle is written to ./out/ instead so the
pipeline runs with no server.
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Optional

import httpx

from .models import ExtractedFields, FhirWriteResult, ParsedReferral, ReviewDecision

MRN_SYSTEM = "urn:referral-intake:mrn"  # replace with the facility's real OID/URI
MSG_SYSTEM = "urn:referral-intake:hl7-message-control-id"
NPI_SYSTEM = "http://hl7.org/fhir/sid/us-npi"       # US-only


def build_bundle(ref: ParsedReferral, ext: ExtractedFields, review: Optional[ReviewDecision]) -> dict:
    p = ref.patient
    patient_id, sr_id = (f"urn:uuid:{uuid.uuid4()}" for _ in range(2))
    mrn_system = f"{MRN_SYSTEM}:{p.assigning_authority}" if p.assigning_authority else MRN_SYSTEM

    patient = {
        "resourceType": "Patient",
        "identifier": [{"system": mrn_system, "value": p.mrn}],
        "name": [{"family": p.family_name, "given": [p.given_name]}],
        "gender": {"F": "female", "M": "male"}.get((p.sex or "").upper(), "unknown"),
    }
    if p.birth_date:
        patient["birthDate"] = p.birth_date.isoformat()
    if p.phone:
        patient["telecom"] = [{"system": "phone", "value": p.phone}]

    entries = [
        {
            "fullUrl": patient_id,
            "resource": patient,
            "request": {
                "method": "POST",
                "url": "Patient",
                "ifNoneExist": f"identifier={mrn_system}|{p.mrn}",
            },
        }
    ]

    requester = None
    performer = None

    ref_prov = ref.referring_provider
    ref_to_prov = ref.referred_to_provider

    if ref_prov and ref_prov.npi:
        ref_prac_id = f"urn:uuid:{uuid.uuid4()}"
        entries.append(
            {
                "fullUrl": ref_prac_id,
                "resource": {
                    "resourceType": "Practitioner",
                    "identifier": [{"system": NPI_SYSTEM, "value": ref_prov.npi}],
                    "name": [{"family": ref_prov.family_name, "given": [ref_prov.given_name]}],
                },
                "request": {
                    "method": "POST",
                    "url": "Practitioner",
                    "ifNoneExist": f"identifier={NPI_SYSTEM}|{ref_prov.npi}",
                },
            }
        )
        requester = {"reference": ref_prac_id}

    if ref_to_prov and ref_to_prov.npi:
        ref_to_prac_id = f"urn:uuid:{uuid.uuid4()}"
        entries.append(
            {
                "fullUrl": ref_to_prac_id,
                "resource": {
                    "resourceType": "Practitioner",
                    "identifier": [{"system": NPI_SYSTEM, "value": ref_to_prov.npi}],
                    "name": [{"family": ref_to_prov.family_name, "given": [ref_to_prov.given_name]}],
                },
                "request": {
                    "method": "POST",
                    "url": "Practitioner",
                    "ifNoneExist": f"identifier={NPI_SYSTEM}|{ref_to_prov.npi}",
                },
            }
        )
        performer = {"reference": ref_to_prac_id}

    priority = (ext.priority or ref.hl7_priority)

    service_request = {
        "resourceType": "ServiceRequest",
        "identifier": [{"system": MSG_SYSTEM, "value": ref.message_control_id}],
        "status": "active",
        "intent": "order",
        # Matches FHIR's own request-priority ValueSet: routine | urgent | asap | stat.
        "priority": {"routine": "routine", "urgent": "urgent", "asap": "asap", "stat": "stat"}.get(
            priority.value if priority else "", "routine"
        ),
        "subject": {"reference": patient_id},
        "code": {"text": ext.requested_procedure or "unspecified"},
        "reasonCode": [
            {"coding": [{"system": d.system, "code": d.code, "display": d.display}]} for d in ref.diagnoses
        ],
        "note": [{"text": ref.clinical_notes}] if ref.clinical_notes else [],
    }
    if requester:
        service_request["requester"] = requester
    if performer:
        service_request["performer"] = performer
    if ext.body_site:
        service_request["bodySite"] = [{"text": ext.body_site}]
    if ext.clinical_indication:
        service_request["reasonCode"].append({"text": ext.clinical_indication})
    if review:
        service_request["note"].append(
            {"authorString": review.reviewer, "text": f"Reviewed and approved. {review.notes or ''}".strip()}
        )

    entries.append(
        {
            "fullUrl": sr_id,
            "resource": service_request,
            "request": {
                "method": "POST",
                "url": "ServiceRequest",
                "ifNoneExist": f"identifier={MSG_SYSTEM}|{ref.message_control_id}",
            },
        }
    )
    return {"resourceType": "Bundle", "type": "transaction", "entry": entries}


def post_bundle(bundle: dict, base_url: str, client: Optional[httpx.Client] = None) -> FhirWriteResult:
    own_client = client is None
    client = client or httpx.Client(timeout=30)
    try:
        resp = client.post(
            base_url.rstrip("/"),
            json=bundle,
            headers={"Content-Type": "application/fhir+json", "Accept": "application/fhir+json"},
        )
        resp.raise_for_status()
        body = resp.json()
    finally:
        if own_client:
            client.close()

    # Response entries line up 1:1 with request entries (guaranteed by the FHIR
    # transaction spec), in the order build_bundle constructed them: Patient,
    # then the referring provider's Practitioner (if any), then the
    # referred-to provider's Practitioner (if any), then ServiceRequest. So we
    # walk both lists together instead of assuming a fixed entry count.

    locations = [e.get("response", {}).get("location", "") for e in body.get("entry", [])]
    referring_prac_ref = referred_to_prac_ref = None
    practitioners_seen = 0
    for entry, location in zip(bundle["entry"], locations):
        if entry["resource"]["resourceType"] == "Practitioner":
            practitioners_seen += 1
            if practitioners_seen == 1:
                referring_prac_ref = _strip_history(location)
            else:
                referred_to_prac_ref = _strip_history(location)

    return FhirWriteResult(
        patient_ref=_strip_history(locations[0]),
        referring_prac_ref=referring_prac_ref,
        referred_to_prac_ref=referred_to_prac_ref,
        service_request_ref=_strip_history(locations[-1]),
        mode="server",
    )


def _strip_history(location: str) -> str:
    # "Patient/123/_history/1" -> "Patient/123"
    return "/".join(location.split("/")[:2])


def write_bundle_to_file(bundle: dict, message_control_id: str, out_dir: str = "out") -> FhirWriteResult:
    path = Path(out_dir)
    path.mkdir(exist_ok=True)
    target = path / f"{message_control_id}.bundle.json"
    target.write_text(json.dumps(bundle, indent=2))
    practitioner_count = sum(1 for e in bundle["entry"] if e["resource"]["resourceType"] == "Practitioner")
    return FhirWriteResult(
        patient_ref=f"file:{target}#Patient",
        referring_prac_ref=f"file:{target}#Practitioner" if practitioner_count >= 1 else None,
        referred_to_prac_ref=f"file:{target}#Practitioner" if practitioner_count >= 2 else None,
        service_request_ref=f"file:{target}#ServiceRequest",
        mode="file",
    )


def write_referral(ref: ParsedReferral, ext: ExtractedFields, review: Optional[ReviewDecision]) -> FhirWriteResult:
    bundle = build_bundle(ref, ext, review)
    base = os.getenv("FHIR_BASE_URL")
    if base:
        return post_bundle(bundle, base)
    return write_bundle_to_file(bundle, ref.message_control_id)
