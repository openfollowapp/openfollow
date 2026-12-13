%# Network Interface configuration.
%#
%# The card is the list of every interface on the station, each a collapsible
%# row carrying its own editor – the same shape as OSC Transmitters. Expansion
%# is the browser's to remember (``data-adv-key``), so the 5s poll refreshes
%# addresses without closing the row an operator is reading.
%#
%# The poll swaps ``#net-iface-list`` alone, not the whole card: everything
%# else here is the operator's own state – a half-typed Add VLAN entry, the
%# button that revealed it, the banner reporting what their last action did –
%# and a refresh of the adapter addresses has no business clearing any of it.
%#
%# Editing is per row: an expanded row reads out its settings with an Edit
%# button, and Edit swaps that one row into Apply / Renew / Cancel. Each row is
%# its own form, so the interface it writes to is the one named in its summary.
%# ``editing_iface`` names the row being edited; every other row stays
%# read-only, and a card with none live-polls its addresses.
%#
%# Rendered into the #network-interface region (heading + fold live in
%# general.tpl), swapped in place on toggle / apply / renew.
%#
%# Tolerant of missing context: callers without ``net`` get the unavailable
%# state instead of a NameError.
% _net = net if defined('net') else {"available": False, "writable": False, "editable": False}
% _writable = _net.get("writable")
% _editable = bool(_net.get("editable") and _writable)
% _banner = _net.get("banner")
% _rows = _net.get("iface_rows", [])
% _session = _net.get("session_iface", "")
% _session_addr = _net.get("session_address", "")
% _editing = _net.get("editing_iface", "")
% _polls = _net.get("available") and not _editable
% _simple = _net.get("mode", "advanced") == "simple"
%# Offered whenever the host is writable: creating a link is its own confirmed
%# action, not something a row's Edit button gates. On a read-only or
%# non-NetworkManager stack the controls are omitted entirely.
% _vlan_parents = _net.get("vlan_parents", [])
% _vlan_add = bool(_writable and _net.get("supports_vlans") and _vlan_parents)
%# A refused Create comes back with what was entered, so the block reopens
%# rather than making the operator retype it.
% _vform = _net.get("vlan_form") or {}
% _vopen = bool(_vform)
%# A label save or Forget re-renders the card, so it carries what the open edit
%# row and Add VLAN form hold, and the re-render puts it back.
% _keep = ".net-iface-row[data-mode='edit'] .net-iface-form [name]:not([name='iface']), #net-vlan-add:not([hidden]) [name]"
<div id="network-config-section" class="network-config"
% if _polls:
     hx-get="/section/network/status" hx-trigger="every 5s [netLabelsIdle() && pollShown(this)], poll-shown[netLabelsIdle() && pollShown(this)] from:body"
     hx-select="#net-iface-list" hx-target="#net-iface-list" hx-swap="outerHTML"
     %# Kept to the poll: inherited, ``hx-select`` cut every control's response
     %# down to the list, which then replaced the whole card.
     hx-disinherit="hx-select hx-target hx-swap"
