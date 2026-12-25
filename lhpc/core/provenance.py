"""Source provenance policy and optional signed-commit/tag verification. The statuses:

  * ``pinned-verified``       HEAD is exactly the pin (the manifest pin or the planned commit); no trusted signer
                              is configured.
  * ``signature-verified``    ...and the pin is signed by a configured trusted signer.
  * ``signature-unavailable`` at the pin, but signers are configured and none verified: refused.
  * ``user-pin``              HEAD is exactly the commit that the user pinned (lane "manual"), not the manifest's; no
                              trusted signer is configured. Allowed, not production-safe.
  * ``mutable-dev`` / ``mutable-stable``  the operator chose a mutable branch: allowed, not production-safe.
  * ``artifact-head``         a declared artifact source: the same default-branch artifact for every selector.
  * ``unverified-blocked``    no pin, HEAD not at the pin, or HEAD not at the planned commit: refused.

`git`'s machine-readable GPG status is parsed from ``verify-*  --raw`` output; a signature
counts only when git exits 0 and a VALIDSIG fingerprint matches a configured trusted fingerprint.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import source_registry

# A GPG v4 primary-key fingerprint is 40 hex chars (spaces allowed as visual grouping).
_FPR_RE = re.compile(r"[0-9A-F]{40}")


def load_trusted_signers(config) -> tuple[list[str], list[str]]:
    """Read `[provenance].trusted_signers` (a list of 40-hex GPG fingerprints) from runtime
    config. Returns (fingerprints, diagnostics): entries are upper-cased, space-stripped and deduped; a
    non-list value, a non-string entry or a malformed fingerprint is dropped with a diagnostic."""
    diags: list[str] = []
    raw = config.get("provenance", "trusted_signers", None) if config is not None else None
    if raw is None:
        return [], diags
    if not isinstance(raw, (list, tuple)):
        return [], [f"ignored non-list [provenance].trusted_signers ({type(raw).__name__})"]
    seen, out = set(), []
    for item in raw:
        if not isinstance(item, str):
            diags.append(f"ignored non-string trusted signer ({type(item).__name__})")
            continue
        fpr = item.strip().replace(" ", "").upper()
        if not _FPR_RE.fullmatch(fpr):
            diags.append(f"ignored malformed signer fingerprint {item!r}")
            continue
        if fpr not in seen:
            seen.add(fpr)
            out.append(fpr)
    return out, diags


PINNED_VERIFIED = "pinned-verified"
SIGNATURE_VERIFIED = "signature-verified"
SIGNATURE_UNAVAILABLE = "signature-unavailable"
USER_PIN = "user-pin"
MUTABLE_DEV = "mutable-dev"
MUTABLE_STABLE = "mutable-stable"
UNVERIFIED_BLOCKED = "unverified-blocked"
ARTIFACT_HEAD = "artifact-head"



@dataclass(frozen=True)
class ProvenanceResult:
    status: str
    ok: bool                 # the requested source selection may proceed
    production_safe: bool
    detail: str

    @property
    def signed(self) -> bool:
        return self.status == SIGNATURE_VERIFIED


def verify_signature(runner, dest: str, ref: str, trusted_fingerprints,
                     is_tag: bool = False) -> tuple[bool, str]:
    """Verify a commit/tag GPG signature via git. A signature counts ONLY when git exits 0
    AND a VALIDSIG fingerprint matches a configured trusted signer. The runner is injectable."""
    trusted = {f.strip().upper() for f in (trusted_fingerprints or ()) if f.strip()}
    if not trusted:
        return False, "no trusted signer fingerprints configured"
    cmd = ["git", "-C", dest, "verify-tag" if is_tag else "verify-commit", "--raw", ref]
    r = runner.run(cmd, timeout=20)
    blob = (r.stderr or "") + "\n" + (r.stdout or "")   # git prints GPG status to stderr
    for line in blob.splitlines():
        parts = line.split()
        if "VALIDSIG" in parts:
            i = parts.index("VALIDSIG")
            fpr = parts[i + 1].upper() if i + 1 < len(parts) else ""
            # The VALIDSIG line's last token is the primary-key fingerprint; accept either.
            if r.returncode == 0 and ({fpr, parts[-1].upper()} & trusted):
                return True, f"good signature from trusted key {fpr[:16]}…"
    return False, "no valid signature from a trusted signer"


def evaluate(runner, dest: str, spec, source: str,
             trusted_fingerprints=(), expected_commit: str = "") -> ProvenanceResult:
    """Provenance of the activated source at `dest` for the requested `source`
    selection ('pinned' | 'dev' | 'stable' | 'manual'). `spec` is the component's source spec
    (with `pin_commit` / `pin_tag`). `expected_commit`, when given, is the planned commit: HEAD must equal it for
    every selector, and it replaces the manifest pin for the 'pinned' and 'manual' check."""
    frozen_note = ""
    if expected_commit and (getattr(spec, "artifact", False) or source in ("dev",
                                                                           "stable")):
        # A planned commit for an artifact, 'dev' or 'stable' source: HEAD must equal it.
        head = source_registry.head(runner, dest)
        if not head:
            return ProvenanceResult(UNVERIFIED_BLOCKED, False, True,
                                    "no verifiable immutable identity (not a Git "
                                    "checkout) — refusing under a planned commit")
        if head != expected_commit:
            return ProvenanceResult(UNVERIFIED_BLOCKED, False, True,
                                    f"HEAD {head[:9]} differs from the "
                                    f"planned commit {expected_commit[:9]} — "
                                    "refusing")
        frozen_note = (f"; exact planned commit {expected_commit[:9]} verified")
    if getattr(spec, "artifact", False):
        # A declared artifact source: every selector installs the same default-branch artifact; never
        # production-safe.
        if frozen_note:
            # With a planned commit the detail names that commit, not the current default branch.
            return ProvenanceResult(ARTIFACT_HEAD, True, False,
                                    "declared artifact default-branch commit FROZEN for "
                                    f"this auto-install run ({expected_commit[:9]})")
        return ProvenanceResult(ARTIFACT_HEAD, True, False,
                                "declared artifact source — installs the maintainer's "
                                "current default branch (same for every selector)")
    if source == "dev":
        return ProvenanceResult(MUTABLE_DEV, True, False,
                                "explicit mutable dev branch — NOT production-safe"
                                + frozen_note)
    if source == "stable":
        return ProvenanceResult(MUTABLE_STABLE, True, False,
                                "explicit mutable stable branch — NOT production-safe"
                                + frozen_note)
    # 'pinned' (Known working) and 'manual': HEAD must equal the planned commit, else the manifest pin.
    pin = expected_commit or (getattr(spec, "pin_commit", "") if spec else "")
    label = "planned commit" if expected_commit else "pinned commit"
    if not pin:
        return ProvenanceResult(UNVERIFIED_BLOCKED, False, False,
                                "no configured pin commit — not production-safe; choose "
                                "'dev' or 'stable' explicitly to use a mutable branch")
    head = source_registry.head(runner, dest, 10)
    if head != pin:
        return ProvenanceResult(UNVERIFIED_BLOCKED, False, False,
                                f"HEAD {head or '?'} != {label} {pin} (not at the pin)"
                                + ("" if expected_commit else "; to go back to it: choose Known working "
                                   "(lhpc update <stack> --source pinned)"))
    if not trusted_fingerprints and source == "manual" and pin != spec.pin_commit:
        return ProvenanceResult(USER_PIN, True, False, f"at your pin {pin[:12]} (no trusted signer configured)")
    if not trusted_fingerprints:
        return ProvenanceResult(PINNED_VERIFIED, True, True,
                                f"at {label} {pin[:12]} (no trusted signer configured)")
    # Only the manifest pin uses its `pin_tag`; a planned commit is checked by its own signature.
    tag = "" if expected_commit else (getattr(spec, "pin_tag", "") if spec else "")
    if tag:
        # A tag's signature covers the pin only when the tag points AT the pin. A tag on another
        # commit, or a `pin_tag` that is no tag object (a `git describe` string, which git
        # resolves even under refs/tags/, or a lightweight tag), falls back to the pin commit's
        # own signature. `^{tag}` admits only a tag object.
        r = runner.run(["git", "-C", dest, "rev-parse", "--verify", "-q",
                        f"refs/tags/{tag}^{{tag}}^{{commit}}"], timeout=10)
        tag = f"refs/tags/{tag}" if r.returncode == 0 and r.stdout.strip() == pin else ""
    signed, why = verify_signature(runner, dest, tag or pin, trusted_fingerprints,
                                   is_tag=bool(tag))
    if signed:
        return ProvenanceResult(SIGNATURE_VERIFIED, True, True,
                                f"at {label} {pin[:12]}; {why}")
    return ProvenanceResult(SIGNATURE_UNAVAILABLE, False, True,
                            f"at {label} {pin[:12]}; signature NOT verified ({why}) — trusted signers "
                            "are configured, so the source is refused: sign the pin, or remove "
                            "[provenance].trusted_signers")
