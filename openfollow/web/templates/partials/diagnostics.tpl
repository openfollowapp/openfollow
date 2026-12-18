% # Status & Diagnostics. Two layers: (1) the live boxes (polled every second on
% # their own, see ``#diagnostics-live`` below) show live state without
% # leaving the Overview tab; (2) action buttons
% # (Download bundle / Test peers / restart and shut down) trigger one-shot endpoints.
% # Avoids JS on debug surface (network/discovery broken → htmx broken too);
% # Download button is plain <a> that works without JS; output in <pre>
% # slots survives partial degradation.
% #
% # Only the live boxes poll/swap (see ``#diagnostics-live`` below + the
% # ``partials/diagnostics_cards`` fragment); the section shell and the
% # bundle/probe tools stay put across the 1 s tick.
% #
% # Threaded from the route handler: ``stats`` (the runtime snapshot),
% # ``cards`` (web port, uptime, beacon health, peer count),
% # ``local`` / ``peers`` / ``station_down`` for the Station Network box,
% # and ``station_power`` (the station actions this station may take).

%# The Overview tab's only section: always open, so it has no fold key.
<div class="section" id="diagnostics-section" data-help="diagnostics">
    <div class="section-head">
        <h2>Status &amp; Diagnostics</h2>
    </div>

    %# Read-only peer discovery. Only its rows poll, every 5 s, apart from the boxes'
    %# 1 s swap: each swap rebuilds the station links and drops keyboard focus.
    <section class="stat-panel stations-box">
        <div class="stat-panel-head">
            <h3 class="stat-panel-title">Station Network</h3>
        </div>
        <div class="peers-list" id="overview-peers"
             hx-get="/section/overview"
             hx-trigger="every 5s [pollShown(this)], poll-shown[pollShown(this)] from:body"
             hx-swap="innerHTML">
            % include('partials/overview_peers.tpl', local=local, peers=peers, station_down=station_down)
        </div>
    </section>

    %# The poll target sits inside the section, so the head and the tools
    %# below are never rebuilt and the section does not flicker.
    <div id="diagnostics-live"
         hx-get="/section/diagnostics"
         hx-trigger="every 1s [pollShown(this)], poll-shown[pollShown(this)] from:body"
         hx-swap="innerHTML">
        % include('partials/diagnostics_cards.tpl', stats=stats, cards=cards)
    </div>
    % include('partials/diagnostics_alerts.tpl', stats=stats)

    %# Its own 10 s poll: listing USB storage devices and reading a mount can take seconds.
    <div id="diagnostics-storage"
         hx-get="/section/diagnostics/storage"
         hx-include="#diagnostics-storage-key"
         hx-trigger="load, every 10s [pollShown(this)], poll-shown[pollShown(this)] from:body"
         hx-swap="innerHTML">
        % include('partials/diagnostics_storage.tpl', report=None)
    </div>
    % include('partials/diagnostics_storage_alerts.tpl', alerts=(), key='', oob=False)

    <div class="group" style="margin-top: 1.5rem;">
        <h3 class="group-title">Bundle &amp; tools</h3>
        <div class="row">
            <a class="save-btn btn-link" href="/api/diagnostics/bundle" download>
                Download diagnostics bundle
            </a>
            %# Its dialog's steps live in ``base.tpl``.
            <button type="button" class="secondary" onclick="openfollowSaveToDrive()">
                Save to USB storage device
            </button>
            <button type="button" class="secondary"
                    hx-post="/api/diagnostics/test-peers"
                    hx-target="#diagnostics-probe-results"
                    hx-swap="innerHTML">
                Test peer connectivity
            </button>
        </div>
        %# Operator-loaded peer probe results. The 1 s poll only swaps
        %# ``#diagnostics-live`` above, so this slot keeps whatever the
        %# operator loaded without needing ``hx-preserve``.
        <div id="diagnostics-probe-results" class="row" style="margin-top: 0.6rem;"></div>
    </div>

    %# A station action this station cannot take is left out, not shown as unavailable.
    % _power = get('station_power', frozenset())
    <div class="group" id="diagnostics-power">
        <h3 class="group-title">Restart and shut down</h3>
        <div class="row">
            <button type="button" class="secondary"
                    onclick="openfollowRestart({title: 'Restart OpenFollow?', message: 'Outputs pause until OpenFollow is back.'})">Restart OpenFollow</button>
            % if 'restart' in _power:
            <button type="button" class="secondary" onclick="openfollowStationRestart()">Restart Station</button>
            % end
            % if 'shutdown' in _power:
            <button type="button" class="secondary" onclick="openfollowStationShutdown()">Shut Down Station</button>
            % end
        </div>
    </div>
</div>
