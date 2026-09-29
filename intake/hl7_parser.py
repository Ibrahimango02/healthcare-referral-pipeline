"""Deterministic parsing of HL7 v2 referral messages (REF^I12).

Segments used:
  MSH  message header (control ID, sending/receiving application & facility)
  RF1  referral information (priority, specialty)
  PRD  provider data - role (PRD-1) picks referring (RP) vs referred-to (RT)
  PID  patient identification
  DG1  diagnosis (ICD-10)
  NTE  free-text notes -> handed to the LLM
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

import hl7

from .models import Diagnosis, ParsedReferral, Patient, Provider, Priority


class HL7ParseError(ValueError):
    """The message can't be read at all. Not retryable."""


_PRIORITY_MAP = {"R": Priority.ROUTINE, "U": Priority.URGENT, "S": Priority.STAT, "A": Priority.ASAP}


def _field(seg: hl7.Segment, idx: int, comp: int = 1) -> Optional[str]:
    """1-based field / component access that returns None instead of raising."""
    try:
        value = seg.extract_field(field_num=idx, component_num=comp)
    except (IndexError, KeyError):
        return None
    value = str(value).strip() if value is not None else ""
    return value or None


def _first(msg: hl7.Message, name: str) -> Optional[hl7.Segment]:
    """safety function that wraps msg.segnment() that returns the first matching segment and returns None on KeyError"""
    try:
        return msg.segment(name)
    except KeyError:
        return None

def _all(msg: hl7.Message, name: str) -> Optional[list[hl7.Segment]]:
    """returns all segments of this type, or None if there are none"""
    try:
        return msg.segments(name)
    except KeyError:
        return None



def parse_referral(raw: str) -> ParsedReferral:
    # hl7.parse() expects \r as the segment separator; files on disk usually have \n.
    text = raw.replace("\r\n", "\r").replace("\n", "\r").strip()
    try:
        msg = hl7.parse(text)
    except Exception as e:  # hl7 raises a few different exception types
        raise HL7ParseError(f"not a valid HL7 v2 message: {e}") from e

    # checking for MSH and PID, other segments optional
    msh = _first(msg, "MSH")
    pid = _first(msg, "PID")
    if msh is None or pid is None:
        raise HL7ParseError("message is missing MSH or PID segment")

    # check if referral
    ref = _field(msh, 9)
    if ref is None or ref != "REF":
        raise HL7ParseError("message is not a referral type")

    # an empty MSH-10 raises because the ID is needed for the workflow ID
    control_id = _field(msh, 10)
    if not control_id:
        raise HL7ParseError("MSH-10 (message control ID) is empty")

    # Date of birth. HL7 allows PID-7 to be a full date (YYYYMMDD), or just a
    # year+month or bare year when the day (or month) isn't known - try the
    # most precise format first and fall back to less precise ones. A Python
    # `date` can't represent partial precision, so a YYYYMM or YYYY value is
    # normalized to the 1st of that month/year rather than left as None.
    dob_raw = (_field(pid, 7) or "")[:8]
    dob = None
    for length, fmt in ((8, "%Y%m%d"), (6, "%Y%m"), (4, "%Y")):
        if len(dob_raw) >= length:
            try:
                dob = datetime.strptime(dob_raw[:length], fmt).date()
                break
            except ValueError:
                continue  # try a shorter, less precise format

    patient = Patient(
        mrn=_field(pid, 3, 1) or "",
        assigning_authority=_field(pid, 3, 4),
        family_name=_field(pid, 5, 1) or "",
        given_name=_field(pid, 5, 2) or "",
        birth_date=dob,
        sex=_field(pid, 8),
        phone=_field(pid, 13),
    )

    referring_provider = None
    referred_to_provider = None

    for seg in _all(msg, "PRD") or []:
        role = _field(seg, 1)
        if role == "RP":
            referring_provider = Provider(
                family_name=_field(seg, 2, 1) or "",
                given_name=_field(seg, 2, 2) or "",
                npi=_field(seg, 7, 1),
            )
        elif role == "RT":
            referred_to_provider = Provider(
                family_name=_field(seg, 2, 1) or "",
                given_name=_field(seg, 2, 2) or "",
                npi=_field(seg, 7, 1),
            )
  

    rf1 = _first(msg, "RF1")
    priority = specialty = None
    if rf1 is not None:
        priority = _PRIORITY_MAP.get((_field(rf1, 2) or "").upper())
        specialty = _field(rf1, 3, 2) or _field(rf1, 3, 1)

    diagnoses = []
    for seg in _all(msg, "DG1") or []:
        code = _field(seg, 3, 1)
        if code:
            diagnoses.append(Diagnosis(code=code, display=_field(seg, 3, 2)))

    notes = []
    for seg in _all(msg, "NTE") or []:
        note = _field(seg, 3)
        if note:
            notes.append(note)

    return ParsedReferral(
        message_control_id=control_id,
        sending_application=_field(msh, 3),
        sending_facility=_field(msh, 4),
        receiving_application=_field(msh, 5),
        receiving_facility=_field(msh, 6),
        patient=patient,
        referring_provider=referring_provider,
        referred_to_provider=referred_to_provider,
        hl7_priority=priority,
        specialty=specialty,
        diagnoses=diagnoses,
        clinical_notes="\n".join(notes),
    )
