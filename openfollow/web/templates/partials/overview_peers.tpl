% # Discovered-peer rows fragment – see partials/diagnostics.tpl for why only this
% # region polls. Threaded context: ``local`` (this station's PeerInfo) + ``peers``.
%# ``station_down`` means the pinned interface has no address. The displayed
%# address keeps its last known good value (the UI is usually still reachable
%# there), so the row says the identity behind it is down rather than showing a
%# number whose meaning changed with nothing to mark it.
% station_down = get('station_down', False)
% _LOCK_SIGN = '<svg class="peer-lock" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" role="img" aria-label="Surface locked"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>'
<div class="peer-item local{{' offline' if station_down else ''}}">
    <span class="peer-status">{{'○' if station_down else '●'}}</span>
    <span class="peer-name">{{local.name}} <em>(this station)</em>{{!_LOCK_SIGN if get('surface_locked', False) else ''}}</span>
    % if station_down:
    <span class="peer-address">Station default interface down</span>
    % else:
    <span class="peer-address">{{local.ip}}:{{local.web_port}}</span>
    % end
</div>

% for peer in peers:
% # Every other station opens in a new window, offline ones at their last known address.
% host = '[' + peer.ip + ']' if ':' in peer.ip else peer.ip
<a class="peer-item {{'online' if peer.is_online else 'offline'}}" href="http://{{host}}:{{peer.web_port}}/" target="_blank" rel="noopener noreferrer">
    <span class="peer-status">{{'●' if peer.is_online else '○'}}</span>
    <span class="peer-name">{{peer.name}}<span class="visually-hidden"> (opens in a new window)</span></span>
    <span class="peer-address">{{peer.ip}}:{{peer.web_port}}</span>
</a>
% end

% if not peers:
<div class="no-peers">No other stations discovered yet. Make sure other OpenFollow instances are running on this network.</div>
% end
