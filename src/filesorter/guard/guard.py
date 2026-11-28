"""Guard evaluation: run every applicable rule and aggregate the findings."""

from __future__ import annotations

from typing import Any

from filesorter.fsutil.probe import FsProbe
from filesorter.guard.rules import RULES
from filesorter.models import ActionRequest, GuardFinding, GuardStatus, Verdict


def evaluate(req: ActionRequest, probe: FsProbe, settings: Any) -> Verdict:
    """Evaluate ``req``. Findings are ordered blocks first (stable within a severity).

    Fails closed: a rule that raises produces a ``block`` finding with that rule's code.
    """
    findings: list[GuardFinding] = []
    for code, ops, rule in RULES:
        if req.op not in ops:
            continue
        try:
            finding = rule(req, probe, settings)
        except Exception as e:  # noqa: BLE001 - any failure must block, never pass
            finding = GuardFinding(code, "block", f"guard rule failed ({type(e).__name__}): {e}")
        if finding is not None:
            findings.append(finding)
    findings.sort(key=lambda f: 0 if f.severity == "block" else 1)
    if any(f.severity == "block" for f in findings):
        status = GuardStatus.BLOCKED
    elif findings:
        status = GuardStatus.WARN
    else:
        status = GuardStatus.OK
    return Verdict(status=status, findings=tuple(findings))