% end
     >
    % if _banner:
    % _bkind = _banner.get('kind', 'info')
    <div class="network-banner network-banner-{{_bkind}}" role="{{'alert' if _bkind == 'error' else 'status'}}">{{_banner.get('text', '')}}</div>
    % end
    %# Outside the polled list, so a poll during a slow request leaves it alone.
    <div id="net-busy" class="network-banner network-banner-info network-banner-busy" role="status" hidden>
        <span class="modal-spinner" aria-hidden="true"></span><span class="net-busy-text"></span>
    </div>

    %# The mode decides what the rest of the page shows, so switching reloads it.
    %# Switching to Simple is confirmed when it clears a pin or removes a VLAN.
    <div class="group">
        <div class="network-grid">
            <label id="net-mode-label">Network mode</label>
            <div class="seg-toggle net-mode-switch" role="radiogroup" aria-labelledby="net-mode-label"
                 data-mode="{{_net.get('mode', 'advanced')}}">
                <label class="seg-option">
                    <input type="radio" name="network_mode" value="simple" {{'checked' if _simple else ''}}
                           onchange="netSwitchMode(this)">
                    <span><strong>Simple</strong></span>
                </label>
                <label class="seg-option">
                    <input type="radio" name="network_mode" value="advanced" {{'' if _simple else 'checked'}}
                           onchange="netSwitchMode(this)">
                    <span><strong>Advanced</strong></span>
                </label>
            </div>
            % if _simple and "station_options" in _net:
            %# Every plane follows this one interface; a pick is confirmed first
            %# (``netConfirmStation``), which then sends ``net-station-confirmed``.
            % _station = _net.get("station_iface", "")
            % _auto = _net.get("station_auto", "")
            % _shown = _net.get("station_names", {})
            % _auto_text = ('Automatic (' + _shown.get(_auto, _auto) + ')') if _auto else 'Automatic'
            % _from = _station or _auto
            <label for="net-station-iface">Interface</label>
            %# A refused pick puts the picker back on the interface in force.
            <form class="net-station-form" hx-post="/section/network/station" hx-target="#network-interface"
                  hx-swap="innerHTML" hx-trigger="net-station-confirmed" data-busy-text="Moving all traffic to the chosen interface…"
                  hx-on::after-request="if (!event.detail.successful) this.reset()">
                <select id="net-station-iface" name="psn_source_iface" onchange="netConfirmStation(this)"
                        data-from="{{_shown.get(_from, _from)}}" {{'data-web-everywhere' if _net.get('web_everywhere') else ''}}>
                    <option value="" {{'' if _station else 'selected '}}data-name="{{_auto_text}}">{{_auto_text}}</option>
                    % for _oname, _oaddr in _net.get("station_options", []):
                    <option value="{{_oname}}" {{'selected ' if _oname == _station else ''}}data-name="{{_shown.get(_oname, _oname)}}">{{_shown.get(_oname, _oname)}} – {{_oaddr or 'no address'}}</option>
                    % end
                </select>
            </form>
            % end
        </div>
        % if _simple and _net.get("web_restart_pending"):
        <div class="notice warning" role="status">The web UI answers on one interface until OpenFollow restarts.
            <div class="actions">
                <button type="button" class="danger"
                        onclick="openfollowRestart({title: 'Restart OpenFollow?', message: 'Outputs pause until OpenFollow is back.', note: NET_MOVED_NOTE, step: NET_MOVED_STEP})">Restart OpenFollow</button>
            </div>
        </div>
        % end
        % _leftover = _net.get("leftover_vlans", []) if _simple else []
        % if _leftover:
        <div class="notice warning" role="status">{{', '.join(_leftover)}} {{'is' if len(_leftover) == 1 else 'are'}} still on this station.
            <div class="notice-sub">Remove {{'it' if len(_leftover) == 1 else 'them'}} in Advanced mode.</div>
        </div>
        % end
    </div>

    % if not _net.get("available"):
    %# Wrapped in the swap target like the rows are. The poll selects
    %# ``#net-iface-list`` out of whatever comes back, so a render that omitted
    %# it would swap in nothing, delete the live list, and leave every later
    %# poll aimed at an element that no longer exists - the card would stay
    %# empty until a page reload, having been merely unreachable for one tick.
    <div class="group">
        <div id="net-iface-list" class="net-iface-list">
            <p class="muted">Network configuration is unavailable – no network adapter is configured on this host (or this build has none wired), so there is nothing to edit.</p>
        </div>
    </div>
    % else:

    %# A writable host needs no card-level mode: each row says whether it is
    %# being edited. A host that can't be written from the web has to say so
    %# once, or its disabled fields read as a fault.
    % if not _writable:
    <div class="net-mode-bar readonly">
        <span class="net-mode-pill readonly">Read only</span>
        % if _net.get("system_settings"):
        <span class="net-mode-text">OpenFollow can't change network settings on this Mac. Change them in System Settings › Network.</span>
        % elif _net.get("nm_missing"):
        <span class="net-mode-text">Addresses can't be set from this station.</span>
        % else:
        <span class="net-mode-text">Network settings can't be changed from the web on this station. Use the on-screen Settings menu, or see openfollow.app for troubleshooting and how to enable web editing.</span>
        % end
    </div>
    % if _net.get("nm_missing"):
    % include('partials/install_package_notice.tpl', lead="NetworkManager is not installed.")
    % end
    % end

    <div class="group">
        %# Rendered in every state - no rows, and no backend either: this is
        %# what the poll selects and swaps, so a render that omitted it would
        %# empty the live list instead of replacing it.
        <div id="net-iface-list" class="net-iface-list">
            % if not _rows:
            % if _simple and _net.get("station_options"):
            % _held = _net.get("station_iface") or _net.get("station_auto")
            % _station_shown = _net.get("station_names", {}).get(_held, _held)
            % if _net.get("station_unmanaged") or (_net.get("station_auto") and not _net.get("station_iface")):
            <p class="muted">{{_station_shown}}'s addressing is not managed here.</p>
            % elif _net.get("station_iface"):
            <p class="muted">{{_station_shown}} is not connected. Pick another interface above.</p>
            % else:
            <p class="muted">No interface has an address yet.</p>
            % end
            % else:
            <p class="muted">No network interfaces detected.</p>
            % end
            % else:
            % for _i, row in enumerate(_rows):
            % _name = row.get("name", "")
            % _addr = row.get("address", "")
            % _prefix = row.get("prefix")
            %# What the operator typed on a rejected apply, for the fields
            %# only: the summary above them reports the adapter's own state.
            % _entered = row.get("entered") or {}
            % _rmethod = _entered.get("method") or row.get("method") or "dhcp"
            % _vlan_id = row.get("vlan_id")
            %# Not plugged in, with saved settings: editable, applied when it is plugged in.
            % _absent = bool(row.get("absent"))
            % _row_edit = bool(_editable and _name and _name == _editing)
            % _dis = '' if _row_edit else 'disabled'
            %# The row being edited – and the row an apply reported on – opens
            %# itself and outranks the remembered state.
            % _force = 'open data-adv-force-open="1"' if _simple or (_name and _name in (_editing, _net.get("label_iface"))) else ''
            <details class="net-iface-row" data-adv-key="net-iface-{{_name}}"
                     data-mode="{{'edit' if _row_edit else 'view'}}" data-method="{{_rmethod}}" {{!_force}}>
                <summary class="net-iface-summary">
                    <span class="ia-dot {{'up' if _addr and not _absent else 'down'}}" aria-hidden="true"></span>
                    %# The label leads when there is one; the kernel name and which
                    %# adapter it is sit underneath, so two USB adapters can be told apart.
                    % _label = row.get("label", "")
                    % _sub = " · ".join(part for part in ((_name if _label else ""), row.get("description", "")) if part)
                    <span class="net-iface-ident">
                        <span class="net-iface-name">{{_label or _name}}</span>
                        % if _sub:
                        <span class="net-iface-sub">{{_sub}}</span>
                        % end
                    </span>
                    % if _name and _name == _session:
                    %# Guards the operator against editing the adapter whose
                    %# address is answering their own session.
                    <span class="stat-chip info" title="This station is answering your browser at {{_session_addr}}, an address on this interface">This session</span>
                    % end
                    % if _vlan_id is not None and not _simple:
                    <span class="stat-chip">VLAN {{_vlan_id}}</span>
                    % end
                    % if _absent:
                    <span class="stat-chip">Not connected</span>
                    % end
                    <span class="net-iface-addr {{'' if _addr else 'muted'}}">{{(_addr + ('/' + str(_prefix) if _prefix else '')) if _addr else '(no address)'}}</span>
                    % if row.get('method_label'):
                    <span class="net-iface-method-badge">{{row['method_label']}}</span>
                    % end
                </summary>

                %# Its own form: a label is OpenFollow's setting, saved without touching
                %# the network, so it is editable on a stack this card cannot write.
                <form class="net-label-form {{'save-flash saved' if row.get('label_saved') else ''}}"
                      hx-post="/section/network/label" hx-target="#network-interface"
                      hx-swap="innerHTML" hx-trigger="submit" hx-include="{{_keep}}">
                    <input type="hidden" name="iface" value="{{_name}}">
                    <div class="group group--divider">
                        <h4 class="group-title">Adapter</h4>
                        <div class="network-grid">
                            <label for="net-label-{{_i}}">Label</label>
                            <div class="input-with-button net-label-input">
                                <input id="net-label-{{_i}}" type="text" name="label" maxlength="20"
                                       value="{{row.get('label_entered', row.get('label', ''))}}"
                                       hx-get="/api/validate/network/label" hx-trigger="blur changed delay:200ms"
                                       hx-target="#net-label-{{_i}}-error" hx-swap="innerHTML" hx-include="closest form"
                                       aria-describedby="net-label-{{_i}}-error" aria-invalid="false">
                                <button type="submit" class="save-btn small">Save</button>
                            </div>
                            <span></span>
                            <span id="net-label-{{_i}}-error" class="field-error">
                                % if row.get("label_error"):
                                <span class="field-error-msg" role="alert">{{row["label_error"]}}</span>
                                % end
                            </span>
                            % if row.get("vlan_on"):
                            <label>VLAN</label>
                            <span class="network-grid-value">{{row["vlan_on"]}}</span>
                            % end
                            % if row.get("port"):
                            <label>Port</label>
                            <span class="network-grid-value">{{row["port"]}}</span>
                            % end
                            % if row.get("model"):
                            <label>Model</label>
                            <span class="network-grid-value">{{row["model"]}}</span>
                            % end
                            % if row.get("mac"):
                            <label>MAC address</label>
                            <span class="network-grid-value">{{row["mac"]}}</span>
                            % end
                        </div>
                    </div>
                </form>

                <form class="net-iface-form"
                % if _row_edit:
                      hx-post="/section/network/apply" hx-target="#network-interface"
                      hx-swap="innerHTML" hx-trigger="submit"
                      hx-disabled-elt="find button[type=submit]" data-busy-text="Applying the settings to {iface}…"
                    %# The blind reload is for an apply that severs this very
                    %# connection, so it is armed only on the row answering it.
                    %# On any other row the apply changes nothing about how the
                    %# browser got here, and a slow one would otherwise time out
                    %# and navigate to an address the operator cannot reach.
                    % if _name and _name == _session:
                      hx-on:submit="netScheduleReload(this)"
                    % end
                % end
                      >
                    <input type="hidden" name="iface" value="{{_name}}">
                    % if _row_edit:
                    <input type="hidden" name="editing_iface" value="{{_name}}">
                    % end

                    %# Names the address rather than claiming the operator is on
                    %# this network: the station answers for any of its addresses
                    %# on whatever interface the request rode in on, so this can
                    %# be a VLAN reached from the untagged LAN. Either way,
                    %# editing it drops the session.
                    % if _name and _name == _session:
                    <div class="notice warning" role="status">This station is answering your browser at {{_session_addr}}. Changing this interface's addressing drops this session.
                        <div class="notice-sub">Reconnect by name, or read the address off Settings &rsaquo; Network on the station's screen.</div>
                    </div>
                    %# Reached over IPv6, or at an address that is none of this
                    %# host's, there is no row to put the notice on - so every
                    %# editor carries the caution instead. Saying nothing is the
                    %# one outcome that leaves the operator unwarned.
                    % elif _row_edit and not _session and not _absent:
                    <div class="notice warning" role="status">Which interface is answering your browser can't be told here, so this may be the one carrying this web session.
                        <div class="notice-sub">If applying drops it, reconnect by name, or read the address off Settings &rsaquo; Network on the station's screen.</div>
                    </div>
                    % end

                    <div class="network-grid">
                        <label for="net-method-{{_name}}">Method</label>
                        <select id="net-method-{{_name}}" class="net-method-select" name="method" {{_dis}}>
                            % if _rmethod == 'unknown':
                            <option value="" selected>Unknown</option>
                            % end
                            <option value="dhcp" {{'selected' if _rmethod == 'dhcp' else ''}}>DHCP (automatic)</option>
                            %# Its subnet comes from a lease, which an adapter that is not plugged in has none of.
                            % if not _absent or _rmethod == 'dhcp_manual':
                            <option value="dhcp_manual" {{'selected' if _rmethod == 'dhcp_manual' else ''}}>DHCP with manual address</option>
                            % end
                            <option value="static" {{'selected' if _rmethod == 'static' else ''}}>Static</option>
                        </select>
                    </div>

                    %# View mode reads out every address field whatever the
                    %# method; Edit mode shows only the ones that method lets
                    %# you set, and disables the rest so they can't post.
                    <div class="group net-addressing">
                        <h4 class="group-title">Addressing</h4>
                        <div class="network-grid">
                            <label for="net-address-{{_name}}">IP address</label>
                            <input id="net-address-{{_name}}" type="text" name="address"
                                   value="{{_entered.get('address', row.get('address', ''))}}" {{_dis}}>
                            <label class="net-static-only" for="net-subnet-{{_name}}">Subnet mask</label>
                            %# An empty mask opens as the usual /24 when editing; read-only it stays empty.
                            <input class="net-static-only" id="net-subnet-{{_name}}" type="text" name="subnet_mask"
                                   value="{{_entered.get('subnet_mask', row.get('subnet_mask') or ('255.255.255.0' if _row_edit else ''))}}" {{_dis}}>
                            <label class="net-static-only" for="net-router-{{_name}}">Router (optional)</label>
                            <input class="net-static-only" id="net-router-{{_name}}" type="text" name="router"
                                   value="{{_entered.get('router', row.get('router', ''))}}" {{_dis}}>
                        </div>
                    </div>

                    <div class="group">
                        <h4 class="group-title">DNS</h4>
                        <div class="network-grid">
                            % _dns = _entered.get("dns") or row.get("dns") or []
                            % for i in range(3):
                            <label for="net-dns{{i + 1}}-{{_name}}">Server {{i + 1}}</label>
                            <input id="net-dns{{i + 1}}-{{_name}}" type="text" name="dns{{i + 1}}"
                                   value="{{_dns[i] if i < len(_dns) else ''}}" {{_dis}}>
                            % end
                        </div>
                    </div>

                    %# Renew acts on what this group reports, so it lives here
                    %# rather than beside Apply. Static has no lease, and the
                    %# group carries the class that hides it for that method.
                    % _lease = row.get("lease_display")
                    % if (_lease or _row_edit) and not _absent:
                    <div class="group net-dhcp-only">
                        <h4 class="group-title">Lease</h4>
                        <div class="network-grid">
                            <label>Remaining</label>
                            <span class="network-grid-value net-lease-value">{{_lease or '–'}}
                                % if _row_edit:
                                <button type="button" class="secondary small"
                                        hx-post="/section/network/renew" hx-target="#network-interface"
                                        hx-swap="innerHTML" hx-include="closest form" hx-disabled-elt="this"
                                        data-busy-text="Renewing the DHCP lease on {iface}…">Renew DHCP lease</button>
                                % end
                            </span>
                        </div>
                    </div>
                    % end

                    % if _row_edit:
                    <div class="actions">
                        <button type="submit" class="save-btn">Apply</button>
                        %# Delete lives inside the row's own form, so it can
                        %# only ever be aimed at the interface named above it.
                        % if _vlan_id is not None and not _simple and not _absent:
                        <button type="button" class="danger"
                                hx-post="/section/network/vlan/delete" hx-target="#network-interface"
                                hx-swap="innerHTML" hx-include="closest form" hx-disabled-elt="this"
                                data-busy-text="Removing VLAN interface {{_name}}…"
                                hx-confirm="Any function pinned to {{_name}} stops sending until it is reassigned."
                                data-confirm-title="Remove VLAN interface {{_name}}?" data-confirm-label="Remove" data-confirm-danger>Remove VLAN</button>
                        % end
                        %# Drops the card back to all-rows-read-only. The row
                        %# itself stays expanded - that is the browser's state,
                        %# not the server's.
                        <button type="button" class="ghost-btn"
                                hx-get="/section/network/status"
                                hx-target="#network-interface"
                                hx-swap="innerHTML">Cancel</button>
                    </div>
                    % elif _writable and not _absent:
                    %# Editing one row at a time: opening this one closes any
                    %# other row's editor, so two adapters can never be
                    %# half-edited against each other.
                    <div class="actions">
                        <button type="button" class="secondary"
                                hx-get="/section/network/edit/{{_name}}"
                                hx-target="#network-interface"
                                hx-swap="innerHTML">Edit</button>
                    </div>
                    % end
                </form>
                % if _absent and _writable and not _row_edit:
                %# Forget is its own form, outside the row's: it posts the interface and the open edit row only.
                % _forget_q = "Its saved settings" + (" and label are" if _label else " are") + " deleted from this station."
                % _vlans = row.get("forget_vlans") or []
                % if _vlans:
                % _forget_q += " Its VLAN" + ("s " if len(_vlans) > 1 else " ") + ", ".join(_vlans) + (" go" if len(_vlans) > 1 else " goes") + " with it."
                % end
                <div class="actions">
                    <button type="button" class="secondary"
                            hx-get="/section/network/edit/{{_name}}"
                            hx-target="#network-interface"
                            hx-swap="innerHTML">Edit</button>
                    <form class="net-forget" hx-post="/section/network/forget" hx-target="#network-interface"
                          hx-swap="innerHTML" hx-include="{{_keep}}" hx-confirm="{{_forget_q}}"
                          data-confirm-title="Forget {{_label or _name}}?" data-confirm-label="Forget" data-confirm-danger
                          data-busy-text="Deleting the saved settings of {{_name}}…">
                        <input type="hidden" name="iface" value="{{_name}}">
                        <button type="submit" class="secondary">Forget</button>
                    </form>
                </div>
                % end
            </details>
            % end
            % end
            %# A labelled adapter that is not plugged in keeps its row, so its label
            %# stays taken until Forget frees it for a replacement.
            % for gone in _net.get("absent_rows", []):
            <div class="net-iface-row net-iface-absent">
                <div class="net-iface-summary">
                    <span class="ia-dot down" aria-hidden="true"></span>
                    <span class="net-iface-ident">
                        <span class="net-iface-name">{{gone["label"]}}</span>
                        <span class="net-iface-sub">{{gone["name"]}}</span>
                    </span>
                    <span class="stat-chip">Not connected</span>
                    <form class="net-forget" hx-post="/section/network/label/forget"
                          hx-target="#network-interface" hx-swap="innerHTML" hx-include="{{_keep}}">
                        <input type="hidden" name="iface" value="{{gone["name"]}}">
                        <button type="submit" class="danger small">Forget</button>
                    </form>
                </div>
            </div>
            % end
        </div>

        <div class="ia-list-actions">
            % if _vlan_add:
            <button type="button" class="secondary small" {{'hidden' if _vopen else ''}}
                    onclick="this.closest('.group').querySelector('.ia-vlan-add').hidden = false; this.hidden = true;">+ Add VLAN</button>
            % end
            %# Keeps the edited row in the path, so re-reading the
            %# adapter list doesn't discard what the operator has typed.
            <button type="button" class="secondary small"
                    hx-get="{{('/section/network/edit/' + _editing) if (_editable and _editing) else '/section/network/status'}}?scan=1"
                    hx-target="#network-interface" hx-swap="innerHTML">Scan</button>
        </div>

        % if _vlan_add:
        %# Its own form: the card is a div, so ``closest form`` has nothing
        %# else to find, and Create submits it rather than the browser falling
        %# through to a native GET that silently creates nothing.
        <form id="net-vlan-add" class="ia-vlan-add" {{'' if _vopen else 'hidden'}}
              hx-post="/section/network/vlan/create" hx-target="#network-interface"
              hx-swap="innerHTML" hx-trigger="submit"
              hx-disabled-elt="find button[type=submit]" data-busy-text="Creating VLAN {vlan_id} on {vlan_parent}…">
            <h4 class="group-title">Add VLAN</h4>
            <div class="network-grid">
                <label for="net-vlan-parent">Parent interface</label>
                <select id="net-vlan-parent" name="vlan_parent">
                    % for _parent in _vlan_parents:
                    <option value="{{_parent}}" {{'selected' if _parent == _vform.get('parent') else ''}}>{{_net.get("display_names", {}).get(_parent, _parent)}}</option>
                    % end
                </select>

                <label for="net-vlan-id">VLAN ID</label>
                <input type="number" id="net-vlan-id" name="vlan_id" min="1" max="4094" step="1"
                       value="{{_vform.get('vlan_id', '')}}">
            </div>
            <div class="actions">
                <button type="submit" class="save-btn">Create</button>
                <button type="button" class="ghost-btn"
                        onclick="var b=this.closest('.group'); b.querySelector('.ia-vlan-add').hidden = true; b.querySelector('.ia-list-actions button').hidden = false;">Cancel</button>
            </div>
        </form>
        % end
    </div>
    % end
</div>
