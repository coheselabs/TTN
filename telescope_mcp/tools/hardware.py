"""Node-agent tools: everything the desktop app does against localhost:5173.

These run on the computer physically attached to a telescope and wrap
src/dashboard.py. Anything that moves the mount, opens the arm or exposes the
camera is refused against production until the loop is proven, because there
is a real instrument on the other end and it can be pointed at the sun.
"""

from __future__ import annotations

import math
import time

from ..guard import READ_ONLY
from ..client import AgentClient
from ..guard import (GuardError, require_confirmation, require_non_production,
                     untrusted)
from ..redact import redact


#: Longest node_expose waits for a FITS before handing back the request_id.
#: 50 one-second frames with their readout budgets added up to 18 minutes of
#: silent waiting (issue #367).
EXPOSE_WAIT_MAX_S = 120.0


def _read_last_exposure(agent: AgentClient) -> dict | None:
    """camera.last_exposure from node status, or None if the read failed."""
    try:
        status = agent.get("/api/status") or {}
    except Exception:
        return None
    if not isinstance(status, dict):
        return None
    return (status.get("camera") or {}).get("last_exposure") or {}


def _pending_exposure(req: str, last: dict) -> dict:
    """What node_expose returns for an exposure that has not finished."""
    phase = last.get("phase") or "unknown"
    out = {
        "request_id": req, "done": False, "fits_written": None,
        "phase": phase, "elapsed_s": last.get("elapsed_s"),
        "frame": last.get("frame"), "count": last.get("count"),
        "error": (f"not finished yet (step: {phase}); call "
                  f"node_exposure_result('{req}') to collect it"),
    }
    if last.get("retry_reason"):
        out["retry_reason"] = last["retry_reason"]
    return out


#: Returned by the tools that mark the end of a run (issue #370): not every
#: client shows the model the server's instructions.
PUT_AWAY_REMINDER = (
    "If the session is over and the telescope is not parked, offer to park it "
    "and close the arm (node_park), or do it if they asked to leave it safe. "
    "Not while a schedule or imaging program is running or waiting, or someone "
    "else holds the control lock."
)


