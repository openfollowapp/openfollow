% # Discovered-peer rows fragment – see partials/diagnostics.tpl for why only this
% # region polls. Threaded context: ``local`` (this station's PeerInfo) + ``rows``
% # (``peer_reachability.PeerRow``: each other station and whether its web UI answers).
%# ``station_down`` means the pinned interface has no address. The displayed
%# address keeps its last known good value (the UI is usually still reachable
%# there), so the row says the identity behind it is down rather than showing a
%# number whose meaning changed with nothing to mark it.
% from bottle import html_escape
% station_down = get('station_down', False)
% _LOCK_SIGN = '<svg class="peer-lock" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" role="img" aria-label="Surface locked"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>'
% _ROW_CLASS = {'answers': 'online', 'checking': 'online', 'not_answering': 'caution', 'not_checked': 'caution', 'not_heard': 'offline'}
% _CHIP = {'not_answering': ('warn', 'Web UI not answering'), 'not_checked': ('warn', 'Not checked'), 'not_heard': ('off', 'Not heard')}
<div class="peer-item local{{' offline' if station_down else ''}}">
    <span class="peer-status">{{'○' if station_down else '●'}}</span>
    <span class="peer-name">{{local.name}} <em>(this station)</em>{{!_LOCK_SIGN if get('surface_locked', False) else ''}}</span>
    % if station_down:
    <span class="peer-address">Station default interface down</span>
    % else:
    <span class="peer-address">{{local.ip}}:{{local.web_port}}</span>
    % end
    <span class="peer-state"></span>
</div>

% for row in rows:
% # Every other station opens in a new window, one no longer heard at its last known address.
% peer = row.peer
% host = '[' + peer.ip + ']' if ':' in peer.ip else peer.ip
<a class="peer-item {{_ROW_CLASS[row.state]}}" href="http://{{host}}:{{peer.web_port}}/" target="_blank" rel="noopener noreferrer">
    <span class="peer-status">{{'○' if row.state == 'not_heard' else '●'}}</span>
    % version = '<span class="peer-version">Version ' + html_escape(row.other_version) + '</span>' if row.other_version else ''
    <span class="peer-name">{{peer.name}}{{!version}}<span class="visually-hidden"> (opens in a new window)</span></span>
    <span class="peer-address">{{peer.ip}}:{{peer.web_port}}</span>
    <span class="peer-state">
        % if row.state in _CHIP:
        <span class="stat-chip {{_CHIP[row.state][0]}}">{{_CHIP[row.state][1]}}</span>
        % end
        <span class="peer-detail">{{row.detail}}</span>
    </span>
</a>
% end

% if not rows:
<div class="no-peers">No other stations discovered yet. Make sure other OpenFollow instances are running on this network.</div>
% end
