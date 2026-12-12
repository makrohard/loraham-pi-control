"""ControllerService mixin: the GUI and system-dependency gates of a stack's install and start.

Adapters import lhpc.core.services only. Split from service_params.py unchanged."""
from __future__ import annotations

from . import deps
from . import instances as _instances
from .lifecycle import GROUP_MISSING_HINT, GROUP_RESTART_HINT


class DepsGatesMixin:

    def gui_unavailable_components(self, stack) -> tuple:
        """Component ids of `stack` that CANNOT work here because a GUI-only dependency of theirs is
        absent. GET-safe (composes `missing_requirements` only).

        This is the ONE predicate behind every GUI skip — auto-install planning and direct `lhpc
        build` both consult it BEFORE locks, markers or steps, so an unavailable GUI component is
        never discovered by letting pkg-config or an import fail mid-build."""
        out = []
        life = self._lifecycle()
        for c in stack.components:
            missing = life.missing_requirements(c)
            if any(getattr(r, "gui", False) for r in missing):
                out.append(c.id)
        return tuple(out)

    def gui_fallback_active(self, stack) -> bool:
        """True when `stack`'s MAIN component cannot run on THIS box because its GUI toolkit or
        a display is absent — the ONE condition under which an interactive terminal FALLBACK
        sibling may be offered.

        Where the GUI main IS usable it owns the shared configuration and the exclusive audio
        device, so the fallback is never presented, marked or pre-stepped: desktop behaviour
        stays exactly what it was before the fallback existed. Start and `_all_components_healthy`
        both consult this, so the two can never disagree about whether the fallback exists here."""
        main = next((c for c in stack.components if c.id == stack.main), None)
        if main is None or not main.gui_optional:
            return False
        if any(getattr(r, "gui", False)
               for r in self._lifecycle().missing_requirements(main)):
            return True
        return self.needs_display(main) and not self.display_available()

    def gui_skipped_stack(self, stack) -> bool:
        """True when a MANDATORY component of the stack is GUI-unavailable — the whole stack is then
        recorded skipped. An `optional` or `gui_optional` one (the voice GTK app is `gui_optional`) only removes itself: the stack stays
        fully usable headless through its CLI."""
        skip = set(self.gui_unavailable_components(stack))
        return any(c.id in skip and not (c.optional or c.gui_optional)
                   for c in stack.components)

    def missing_system_deps(self, target: str, source: str = "") -> list[dict]:
        """Unsatisfied INSTALL-time system dependencies (e.g. -dev packages) for a stack's components,
        with the command to install each. Empty = all satisfied. Run-time capabilities (`runtime`, e.g.
        group membership) are EXCLUDED — they gate start, not install/build, so they never block the
        install gate; they still surface in `system_deps`."""
        return [d for d in self.system_deps(target, source=source)
                if not d["satisfied"] and not d["runtime"] and not d.get("provisioned")]

    def install_dep_gate(self, target: str, source: str = "") -> dict:
        """Split the unsatisfied INSTALL-time deps of a stack into a hard-block set and a warn-only set.

        `block` = missing deps of a MANDATORY (non-optional) component — install must not proceed until
        they are satisfied. `warn` = missing deps of an OPTIONAL component — advisory only, the operator
        may proceed. Run-time capabilities (groups) are excluded from both (they gate start, not install).
        The SINGLE classifier reused by the CLI, web and auto-install gates. GET-safe (no subprocess).
        `source` = the install source about to be used (pinned | stable | dev); "" = each component's recorded one."""
        missing = self.missing_system_deps(target, source=source)
        # Unknown optionality defaults to mandatory (fail-safe: block rather than silently skip).
        return {"block": [d for d in missing if d.get("mandatory", True)],
                "warn": [d for d in missing if not d.get("mandatory", True)]}

    def system_deps(self, target: str, source: str = "") -> list[dict]:
        """ALL declared system requirements for a stack (dev packages, headers,
        device nodes) with their satisfied state + install command — for the app
        tab ('Installed' vs a copyable install command) and the install gate.
        `mandatory` = declared by a component that is BOTH non-optional and non-GUI. `gui` = EVERY
        declaration marks it GUI-only (core wins). Both are derived from all declarations after the
        sweep, so neither depends on manifest declaration order. A requirement that does not hold on the install
        source (`source`, else the component's own, `Requirement.holds_on`) is left out."""
        life = self._lifecycle()
        s = _instances.stack_as(self, self.stack(target), _instances.in_use)     # B1 note M7: the backends in use
        out, by_key, decls, not_here = [], {}, {}, set()
        for c in (s.components if s else ()):
            missing = life.missing_requirements(c)
            src = source or deps.requirement_source(self, c)
            for req in c.requires:
                key = req.install or req.cmd or req.check_file or req.absent_file
                if not key:
                    continue
                # CONDITIONAL soft dependency: `gpsd` is only real when the configured
                # position source is a gpsd on THIS box. Dropped entirely otherwise — a
                # remote-gpsd operator has nothing to install here, and surfacing it made the
                # install/start gate demand a package the box does not need.
                if getattr(req, "gps", False) and not self._local_gpsd_needed():
                    continue
                if not req.holds_on(src):                  # e.g. a build tool on the binary lane
                    continue
                is_gui = bool(getattr(req, "gui", False))
                # ORDER-INDEPENDENT MERGE: collect the raw declaration facts here and derive
                # `gui` / `mandatory` from ALL of them after the sweep (below). Deriving them
                # incrementally made the verdict depend on which component declared the dep first.
                decls.setdefault(key, []).append((is_gui, bool(c.optional)))
                if key in by_key:
                    continue
                sat = req not in missing
                # Groups req: append the STATE-specific hint (never both). "granted, restart pending"
                # (configured but not yet effective) suppresses the usermod command — re-granting is not
                # the fix; "not a member" keeps it. (Still runtime=True, so never in the install gate.)
                pending = (not sat) and bool(req.groups) and life.group_grant_pending(req)
                what = req.note or req.cmd or req.check_file or req.absent_file
                if req.groups and not sat:
                    what = f"{what} — {GROUP_RESTART_HINT if pending else GROUP_MISSING_HINT}"
                # A stack backend this machine cannot run (the platform support list): its devices have no remedy
                # here (the manifest's is the Pi's config.txt), so they carry the list's reason instead of a
                # command and only warn (the list's "never a refusal").
                no_device_here = _instances.device_reason(self, s, req)
                if no_device_here:
                    what = f"{no_device_here} — {what}"
                    not_here.add(key)
                entry = {"what": what,
                         "install": "" if pending or no_device_here else req.install,
                         "satisfied": sat,
                         # run-time capabilities (group membership AND a must-not-run service) gate start,
                         # not install -> excluded from the install gate, still surfaced here.
                         "runtime": bool(req.groups or req.absent_file),
                         # GUI-ONLY: opt-in by design, so it is WARN-only in the install gate —
                         # visible and actionable, but a headless box is not "missing a mandatory
                         # dependency" for lacking a toolkit it can never use.
                         "gui": is_gui,
                         # a MANAGED tool provisioned into the runtime root by the build/setup step does
                         # not exist until `lhpc build`, so it must NOT block install (still gates start).
                         "provisioned": bool(req.provisioned),
                         "mandatory": False}                # derived below from ALL declarations
                by_key[key] = entry
                out.append(entry)
        # CORE WINS, order-independently: a dep is GUI-only only when EVERY declaration marks it gui
        # (AND-merge), and it is mandatory only when some declaration is BOTH non-optional AND
        # non-GUI. One plain declaration therefore restores full mandatory semantics no matter where
        # it appears in the manifest.
        for key, entry in by_key.items():
            ds = decls.get(key, ())
            entry["gui"] = bool(ds) and all(g for g, _o in ds)
            entry["mandatory"] = key not in not_here and any((not g) and (not o) for g, o in ds)
        return out