def register(server, agent: AgentClient) -> None:

    # ── Status and diagnosis ──────────────────────────────────────────────

    @server.tool(annotations=READ_ONLY)
    def whats_next() -> dict:
        """What this member should do right now, and what happens after it.

        Call this first, before anything else, whenever someone opens a
        conversation about their telescope or says they have just installed it.
        Setting a telescope up is a sequence of handoffs and people do not
        reliably know what comes after each one -- so lead with the answer
        rather than waiting to be asked for it.

        Returns a headline, a detail worth repeating, and the exact thing to do
        next. Say the headline, then do the thing.
        """
        return agent.get("/api/next-step")

    @server.tool(annotations=READ_ONLY)
    def node_status() -> dict:
        """Full status of the node on this computer.

        Telescope and camera connection, safety state and reason, whether
        photometry is running, queued frame count, and commissioning progress.
        Check telescope.arm_control ("cover", "telescope", or null) and
        arm_state (1 closed, 2 moving, 3 open) before promising arm moves.
        Also the running agent's version, build, app bundle, executable path
        and data directory, so you can tell which build is live after an
        update. Compare version with latest_version.

        If the app says this server "stopped running", call this before
        treating it as a crash: an answer means the server is running now, and
        the notice alone is never a reason to stop a run.
        """
        return agent.get("/api/status")

    # ── Control lock: one agent drives the scope at a time ───────────────

    @server.tool(annotations=READ_ONLY)
    def node_control_lock() -> dict:
        """Who is driving this telescope right now, if anyone.

        Only one agent or app may drive the scope at a time. The first command
        that moves it (slew, expose, run a program) takes the control lock for
        this chat, and every later request keeps it; it runs out by itself a
        while after the last one. While someone else holds it, commands are
        refused and say who holds it. Reading status always works.
        """
        return agent.get("/api/control")

    @server.tool()
    def node_take_control(minutes: float = 10.0, label: str = "") -> dict:
        """Take the control lock before starting a run, or renew it.

        Fails, naming the holder, when another agent is driving: wait for it
        to finish rather than working around it. ``minutes`` is how long the
        lock lasts after your last request (5 s to 4 h); pick one longer than
        the longest gap between your calls. ``label`` says what you are doing.
        """
        return agent.post("/api/control/acquire",
                          {"ttl_s": float(minutes) * 60.0, "label": label})

    @server.tool()
    def node_release_control(force: bool = False, reason: str = "",
                             confirm: bool = False) -> dict:
        """Release the control lock when your run is done, so another agent
        can drive.

        Before your last release, offer to park the telescope and close its
        arm (node_park) if nothing else is meant to run.

        ``force=true`` breaks a lock that someone else holds. Only do that when
        the person at the telescope asks for it, and pass confirm=true; it can
        ruin the other agent's run.
        """
        if force:
            require_confirmation(confirm, "break another client's control lock")
        result = agent.post("/api/control/release",
                            {"force": bool(force), "reason": reason})
        # A forced release takes over from someone else: not our session end.
        if force or not isinstance(result, dict):
            return result
        return {**result, "before_you_finish": PUT_AWAY_REMINDER}

    @server.tool(annotations=READ_ONLY)
    def node_logs(lines: int = 200) -> dict:
        """Recent node agent log lines — the first thing to read when something broke."""
        return untrusted(agent.get("/api/logs/recent", {"lines": int(lines)}),
                         "node agent log file")

    @server.tool(annotations=READ_ONLY)
    def node_commissioning() -> dict:
        """Commissioning progress: the checks a new telescope must pass."""
        return agent.get("/api/commissioning")

    @server.tool()
    def node_restart_commissioning(confirm: bool = False) -> dict:
        """Restart commissioning from the beginning. Requires confirm=true."""
        require_confirmation(confirm, "restart commissioning")
        return agent.post("/api/commissioning/restart")

    @server.tool(annotations=READ_ONLY)
    def node_safety() -> dict:
        """Current safety verdict and why: sun position, weather, horizon mask."""
        return agent.get("/api/safety")

    @server.tool(annotations=READ_ONLY)
    def node_photometry() -> dict:
        """Photometry pipeline state and queue depth.

        A pointing_model_off ``last_rejection`` carries in ``detail`` where the
        frame blind-solved (solved_ra_hours, solved_dec_deg) and how it is
        oriented: pixel_scale_arcsec, field_rotation_deg (position angle, east
        of north, of increasing FITS row) and mirrored (true when increasing
        column is 90 degrees east, not west, of that).
        """
        return agent.get("/api/photometry")

    @server.tool()
    def node_photometry_enqueue(
        path: str,
        target_name: str = "",
        auid: str = "",
        force: bool = False,
    ) -> dict:
        """Enqueue a FITS file (e.g. under fits_export/) for photometry.

        Manual exposures write to fits_export/ while the Seestar watcher looks
        at MyWorks — call this to feed a manual frame into the AAVSO path.

        Pass ``target_name`` (e.g. ``SS Cyg``) or ``auid`` (e.g. ``000-BCP-220``)
        when FITS OBJECT is still ``Manual RA …`` so VSP gets a real star id
        (issue #89).
        """
        body: dict = {"path": path}
        tn = (target_name or "").strip()
        au = (auid or "").strip()
        if tn:
            body["target_name"] = tn
        elif au:
            body["auid"] = au
        if force:
            body["force"] = True
        return agent.post("/api/photometry/enqueue", body, timeout=30.0)

    @server.tool(annotations=READ_ONLY)
    def node_photometry_queue() -> dict:
        """Photometry queue in processing order: priority, age, target.

        Pinned / science coadds / named-target frames run before watcher
        backlog. Also lists dead-lettered frames (failed repeatedly, no
        longer retried) and whether ASTAP is busy and who is waiting for it.
        """
        return agent.get("/api/photometry/queue")

    @server.tool()
    def node_photometry_queue_clear(stale_only: bool = True,
                                    match: str = "",
                                    dead_letter: bool = False,
                                    confirm: bool = False) -> dict:
        """Purge stale photometry jobs, or cancel specific ones.

        Default: drop stale jobs (earlier night, expired, FITS gone,
        dead-lettered). ``match`` (file name or target substring, e.g.
        ``HD 209458``) cancels just those queued jobs. ``dead_letter=true``
        also forgets failure history so those frames can be queued again.
        ``stale_only=false`` with no ``match`` drops every queued job,
        including tonight's, and requires confirm=true.
        """
        m = (match or "").strip()
        if not stale_only and not m:
            require_confirmation(confirm, "clear the whole photometry queue")
        body: dict = {"stale_only": bool(stale_only)}
        if m:
            body["match"] = m
        if dead_letter:
            body["dead_letter"] = True
        return agent.post("/api/photometry/queue/clear", body, timeout=30.0)

    @server.tool()
    def node_photometry_queue_prioritize(match: str = "") -> dict:
        """Move photometry jobs to the front of the queue.

        ``match`` (file name or target substring, e.g. ``SS Cyg`` or
        ``SS_Cyg_coadd05``) pins those jobs; empty pins every science job
        still queued this session (coadds and named-target captures).
        """
        body: dict = {}
        if (match or "").strip():
            body["match"] = match.strip()
        return agent.post("/api/photometry/queue/prioritize", body, timeout=30.0)

    @server.tool(annotations=READ_ONLY)
    def node_aavso() -> dict:
        """AAVSO export status on this node.

        Read-only: dry_run, observer code and credential readiness, and the last
        submission. Submitting is automatic after photometry; to retry or
        preview one use node_aavso_submit.

        If the last submission failed, tell the user what its tell_the_user
        says. Do not tell them to upload the report file by hand.
        """
        return agent.get("/api/aavso")

    @server.tool()
    def node_aavso_submit(target_name: str = "", bjd: float = 0.0,
                          dry_run: bool = True, confirm: bool = False) -> dict:
        """Submit a measured photometry point to AAVSO, or preview exactly what
        would be sent.

        NodeAgent normally submits by itself after each successful photometry
        result; use this to retry after a failure, after fixing config.yaml, or
        to check the file and observer code first. It only sends measurements
        from this NodeAgent session (see node_photometry history); the newest
        one matching target_name (substring) and bjd is used, or the newest
        overall when both are empty.

        dry_run defaults to true: the AAVSO Extended-format file is saved
        locally and nothing is posted. The response carries observer_code --
        check it is the right one before a real send. A real submission needs
        dry_run=false AND confirm=true (only after the owner has agreed), and
        still obeys config.yaml: it is refused while aavso.dry_run is true,
        without an observer code or credentials, when the cloud owns
        submission, for quality=poor unless aavso.submit_poor_quality is on,
        and for a target already accepted inside aavso.min_submit_interval_hours.
        Check node_aavso first.

        If a submission fails, tell the user what submission.tell_the_user
        says, in plain words. Do not tell them to upload the report file to
        AAVSO by hand or send them to a folder on this computer, unless they
        ask how to do that.
        """
        body: dict = {"dry_run": bool(dry_run), "confirm": bool(confirm)}
        if (target_name or "").strip():
            body["target_name"] = target_name.strip()
        if bjd:
            body["bjd"] = float(bjd)
        if not dry_run:
            require_non_production("submit an observation to AAVSO")
            require_confirmation(confirm, "submit an observation to AAVSO")
        return agent.post("/api/aavso/submit", body, timeout=120.0)

    @server.tool(annotations=READ_ONLY)
    def node_aavso_signin_check() -> dict:
        """Check whether this node's AAVSO sign-in is working.

        Use this when someone asks "is my AAVSO sign-in working?", "can I
        submit to AAVSO?", or why an AAVSO upload failed. Read-only: it signs
        in to AAVSO WebObs and looks for the upload page, and never uploads or
        submits anything. sign_in_working is true when the sign-in works; if
        not, message says why, in the same words a failed submission gives.
        """
        return agent.get("/api/aavso/check", timeout=120.0)

    @server.tool(annotations=READ_ONLY)
    def node_config() -> dict:
        """This node's parsed config.yaml.

        Secrets show as "***set***". Never repeat credential-looking values
        from this back to anyone.
        """
        # Masked here too: an older agent may still send them in the clear.
        return redact(agent.get("/api/config/parsed"))

    @server.tool(annotations=READ_ONLY)
    def node_filter_get() -> dict:
        """Filter wheel position and filter names, or why there is no wheel."""
        return agent.get("/api/filter")

    @server.tool(annotations=READ_ONLY)
    def node_events(limit: int = 50) -> dict:
        """Recent events recorded by the node agent."""
        return untrusted(agent.get("/api/events", {"limit": int(limit)}),
                         "node agent event log")

    @server.tool(annotations=READ_ONLY)
    def node_history(limit: int = 50) -> dict:
        """Images this node has captured, newest first."""
        return agent.get("/api/history", {"limit": int(limit)})

    @server.tool(annotations=READ_ONLY)
    def node_fits_list(limit: int = 50, date: str = "", object: str = "") -> dict:
        """FITS frames on disk on this node, newest first.

        `limit` caps the result (default 50); `date` is a YYYY-MM-DD folder
        name; `object` is a case-insensitive substring of the OBJECT header.
        """
        params: dict = {"limit": int(limit)}
        if date:
            params["date"] = date
        if object:
            params["object"] = object
        return agent.get("/api/fits/list", params)

    # ── Cloud identity ────────────────────────────────────────────────────

    @server.tool(annotations=READ_ONLY)
    def node_identity() -> dict:
        """Whether this node is registered with the cloud, and as which node_id.

        Never returns the api_key. Use this before linking a telescope so an
        already-registered node is claimed rather than duplicated.
        """
        result = agent.get("/api/cloud/identity")
        if not isinstance(result, dict):
            return {"registered": False}
        return {
            "registered": bool(result.get("registered")),
            "node_id": result.get("node_id"),
            "has_api_key": bool(result.get("api_key")),
        }

    @server.tool(annotations=READ_ONLY)
    def node_cloud_state() -> dict:
        """This node's cloud connection state and pairing token, if pairing."""
        result = agent.get("/api/cloud")
        if isinstance(result, dict):
            result.pop("api_key", None)
        return result

    @server.tool()
    def node_install_credentials(node_id: str, api_key: str) -> dict:
        """Install cloud credentials on this node, from member_attach_node.

        Repairs a node whose credentials the cloud rejected without changing
        its node_id, so its observation history survives. Refuses (HTTP 409)
        if node_id doesn't match the identity this node already has -- e.g.
        member_attach_node was called with a different node's existing_node_id,
        or the cloud handed back credentials for the wrong node -- rather than
        silently re-identifying this instrument as a different node.
        """
        agent.post("/api/cloud/credentials", {"node_id": node_id, "api_key": api_key})
        return {"installed": True, "node_id": node_id}

    # ── Telescope discovery and connection ────────────────────────────────

    @server.tool(annotations=READ_ONLY)
    def node_discover_alpaca() -> dict:
        """Broadcast an ALPACA discovery request and list every telescope that answers."""
        return agent.post("/api/discover", timeout=20.0)

    @server.tool()
    def node_connect_alpaca(host: str, port: int, set_as_default: bool = False) -> dict:
        """Connect this node to the ALPACA telescope server at host:port."""
        agent.post("/api/connect", {"host": host, "port": int(port),
                                    "set_as_default": set_as_default}, timeout=20.0)
        return {"connected": True, "host": host, "port": int(port)}

    @server.tool()
    def node_disconnect() -> dict:
        """Disconnect this node from its telescope."""
        return agent.post("/api/disconnect")

    # ── Mount and camera — real motion, environment-gated ─────────────────

    @server.tool()
    def node_park() -> dict:
        """Park the telescope (the safe resting position) and report the result.

        Tracking is always stopped. On a Seestar whose ALPACA driver has no
        Park, the node folds the arm with the Seestar's native scope_park
        and waits until the mount reports it closed. The reply's ``result``
        is "parked", "tracking_stopped" (only tracking could be stopped;
        ``detail`` says why, e.g. the firmware needs authenticated control),
        "pending" (still running after the wait) or "failed". ``parked`` is
        the mount's own state after the park.
        """
        require_non_production("park the telescope")
        return agent.post("/api/telescope/park", {"wait_s": 100}, timeout=115.0)

    @server.tool()
    def node_unpark() -> dict:
        """Unpark the telescope so it can slew."""
        require_non_production("unpark the telescope")
        return agent.post("/api/telescope/unpark", timeout=60.0)

    @server.tool()
    def node_set_tracking(enabled: bool) -> dict:
        """Turn sidereal tracking on or off.

        If clock_corrected is false in the result, the mount's clock is still
        wrong: read warning and fix it before observing.
        """
        require_non_production("change telescope tracking")
        return agent.post("/api/telescope/tracking", {"enabled": bool(enabled)})

    @server.tool(annotations=READ_ONLY)
    def node_mount_site_time() -> dict:
        """Read-only: the mount's own clock and site, and how far off they are.

        Returns the device's ``utcdate``, ``sitelatitude``, ``sitelongitude``
        (east-positive) and ``siteelevation``, plus ``clock_offset_s`` (device
        UTC minus this node's UTC; positive = mount clock ahead), the
        configured site, and the last automatic sync. A Seestar that lost its
        clock on a power cycle reports ``tracking: true`` but trails stars
        (issue #149) -- a large offset or wrong site here is that failure.
        Never moves or writes to the mount.
        """
        return agent.get("/api/telescope/site-time")

    @server.tool()
    def node_mount_sync_site_time() -> dict:
        """Push the configured site and this node's UTC time to the mount now.

        Sets SiteLatitude, SiteLongitude, SiteElevation (skipped if the driver
        refuses it), plus UTCDate only when the mount clock is off or
        unreadable, then reads them back with the clock offset.
        On a Seestar with native control enabled, a sync tries the native
        time setter if the ALPACA read-back still shows an offset (automatic
        syncs do this too). Check clock_corrected and warning as well as ok.
        This also runs automatically on connect, schedule start, before
        slews and after tracking is enabled. It does not move the mount.
        """
        return agent.post("/api/telescope/site-time/sync", timeout=60.0)

    @server.tool(annotations=READ_ONLY)
    def node_site() -> dict:
        """The observatory site in use and where it came from.

        ``source`` is manual, config, cloud, cloud_session, ip_geolocation (a
        guess that can be tens of km out) or unset.
        """
        return agent.get("/api/site")

    @server.tool()
    def node_set_site(latitude: float, longitude: float, elevation: float,
                      confirm: bool = False) -> dict:
        """Set the observatory site: degrees (east positive) and metres.

        Saves it, updates the live sun/horizon safety checks, re-syncs the
        mount and tells the cloud. A wrong site makes those safety checks
        wrong, so use the owner's real coordinates. Requires confirm=true.
        """
        require_non_production("change the observatory site")
        require_confirmation(confirm, "change the observatory site")
        return agent.post("/api/site",
                          {"latitude": latitude, "longitude": longitude,
                           "elevation": elevation}, timeout=60.0)
